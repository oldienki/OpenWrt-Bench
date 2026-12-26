FROM alpine:3.21

RUN apk add --no-cache \
    iproute2 \
    curl \
    wget \
    iperf3 \
    tcpdump \
    bind-tools \
    mtr \
    socat \
    dnsmasq \
    openssh-client \
    python3 \
    iputils

COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
