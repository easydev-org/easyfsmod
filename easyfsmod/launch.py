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

MACHINE = "microvm,accel=kvm,acpi=on,pic=on,rtc=on,pcie=off,graphics=off"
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
                 machine: str | None = None,
                 boot_mode: str = "direct",
                 ovmf_code: str | None = None, ovmf_vars: str | None = None,
                 macos_assets: dict | None = None,
                 macos_bootstrap: pathlib.Path | str | None = None,
                 hotplug_usb: bool = False,
                 nic: str | None = None):
        self.work = pathlib.Path(work)
        self.work.mkdir(parents=True, exist_ok=True)
        # nic: override the agent-facing NIC device model. Defaults to virtio-net-pci (q35) else
        # virtio-net-device (microvm). Solaris 11.4 ships a `vtionet` driver that does NOT attach to
        # qemu's virtio-net-pci (silently no network -> the reverse agent never dials out), so its
        # appliance passes nic="e1000" and the guest gets a plain e1000gN that ipadm/NWAM DHCPs.
        self.nic = nic
        # hotplug_usb: q35 + one xHCI controller, and the TARGET disk is NOT attached at boot — it is
        # hot-added later as `usb-storage` via QMP (see hotplug_disk). This is the "one VM, many disks"
        # mode. `target` may be None in this mode.
        self.hotplug_usb = hotplug_usb
        # boot_mode:
        #   "direct"    microvm + `-kernel` (PVH/直启, no firmware) - Linux, FreeBSD, NetBSD.
        #   "firmware"  q35 + OVMF pflash + boot the APPLIANCE DISK's own bootloader - OpenBSD, illumos.
        #               In this mode `kernel` is unused; the appliance disk must be bootable.
        #   "macos"     q35 + OpenCore(boot.img) + OVMF(rom/vars) + AppleSMC + a patched Recovery USB.
        #               The Recovery runs our bootstrap, mounts the target APFS volume, and starts the
        #               darwin agent; `appliance_disk` is unused and `macos_assets` names the pieces.
        self.boot_mode = boot_mode
        # macOS assets: recovery.dmg / boot.img / macos.rom / macos.vars (full OVMF) / agent binary.
        self.macos_assets = dict(macos_assets or {})
        self.macos_bootstrap = pathlib.Path(macos_bootstrap) if macos_bootstrap else None
        self.kernel = pathlib.Path(kernel) if kernel else None
        self.appliance_disk = pathlib.Path(appliance_disk)
        self.target = pathlib.Path(target) if target else None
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
        self.ovmf_code = ovmf_code
        self.ovmf_vars = ovmf_vars
        self.console = self.work / "console.log"
        self.qmp_path = self.work / "qmp.sock"
        self.proc: subprocess.Popen | None = None
        self.host_port: int | None = None
        self._qmp = None
        self._httpd = None
        self._qemu_log = None
        self._reverse = None
        self._probe = None
        self._agent_kind = None

    def _machine(self) -> str:
        accel = self.accel or os.environ.get("EASYFSMOD_ACCEL", "kvm")
        m = self.machine
        if self.hotplug_usb and m == MACHINE:
            # USB hotplug needs a PCI bus (qemu-xhci is a PCI device); microvm has none. Default to q35.
            m = "q35,accel=kvm,vmport=off"
        return m.replace("accel=kvm", "accel=" + accel)

    def _cpu(self) -> str:
        # `-cpu max` under KVM often fails (KVM wants `host` or a named model), and with
        # `accel=kvm` that failure is SILENT: qemu falls back to TCG and the guest boots at
        # ~5.75 MHz software-emulated speed. MEASURED in CI - FreeBSD then could not finish booting
        # inside the 360s agent timeout, because the kernel is a WITNESS/INVARIANTS debug build.
        # Default to `host` (valid under KVM, ignored by TCG), overridable via EASYFSMOD_CPU.
        return self.cpu or os.environ.get("EASYFSMOD_CPU", "host")

    def _check_accel(self) -> None:
        """Fail LOUDLY when KVM is asked for but not usable, instead of silently emulating on TCG."""
        accel = self.accel or os.environ.get("EASYFSMOD_ACCEL", "kvm")
        if "kvm" not in accel:
            return  # pure tcg explicitly requested (rare); kvm request below is enforced
        kvm = "/dev/kvm"
        if not os.path.exists(kvm):
            raise SystemExit(
                "easyfsmod: accel=kvm requested but %s does not exist. TCG fallback is FORBIDDEN "
                "(silently ~50-100x slower and it breaks illumos init). Provide KVM." % kvm)
        if not os.access(kvm, os.R_OK | os.W_OK):
            raise SystemExit(
                "easyfsmod: accel=kvm requested but %s is not accessible to uid %d. TCG fallback is "
                "FORBIDDEN; chmod 666 /dev/kvm (or add the user to the kvm group)."
                % (kvm, os.getuid()))

    def argv(self) -> list[str]:
        paths = [self.appliance_disk]
        if self.target is not None:
            paths.append(self.target)
        if self.boot_mode == "direct" and self.kernel is not None:
            paths.append(self.kernel)
        for p in paths:
            if not p.exists():
                raise SystemExit("easyfsmod: missing %s" % p)
        self.host_port = _free_port()
        self._check_accel()

        if self.boot_mode == "firmware":
            return self._argv_firmware()
        if self.boot_mode == "macos":
            return self._argv_macos()
        return self._argv_direct()

    def _argv_direct(self) -> list[str]:
        q35 = self._machine().startswith("q35")
        # On q35 the bus is PCIe, so devices are virtio-*-pci; on microvm they are virtio-*-device (MMIO).
        blk = "virtio-blk-pci" if q35 else "virtio-blk-device"
        net = self.nic or ("virtio-net-pci" if q35 else "virtio-net-device")
        extra = list(self.extra)
        if q35 and self.hotplug_usb:
            # ONE xHCI controller at boot; then disks are hot-added/removed as usb-storage on bus
            # xhci.0 (no PCIe root-port reservation needed — USB is the cross-OS hotplug path).
            extra += ["-device", "qemu-xhci,id=xhci"]
        argv = [
            "qemu-system-x86_64",
            "-machine", self._machine(),
            "-cpu", self._cpu(), "-smp", str(self.smp), "-m", str(self.mem_mib),
            "-serial", "file:%s" % self.console, "-display", "none",
            "-qmp", "unix:%s,server=on,wait=off" % self.qmp_path,
            # /dev/vda - the appliance
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % self.appliance_disk,
            "-device", "%s,drive=appl" % blk,
            # the TARGET disk. In USB-hotplug mode the target is hot-added later, so it is NOT attached
            # at boot (self.target may be empty); otherwise it is the second block device (/dev/vdb).
            "-netdev", "user,id=agentnet,hostfwd=tcp:127.0.0.1:%d-:%d" % (self.host_port, self.agent_port),
            "-device", "%s,netdev=agentnet" % net,
            "-kernel", str(self.kernel),
        ]
        if not (q35 and self.hotplug_usb):
            argv += [
                "-drive", "file=%s,if=none,format=%s,discard=unmap,id=target"
                          % (self.target, self.target_format),
                "-device", "%s,drive=target" % blk,
            ]
        # FreeBSD 的 virtio 驱动需要 non-legacy MMIO（否则挂不到 vtbd0）；对 Linux 无害。q35 无 MMIO。
        if not q35:
            argv += ["-global", "virtio-mmio.force-legacy=false"]
        argv += ["-append", self.append]
        return argv + extra

    def _argv_firmware(self) -> list[str]:
        """q35 + OVMF + boot the appliance's OWN bootloader (OpenBSD, illumos).

        These systems have no PVH/`-kernel` entry: they are started by their own bootloader, which the
        UEFI firmware must run from the appliance disk. So:
          - `-machine q35,accel=...,vmport=off` (PCIe bus, the firmware needs it; vmport=off per
            easyvm's measured note so a virtio-tablet/absolute pointer binds);
          - OVMF as a pflash pair (code read-only, vars writable) - the firmware - instead of `-kernel`;
          - `virtio-blk-pci` / `virtio-net-pci` (q35 is PCIe, not the microvm MMIO bus);
          - the APPLIANCE disk carries bootindex=0, the TARGET bootindex=1, so the firmware boots the
            appliance (which runs the agent), and the target is just attached storage to edit.
        """
        if not self.ovmf_code or not self.ovmf_vars:
            raise SystemExit(
                "easyfsmod: boot_mode=firmware needs ovmf_code + ovmf_vars (OVMF pflash pair); "
                "install ovmf / OVMF.fd and point EASYFSMOD_OVMF_CODE / EASYFSMOD_OVMF_VARS at them")
        for p in (self.ovmf_code, self.ovmf_vars):
            if not pathlib.Path(p).exists():
                raise SystemExit("easyfsmod: missing firmware %s" % p)
        # qemu WRITES to the vars pflash. The system OVMF_VARS is read-only (a shared template), so copy
        # it to a writable per-work file the first time (idempotent: a reboot keeps its NVRAM).
        import shutil
        vars_writable = self.work / "OVMF_VARS.fd"
        if not vars_writable.exists() or pathlib.Path(self.ovmf_vars).resolve() != vars_writable.resolve():
            try:
                if not vars_writable.exists():
                    shutil.copy2(self.ovmf_vars, vars_writable)
            except OSError:
                pass
        ovmf_vars = str(vars_writable) if vars_writable.exists() else self.ovmf_vars
        argv = [
            "qemu-system-x86_64",
            "-machine", self._machine(),
            "-cpu", self._cpu(), "-smp", str(self.smp), "-m", str(self.mem_mib),
            "-serial", "file:%s" % self.console, "-display", "none",
            "-qmp", "unix:%s,server=on,wait=off" % self.qmp_path,
            # UEFI firmware: code pflash (read-only) + writable var store.
            "-drive", "if=pflash,format=raw,readonly=on,file=%s" % self.ovmf_code,
            "-drive", "if=pflash,format=raw,file=%s" % ovmf_vars,
            # the appliance disk: the firmware boots its OWN bootloader (index 0).
            "-drive", "file=%s,if=none,format=raw,discard=unmap,id=appl" % self.appliance_disk,
            "-device", "virtio-blk-pci,drive=appl,bootindex=0",
            # the agent's channel
            "-netdev", "user,id=agentnet,hostfwd=tcp:127.0.0.1:%d-:%d" % (self.host_port, self.agent_port),
            "-device", "%s,netdev=agentnet" % (self.nic or "virtio-net-pci"),
        ]
        extra = list(self.extra)
        if self.hotplug_usb:
            # one xHCI controller; the target is hot-added as usb-storage later (OpenBSD/illumos umass).
            extra += ["-device", "qemu-xhci,id=xhci"]
        else:
            # the TARGET disk: attached storage to edit (index 1).
            argv += [
                "-drive", "file=%s,if=none,format=%s,discard=unmap,id=target"
                          % (self.target, self.target_format),
                "-device", "virtio-blk-pci,drive=target,bootindex=1",
            ]
        return argv + extra

    def _argv_macos(self) -> list[str]:
        """q35 + OpenCore(boot.img) + OVMF(rom/vars) + AppleSMC, boot a patched Recovery as the APFS
        appliance.

        The pieces (see easyfsmod.macos.ASSETS): `boot.img` is OpenCore on a virtio disk (bootindex=0),
        `macos.rom`/`macos.vars` are OpenCore's OVMF pflash pair, `recovery.dmg` is the patched
        Recovery as a read-only USB disk, and the TARGET is the APFS disk we edit (bootindex=1). The
        guest's recovery reaches the host at 10.0.2.2, where `start()` runs a small HTTP server that
        serves the bootstrap + the darwin agent. The agent LISTENS on `agent_port`; user-net hostfwd
        forwards it to a host-local port, exactly like every other appliance.
        """
        a = self.macos_assets
        for key in ("boot.img", "macos.rom", "macos.vars", "recovery.dmg"):
            if not a.get(key):
                raise SystemExit("easyfsmod: boot_mode=macos needs macos_assets[%r]" % key)
            if not pathlib.Path(a[key]).exists():
                raise SystemExit("easyfsmod: missing macOS asset %s" % a[key])
        if not self.macos_bootstrap or not self.macos_bootstrap.exists():
            raise SystemExit("easyfsmod: boot_mode=macos needs a bootstrap script")
        from .macos import OSK, CPU_MODEL, HTTP_PORT
        # = THE ACCELERATOR IS NOT `kvm`. ============================================
        #
        # MEASURED: macOS Recovery under TCG takes HOURS (it reached only ~40% of the boot bar in
        # twelve minutes and never finished inside a 30-minute budget), while the same image under
        # KVM boots to the desktop in tens of seconds. `kvm` SILENTLY falls back to TCG when KVM is
        # unavailable, so the guest looks "just slow" instead of broken. easyvm-macos hard-codes
        # `-machine q35,accel=kvm`, and so do we: a macOS guest that cannot get KVM is an ERROR here,
        # not a slow boot. `_check_accel()` already fails loudly for "kvm" without /dev/kvm.
        accel = self.accel or os.environ.get("EASYFSMOD_ACCEL") or "kvm"
        if "tcg" in accel:
            # an explicit opt-in is allowed (a developer without KVM) but it is never the default and
            # it is never silent.
            accel = accel
        elif accel != "kvm":
            accel = "kvm"
        return [
            "qemu-system-x86_64",
            "-machine", "q35,accel=%s,vmport=off" % accel,
            "-m", str(self.mem_mib),
            "-cpu", CPU_MODEL,
            "-smp", "4,sockets=1,dies=1,cores=4,threads=1",
            "-serial", "file:%s" % self.console, "-display", "none",
            "-qmp", "unix:%s,server=on,wait=off" % self.qmp_path,
            "-drive", "if=pflash,format=raw,readonly=on,file=%s" % a["macos.rom"],
            "-drive", "if=pflash,format=raw,file=%s" % a["macos.vars"],
            # OpenCore: a small virtio disk the firmware boots first.
            "-drive", "file=%s,format=raw,if=none,id=oc" % a["boot.img"],
            "-device", "virtio-blk-pci,drive=oc,bootindex=0",
            # xhci must be defined BEFORE the usb-* devices that sit on bus xhci.0.
            "-device", "qemu-xhci,id=xhci",
            "-device", "usb-kbd,bus=xhci.0",
            "-device", "usb-tablet,bus=xhci.0",
            # the patched Recovery as a read-only USB disk.
            "-drive", "file=%s,media=disk,if=none,id=rec,readonly=on" % a["recovery.dmg"],
            "-device", "usb-storage,bus=xhci.0,drive=rec",
            # the TARGET APFS disk we edit.
            "-drive", "file=%s,if=none,format=%s,id=target" % (self.target, self.target_format),
            "-device", "virtio-blk-pci,drive=target,bootindex=1",
            "-global", "ICH9-LPC.disable_s3=1",
            "-global", "ICH9-LPC.disable_s4=1",
            "-global", "ICH9-LPC.acpi-pci-hotplug-with-bridge-support=off",
            "-rtc", "base=utc",
            "-smbios", "type=2",
            "-device", "virtio-vga",
            "-audiodev", "none,id=snd0",
            "-device", "usb-audio,bus=xhci.0,audiodev=snd0",
            "-device", "isa-applesmc,osk=%s" % OSK,
            "-netdev", "user,id=agentnet,hostfwd=tcp:127.0.0.1:%d-:%d"
                       % (self.host_port, self.agent_port),
            "-device", "virtio-net-pci,netdev=agentnet,romfile=",
        ] + self.extra

    def _serve_http(self) -> None:
        """Serve the bootstrap + the darwin agent to Recovery over user-net (guest -> 10.0.2.2).

        Bound to 127.0.0.1 only; qemu's user-net maps 10.0.2.2 to the host loopback, so only the guest
        reaches it. Content is what the bootstrap fetches by name.
        """
        import http.server
        import socketserver
        import threading
        from .macos import HTTP_PORT, SCRIPT_NAME

        docroot = self.work / "macos-http"
        docroot.mkdir(parents=True, exist_ok=True)
        (docroot / SCRIPT_NAME).write_bytes(self.macos_bootstrap.read_bytes())
        agent = self.macos_assets.get("easyvm-agent-macos-amd64")
        if agent and pathlib.Path(agent).exists():
            (docroot / "easyvm-agent-macos-amd64").write_bytes(pathlib.Path(agent).read_bytes())

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(docroot), **kwargs)
            def log_message(self, *args):
                # record every guest fetch: a hit on easyfsmod-macos.sh proves the patched Recovery ran
                # our bootstrap; a hit on the agent proves the bootstrap got that far.
                try:
                    with open(self.server.work / "macos-http.log", "a") as f:
                        f.write((self.requestline or "") + "\n")
                except Exception:  # noqa: BLE001
                    pass

        try:
            httpd = socketserver.TCPServer(("127.0.0.1", HTTP_PORT), Handler)
        except OSError as e:
            raise SystemExit("easyfsmod: cannot bind 127.0.0.1:%d for macOS bootstrap: %s"
                             % (HTTP_PORT, e))
        httpd.allow_reuse_address = True
        httpd.work = self.work          # type: ignore[attr-defined]
        self._httpd = httpd
        threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def start(self, *, agent_timeout: float | None = None, wait_agent: bool = True) -> "Appliance":
        if agent_timeout is None:
            agent_timeout = float(os.environ.get("EASYFSMOD_AGENT_TIMEOUT", "360"))
        from .agent import Agent, HttpAgent, ReverseAgentServer
        if self.boot_mode == "macos":
            self._serve_http()
            self._probe = lambda: HttpAgent("127.0.0.1", self.host_port, self.agent_token).healthz()
        else:
            # Start BOTH transports so one build drives either agent version:
            #   - ReverseAgentServer on :agent_port  (new v0.0.8+ agent dials out to 10.0.2.2)
            #   - hostfwd to guest :agent_port        (old <=v0.0.7 agent listens over HTTP)
            self._reverse = ReverseAgentServer(self.agent_port, self.agent_token).start()

            def _probe():
                if self._reverse is not None and self._reverse.healthz():
                    self._agent_kind = "v2"
                    return True
                if HttpAgent("127.0.0.1", self.host_port, self.agent_token).healthz():
                    self._agent_kind = "http"
                    return True
                return False
            self._probe = _probe
        cmd = self.argv()
        if self.boot_mode == "macos":
            # record the exact argv (accel visible) so a "slow" boot can be told apart from a TCG one.
            (self.work / "qemu-macos.cmdline").write_text(" ".join(cmd) + "\n")
        # A STALE console makes a wait pass instantly on a machine that has not booted.
        try:
            os.unlink(self.console)
        except FileNotFoundError:
            pass
        try:
            os.unlink(self.qmp_path)
        except FileNotFoundError:
            pass
        if self.boot_mode == "macos":
            # qemu's own error output (bad -device ordering, missing KVM, etc.) otherwise vanishes into
            # DEVNULL; keep it so a boot that dies in one second is diagnosable.
            self._qemu_log = open(self.work / "qemu-macos.stderr", "wb")
            self.proc = subprocess.Popen(cmd, stdout=self._qemu_log, stderr=subprocess.STDOUT)
        else:
            self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        if not wait_agent:
            # installer/console-driven boot: no agent yet. Wait for the qmp socket only.
            self._wait_qmp(timeout=30)
            return self
        deadline = time.time() + agent_timeout
        _shot = 0
        while time.time() < deadline:
            if self.proc.poll() is not None:
                detail = ""
                if self._qemu_log is not None:
                    try:
                        self._qemu_log.flush()
                        detail = "\n-- qemu stderr --\n" + (self.work / "qemu-macos.stderr").read_text(errors="replace")[-2000:]
                    except Exception:  # noqa: BLE001
                        pass
                raise SystemExit("easyfsmod: qemu exited early (%d).%s\n%s"
                                 % (self.proc.returncode, detail, self._console_tail()))
            if self._probe():
                return self            # macOS: the XNU console is on VGA, not the serial line, so a silent serial log says nothing
            # about progress. A screendump every 60s lets a failed run be diagnosed (and the last frame
            # is kept). Cheap and only in this mode.
            if self.boot_mode == "macos":
                _shot += 1
                if _shot % 60 == 0:
                    try:
                        self.qmp("screendump", filename=str(self.work / "macos-screen.ppm"))
                    except Exception:  # noqa: BLE001
                        pass
            time.sleep(2)
        self.stop()
        detail = ""
        if self._qemu_log is not None:
            try:
                self._qemu_log.flush()
                detail = "\n-- qemu stderr --\n" + (self.work / "qemu-macos.stderr").read_text(errors="replace")[-2000:]
            except Exception:  # noqa: BLE001
                pass
        raise SystemExit("easyfsmod: agent never answered on :%s (%.0fs).%s\n%s"
                         % (self.agent_port if self.boot_mode != "macos" else self.host_port,
                            agent_timeout, detail, self._console_tail()))

    # ------------------------------------------------------------------ QMP (console control)

    def _wait_qmp(self, timeout: float = 30) -> None:
        import time as _t
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            if self.qmp_path.exists():
                try:
                    self._qmp_connect()
                    return
                except Exception:  # noqa: BLE001
                    pass
            _t.sleep(0.3)
        raise SystemExit("easyfsmod: qmp socket never appeared at %s\n%s"
                         % (self.qmp_path, self._console_tail()))

    def _qmp_connect(self) -> None:
        import json as _json
        import socket as _socket
        s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
        s.connect(str(self.qmp_path))
        f = s.makefile("rwb")
        _json.loads(f.readline())          # greeting
        self._qmp_send(f, {"execute": "qmp_capabilities"})
        self._qmp = (s, f)

    def _qmp_send(self, f, obj: dict) -> dict:
        import json as _json
        f.write((_json.dumps(obj) + "\n").encode())
        f.flush()
        while True:
            line = f.readline()
            if not line:
                raise RuntimeError("qmp closed")
            msg = _json.loads(line)
            if "event" in msg and "return" not in msg and "error" not in msg:
                continue               # skip async events
            return msg

    def qmp(self, execute: str, **args) -> dict:
        """Send one QMP command, return its 'return' (raising on 'error')."""
        if self._qmp is None:
            self._wait_qmp()
        _s, f = self._qmp
        msg = self._qmp_send(f, {"execute": execute, "arguments": args} if args
                             else {"execute": execute})
        if "error" in msg:
            raise RuntimeError("qmp %s: %s" % (execute, msg["error"]))
        return msg.get("return")

    def sendkey(self, *keys: str) -> None:
        """Type keys via QEMU's HMP sendkey (x86 scancodes). Each arg is one key name, e.g. 'a', 'ret'."""
        for k in keys:
            self.qmp("human-monitor-command", **{"command-line": "sendkey %s" % k})

    def type_string(self, text: str) -> None:
        """Type an ASCII string one key at a time (sendkey)."""
        for ch in text:
            self.sendkey(_keyname(ch))

    # ------------------------------------------------------------------ USB hotplug (one VM, many disks)
    #
    # q35 + one `qemu-xhci` controller at boot, then each target disk is attached/detached at RUNTIME as
    # `usb-storage` on bus `xhci.0`. The guest sees it as a USB mass-storage disk (Linux /dev/sdN,
    # FreeBSD da*, NetBSD sd*, OpenBSD sd*, illumos via scsa2usb) — the ONE dynamic-disk mechanism every
    # OS supports. No PCIe root-port reservation, no reboot.
    def hotplug_disk(self, path: pathlib.Path | str, *, fmt: str = "qcow2",
                     node: str = "hp0") -> str:
        """Attach `path` as a usb-storage disk at runtime. Returns the device id (for unplug_disk)."""
        path = str(path)
        # 1) add a block backend node
        self.qmp("blockdev-add", **{"driver": fmt, "node-name": node,
                                    "file": {"driver": "file", "filename": path}})
        # 2) add the usb-storage device on the xhci bus
        dev_id = "usb-" + node
        self.qmp("device_add", **{"driver": "usb-storage", "bus": "xhci.0",
                                  "drive": node, "id": dev_id})
        return dev_id
    def unplug_disk(self, dev_id: str, *, node: str = "hp0", timeout: float = 30) -> None:
        """Detach a hotplugged usb-storage disk and release its backend.

        Waits until the device is gone AND blockdev-del succeeds, so the image file is no longer held
        by qemu (otherwise a following `qemu-img convert` on that file fails with a write-lock error).
        """
        self.qmp("device_del", **{"id": dev_id})
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not self._device_present(dev_id):
                break
            time.sleep(0.3)
        # release the backend; retry because the guest may still hold the SCSI disk for a moment.
        for _ in range(60):
            try:
                self.qmp("blockdev-del", **{"node-name": node})
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.3)
        # last resort: the caller still owns the file; do not silently return success
        raise RuntimeError("blockdev-del %s never succeeded (file may still be locked by qemu)" % node)

    def _device_present(self, dev_id: str) -> bool:
        try:
            for d in self.qmp("query-pci") or []:
                for dev in (d.get("devices") or []):
                    if dev.get("qdev_id") == dev_id:
                        return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def console_text(self, n: int = 200000) -> str:
        return self._console_tail(n)

    def agent(self):
        from .agent import HttpAgent
        if self.boot_mode == "macos":
            return HttpAgent("127.0.0.1", self.host_port, self.agent_token)
        if getattr(self, "_agent_kind", None) == "http":
            return HttpAgent("127.0.0.1", self.host_port, self.agent_token)
        if getattr(self, "_reverse", None) is None:
            raise SystemExit("easyfsmod: start() the appliance before asking for its agent")
        return self._reverse.agent()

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
        # stop the macOS bootstrap HTTP server, if any
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            self._httpd = None
        # stop the reverse agent listener (linux/bsd)
        if getattr(self, "_reverse", None) is not None:
            try:
                self._reverse.close()
            except Exception:  # noqa: BLE001
                pass
            self._reverse = None
        if self._qemu_log is not None:
            try:
                self._qemu_log.close()
            except Exception:  # noqa: BLE001
                pass
            self._qemu_log = None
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


