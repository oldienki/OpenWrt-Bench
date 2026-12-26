FROM ubuntu:24.04 AS uboot-src

ENV DEBIAN_FRONTEND=noninteractive
ARG UBOOT_VERSION=2024.10
ARG UBOOT_SHA256=6c99df5f9402d05b5a5cfc60f941f0a584d0d9355fce46261bef008487a0f6c4

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN curl -fsSL "https://github.com/u-boot/u-boot/archive/refs/tags/v${UBOOT_VERSION}.tar.gz" -o u-boot.tar.gz \
    && echo "${UBOOT_SHA256}  u-boot.tar.gz" | sha256sum -c - \
    && tar -xzf u-boot.tar.gz --strip-components=1 \
    && rm u-boot.tar.gz


# Separate builder stages avoid Ubuntu's gcc-multilib vs gcc-aarch64-linux-gnu apt conflict
# and allow Docker BuildKit to compile both U-Boot targets in parallel.
FROM ubuntu:24.04 AS uboot-x86

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc-multilib \
    bison \
    flex \
    bc \
    device-tree-compiler \
    swig \
    libssl-dev \
    libgnutls28-dev \
    uuid-dev \
    zlib1g-dev \
    python3 \
    python3-dev \
    python3-setuptools \
    python3-pyelftools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY --from=uboot-src /src /src

# Use qemu-x86_defconfig (32-bit U-Boot proper without SPL): runs under full KVM (-enable-kvm -cpu host)
# and natively boots 64-bit x86_64 Linux bzImage kernels via zboot (TFTP or virtio disk).
RUN make O=build-x86_64 qemu-x86_defconfig \
    && ./scripts/config --file build-x86_64/.config \
        --enable VIRTIO \
        --enable VIRTIO_PCI \
        --enable VIRTIO_NET \
        --enable VIRTIO_BLK \
        --enable CMD_TFTPBOOT \
        --enable CMD_ZBOOT \
        --enable CMD_FS_GENERIC \
        --enable FS_FAT \
        --enable FS_EXT4 \
        --enable DOS_PARTITION \
        --enable EFI_PARTITION \
        --set-val BOOTDELAY 5 \
    && make O=build-x86_64 olddefconfig \
    && make O=build-x86_64 -j"$(nproc)" \
    && mkdir -p /opt/u-boot/x86_64 \
    && cp build-x86_64/u-boot.rom /opt/u-boot/x86_64/u-boot.rom


FROM ubuntu:24.04 AS uboot-arm64

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc-aarch64-linux-gnu \
    bison \
    flex \
    bc \
    device-tree-compiler \
    swig \
    libssl-dev \
    libgnutls28-dev \
    uuid-dev \
    zlib1g-dev \
    python3 \
    python3-dev \
    python3-setuptools \
    python3-pyelftools \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY --from=uboot-src /src /src

RUN make O=build-arm64 CROSS_COMPILE=aarch64-linux-gnu- qemu_arm64_defconfig \
    && ./scripts/config --file build-arm64/.config \
        --enable VIRTIO \
        --enable VIRTIO_PCI \
        --enable VIRTIO_NET \
        --enable VIRTIO_BLK \
        --enable CMD_TFTPBOOT \
        --enable CMD_BOOTI \
        --set-val BOOTDELAY 5 \
    && make O=build-arm64 CROSS_COMPILE=aarch64-linux-gnu- olddefconfig \
    && make O=build-arm64 CROSS_COMPILE=aarch64-linux-gnu- -j"$(nproc)" u-boot.bin \
    && mkdir -p /opt/u-boot/aarch64 \
    && cp build-arm64/u-boot.bin /opt/u-boot/aarch64/u-boot.bin


FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    qemu-system-x86 \
    qemu-system-arm \
    qemu-utils \
    iproute2 \
    iputils-ping \
    socat \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY --from=uboot-x86 /opt/u-boot/x86_64 /opt/u-boot/x86_64
COPY --from=uboot-arm64 /opt/u-boot/aarch64 /opt/u-boot/aarch64
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
