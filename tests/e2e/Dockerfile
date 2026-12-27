ARG BASE=debian:12
FROM ${BASE}
ENV container=docker
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update -q && apt-get install -y -q --no-install-recommends \
      systemd systemd-sysv dbus openssh-server expect git sudo make \
      python3 python3-venv python3-pip ca-certificates procps \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -s /bin/bash admin \
 && echo 'admin:sudo-pass' | chpasswd && usermod -aG sudo admin
STOPSIGNAL SIGRTMIN+3
CMD ["/sbin/init"]
