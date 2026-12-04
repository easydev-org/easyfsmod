# easyfsmod 运行时镜像（方案 2：内置 qemu + 一套 appliance 盘 + 内核，离线开箱即用）。
#
# **两个独立镜像，不是一个塞两套**：:debian 只装 debian appliance，:freebsd 只装 freebsd appliance。
# 这样每个镜像只带自己那套（体积、职责分离），用户按目标 fs 拉对应镜像：
#
#   docker run --rm --device /dev/kvm \
#     -v /path/to/disk.qcow2:/work/disk.qcow2 -v /path/to/out:/work/out \
#     ghcr.io/easydev-org/easyfsmod:debian \
#     --fs ext4 --source /work/disk.qcow2 --output /work/out/out.raw \
#     --op 'ls /etc' --put ./motd:/etc/motd
#
#   ghcr.io/easydev-org/easyfsmod:freebsd   # 处理 ufs/ufs2/zfs
#
# 构建时用 `--build-arg APPLIANCE=debian|freebsd` 选择只 COPY 哪一套 appliance（build context 里
# appliance/<APPLIANCE>/ 由 CI 预下载好）。EASYFSMOD_APPLIANCE_DIR 指向内置盘，运行时不联网拉。
#
# 需要宿主 --device /dev/kvm（无 KVM 则 QEMU 用 TCG，慢）。目标盘通过 -v 挂进来。
FROM debian:trixie-slim

# 只装一套 appliance：debian 或 freebsd（CI 用 --build-arg 传）。
ARG APPLIANCE=debian

ENV DEBIAN_FRONTEND=noninteractive \
    EASYFSMOD_APPLIANCE_DIR=/opt/easyfsmod \
    EASYFSMOD_WORK=/work

RUN apt-get update && apt-get install -y --no-install-recommends \
        qemu-system-x86 qemu-utils zstd ca-certificates python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*

# easyfsmod 无 Python 运行时依赖，直接装（不联网拉任何 Python 包）。
# 只 COPY 源码（不含 appliance/）——用精确路径而不是 `COPY . /src`，否则 8GiB 稀疏盘会随源码
# 被拷成一个层，最后 COPY appliance/ 再拷一次 → 镜像里两份盘（实测每个镜像两个 ~245MiB 层）。
WORKDIR /src
COPY pyproject.toml README.md ./
COPY easyfsmod ./easyfsmod
RUN python3 -m pip install --break-system-packages --no-cache-dir --no-deps . \
    && rm -rf /src

# 只 COPY 选中的那一套 appliance（盘 + 内核）到 /opt/easyfsmod/<APPLIANCE>/。
# 8GiB 稀疏盘在 docker 层里被 gzip 压到几百 MiB（零块压没了，不会实体化）。
# macOS 是一组文件（recovery.dmg + boot.img + macos.rom + macos.vars + agent），同样整目录 COPY。
COPY appliance/${APPLIANCE}/ /opt/easyfsmod/${APPLIANCE}/

WORKDIR /work
ENTRYPOINT ["easyfsmod"]
CMD ["--help"]
