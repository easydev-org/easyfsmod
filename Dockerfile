# easyfsmod 运行时镜像（方案 2：内置 qemu + debian appliance 盘 + 内核，离线开箱即用）。
#
# 用法：
#   docker run --rm --device /dev/kvm \
#     -v /path/to/disk.qcow2:/work/disk.qcow2 \
#     -v /path/to/out:/work/out \
#     ghcr.io/easydev-org/easyfsmod:debian \
#     --fs ext4 --source /work/disk.qcow2 --output /work/out/out.raw \
#     --op 'ls /etc' --put ./motd:/etc/motd
#
# 内置：qemu-system-x86_64、qemu-img、easyfsmod 及其依赖；debian appliance 盘 + 内核（预置在
# /opt/easyfsmod/debian），EASYFSMOD_APPLIANCE_DIR 指向它，运行时不联网拉镜像。
#
# 需要宿主 --device /dev/kvm（无 KVM 则 QEMU 用 TCG，慢）。改盘的目标盘通过 -v 挂进来。
FROM debian:trixie-slim

ENV DEBIAN_FRONTEND=noninteractive \
    EASYFSMOD_APPLIANCE_DIR=/opt/easyfsmod \
    EASYFSMOD_WORK=/work

RUN apt-get update && apt-get install -y --no-install-recommends \
        qemu-system-x86 qemu-utils zstd ca-certificates python3 python3-pip \
    && rm -rf /var/lib/apt/lists/*

# easyfsmod 无 Python 运行时依赖，直接装（不联网拉任何 Python 包）。
WORKDIR /src
COPY . /src
RUN python3 -m pip install --break-system-packages --no-cache-dir --no-deps . \
    && rm -rf /src

# 预置 debian appliance 盘 + 内核：构建时从 ghcr 拉好放进镜像（离线可用）。
# CI 会把 easyfsmod-debian.raw + vmlinuz 预下载到 build context 的 appliance/debian/。
COPY appliance/debian/ /opt/easyfsmod/debian/

# 预置 freebsd appliance（8GiB 稀疏 UFS2 + 内核）。和 debian 一样直接 COPY——8GiB 稀疏盘在 docker
# 层里像 debian 的 8GiB ext4 一样被 gzip 压到几百 MiB（零块压没了，不会实体化成 8GiB）。
COPY appliance/freebsd/ /opt/easyfsmod/freebsd/

WORKDIR /work
ENTRYPOINT ["easyfsmod"]
CMD ["--help"]