# qemu sendkey key names for the ASCII chars we actually type (installer answers, passwords, paths).
# Ref: https://www.qemu.org/docs/master/interop/qemu-qmp-ref.html sendkey (QKeyCode names).
_KEYMAP = {
    " ": "spc", "\n": "ret", "\t": "tab", "-": "minus", "_": "shift-minus",
    ".": "dot", "/": "slash", ":": "shift-semicolon", "=": "equal",
    ",": "comma", "?": "shift-slash", "@": "shift-2", "*": "shift-8",
    "\"": "shift-apostrophe", "'": "apostrophe", ";": "semicolon",
    "!": "shift-1", "#": "shift-3", "$": "shift-4", "%": "shift-5",
    "&": "shift-7", "(": "shift-9", ")": "shift-0", "+": "shift-equal",
    "|": "shift-backslash", "\\": "backslash", "[": "bracket_left",
    "]": "bracket_right", "{": "shift-bracket_left", "}": "shift-bracket_right",
    "<": "shift-comma", ">": "shift-dot", "~": "shift-grave", "`": "grave_accent",
    "^": "shift-6",
}


def _keyname(ch: str) -> str:
    """Map one ASCII char to a qemu sendkey key name."""
    if ch in _KEYMAP:
        return _KEYMAP[ch]
    low = ch.lower()
    if low != ch:                       # uppercase letter
        return "shift-" + low
    if ("a" <= ch <= "z") or ("0" <= ch <= "9"):
        return ch
    raise SystemExit("easyfsmod: no sendkey mapping for %r" % ch)
