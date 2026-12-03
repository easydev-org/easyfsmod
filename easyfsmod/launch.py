"""easyfsmod.launch — boot an appliance microvm with the target disk attached, over qemu user-net.

This is the HOST side. It runs qemu DIRECTLY (no daemon): the appliance kernel on `-kernel`, the
appliance disk on /dev/vda, the TARGET disk on /dev/vdb, and a qemu USER-MODE network that forwards a
host-local port to the easyvm-agent inside the guest. It starts qemu, waits for the agent to answer
`/healthz`, and hands back a handle whose `stop()` powers off and reaps qemu.

WHY qemu USER-NET, NOT A TAP: user-net needs no root, no dnsmasq, no iptables and no guest DHCP setup -
qemu gives the guest 10.0.2.15 and forwards `hostfwd=tcp:127.0.0.1:PORT-:<agentport>`. The forward
binds 127.0.0.1, so only this process reaches the agent; a token is defence in depth.

WHY DIRECT qemu, NOT A DAEMON: easyfsmod is a library whose lifetime is one `with Editor(...)` - it
starts and stops its own machine, like libguestfs starts its own appliance. The appliance is a child
process and `stop()` reaps it.
"""
from __future__ import annotations

import os
import pathlib
import signal
import socket
import subprocess
import time

MACHINE = "microvm,accel=kvm:tcg,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
AGENT_GUEST_PORT = 47590


class Appliance:
    """A running appliance microvm, a target disk on /dev/vdb, and the agent's forwarded host port."""

    def __init__(self, work: pathlib.Path | str, *,
                 kernel: pathlib.Path | str, appliance_disk: pathlib.Path | str,
                 target: pathlib.Path | str, target_format: str = "qcow2",
                 append: str = "console=ttyS0 root=/dev/vda rw",
                 mem_mib: int = 2048, smp: int = 4, cpu: str | None = None,
                 accel: str | None = None, agent_token: str = "",
                 agent_port: int = AGENT_GUEST_PORT, extra: list[str] | None = None,
                 machine: str | None = None):
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        self.kernel = pathlib.Path(kernel)
        self.appliance_disk = pathlib.Path(appliance_disk)
        self.target = pathlib.Path(target)
        self.target_format = target_format
        self.append = append
        self.mem_mib = mem_mib
        self.smp = smp
        self.cpu = cpu
        self.accel = accel
        self.machine = machine or MACHINE
        self.agent_token = agent_token
        self.agent_port = agent_port
        self.extra = list(extra or ())
        self.console = self.work / "console.log"
        self.proc: subprocess.Popen | None = None
        self.host_port: int | None = None

    def _machine(self) -> str:
        accel = self.accel or os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
        return self.machine.replace("accel=kvm:tcg", "accel=" + accel)

    def _cpu(self) -> str:
        # `-cpu max` under KVM often fails (KVM wants `host` or a named model), and with
        # `accel=kvm:tcg` that failure is SILENT: qemu falls back to TCG and the guest boots at
        # ~5.75 MHz software-emulated speed. MEASURED in CI - FreeBSD then could not finish booting
        # inside the 360s agent timeout, because the kernel is a WITNESS/INVARIANTS debug build.
        # Default to `host` (valid under KVM, ignored by TCG), overridable via EASYFSMOD_CPU.
        return self.cpu or os.environ.get("EASYFSMOD_CPU", "host")

    def _check_accel(self) -> None:
        """Fail LOUDLY when KVM is asked for but not usable, instead of silently emulating on TCG."""
        accel = self.accel or os.environ.get("EASYFSMOD_ACCEL", "kvm:tcg")
        if "kvm" not in accel or "tcg" in accel:
            return  # a fallback is explicitly allowed
        kvm = "/dev/kvm"
        if not os.path.exists(kvm):
            raise SystemExit(
                "easyfsmod: accel=kvm requested but %s does not exist. Running this microvm on TCG "
                "is silently ~50-100x slower and WILL time out the agent wait; refusing to fall back. "
                "Set EASYFSMOD_ACCEL=kvm:tcg to allow TCG explicitly." % kvm)
        if not os.access(kvm, os.R_OK | os.W_OK):
            raise SystemExit(
                "easyfsmod: accel=kvm requested but %s is not accessible to uid %d. In CI a hosted "
                "runner needs `sudo chmod 666 /dev/kvm` (or add the user to the kvm group) before "
                "running. Set EASYFSMOD_ACCEL=kvm:tcg to allow TCG explicitly."
                % (kvm, os.getuid()))

    def argv(self) -> list[str]:
        for p in (self.kernel, self.appliance_disk, self.target):
            if not p.exists():
                raise SystemExit("easyfsmod: missing %s" % p)
        self.host_port = _free_port()
        self._check_accel()
        return [
            "qemu-system-x86_64",
            "-machine", self._machine(),
            "-cpu", self._cpu(), "-smp", str(self.smp), "-m", str(self.mem_mib),
            "-serial", "file:%s" % self.console, "-display", "none",
            # /dev/vda - the appliance
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % self.appliance_disk,
            "-device", "virtio-blk-device,drive=appl",
            # /dev/vdb - the TARGET
            "-drive", "file=%s,if=none,format=%s,discard=unmap,id=target"
                      % (self.target, self.target_format),
            "-device", "virtio-blk-device,drive=target",
            # the agent's channel: user-net, host-local forward to the guest agent port
            "-netdev", "user,id=agentnet,hostfwd=tcp:127.0.0.1:%d-:%d" % (self.host_port, self.agent_port),
            "-device", "virtio-net-device,netdev=agentnet",
            "-kernel", str(self.kernel),
            # FreeBSD 的 virtio 驱动需要 non-legacy MMIO（否则挂不到 vtbd0）；对 Linux 无害。
            "-global", "virtio-mmio.force-legacy=false",
            "-append", self.append,
        ] + self.extra

    def start(self, *, agent_timeout: float = 360) -> "Appliance":
        from .agent import Agent
        cmd = self.argv()
        # A STALE console makes a wait pass instantly on a machine that has not booted.
        try:
            os.unlink(self.console)
        except FileNotFoundError:
            pass
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        deadline = time.time() + agent_timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise SystemExit("easyfsmod: qemu exited early (%d).\n%s"
                                 % (self.proc.returncode, self._console_tail()))
            if Agent("127.0.0.1", self.host_port, self.agent_token).healthz():
                return self
            time.sleep(2)
        self.stop()
        raise SystemExit("easyfsmod: agent never answered on :%d (%.0fs).\n%s"
                         % (self.host_port, agent_timeout, self._console_tail()))

    def agent(self):
        from .agent import Agent
        return Agent("127.0.0.1", self.host_port, self.agent_token)

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            self.agent().shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)
        # 确认端口释放：给 OS 一点时间回收监听 socket，避免下一个实例 bind 同一端口失败。
        self.proc = None
        import time as _t
        _t.sleep(1)

    def __enter__(self) -> "Appliance":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    def _console_tail(self, n: int = 4000) -> str:
        try:
            return self.console.read_text(errors="replace")[-n:]
        except FileNotFoundError:
            return "(no console output)"


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p