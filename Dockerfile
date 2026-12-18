# syntax=docker/dockerfile:1
# Sandbox image: a minimal but complete Debian machine for coding agents.
# Services work through a systemctl stand-in (real systemd can't run under gVisor).
FROM node:24-trixie-slim AS node

FROM debian:trixie-slim

ARG TTYD_VERSION=1.7.7
# docker-systemctl-replacement (EUPL-1.2), pinned to a commit.
ARG SYSTEMCTL_REF=15a2509551306789afbba32a47360365355a9bc4
ARG TARGETARCH
ENV LANG=C.UTF-8 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# Base system and developer tools.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl wget gnupg git openssh-client sudo less vim-tiny nano \
      procps htop psmisc iproute2 iputils-ping dnsutils \
      tmux cron logrotate \
      build-essential pkg-config ripgrep fd-find jq unzip zip xz-utils file gh \
      python3 python3-pip python3-venv python3-dev openssh-sftp-server rsync \
 && ln -s /usr/bin/fdfind /usr/local/bin/fd \
 && rm -rf /var/lib/apt/lists/*

# Node 24 from the official image (Debian's is older).
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && ln -s ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack

# Agent CLI, package managers, headless Chromium for web testing.
RUN npm install -g @anthropic-ai/claude-code pnpm playwright \
 && playwright install --with-deps chromium \
 && chmod -R a+rwX /opt/ms-playwright \
 && curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh \
 && npm cache clean --force && rm -rf /var/lib/apt/lists/* /root/.cache

# Web terminal, and systemctl stand-in. The divert keeps it in place if a package
# later installs real systemd. Debian's policy-rc.d (blocks services from starting on
# install, meant for image builds) is removed and /sbin/init exists, so `apt install`
# starts services as usual (Debian's invoke-rc.d blocks them when there's no init).
COPY --chmod=755 systemctl-wrapper /usr/local/lib/sb-systemctl
RUN case "$TARGETARCH" in arm64) a=aarch64 ;; *) a=x86_64 ;; esac \
 && curl -fsSL -o /usr/local/bin/ttyd \
      "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.${a}" \
 && chmod +x /usr/local/bin/ttyd \
 && dpkg-divert --local --rename --add /usr/bin/systemctl \
 && curl -fsSL -o /usr/local/lib/systemctl3.py \
      "https://raw.githubusercontent.com/gdraheim/docker-systemctl-replacement/${SYSTEMCTL_REF}/files/docker/systemctl3.py" \
 && chmod +x /usr/local/lib/systemctl3.py \
 && mv /usr/local/lib/sb-systemctl /usr/bin/systemctl \
 && systemctl enable cron \
 && rm -f /usr/sbin/policy-rc.d \
 && ln -s /usr/local/bin/sb-init /sbin/init \
 && useradd -m -s /bin/bash -u 1000 dev \
 && echo 'dev ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/dev

# Secrets set with `sb secret` (KEY='value' lines) are exported in every login shell.
COPY <<'EOF' /etc/profile.d/sb-env.sh
[ -r "$HOME/.config/sb/env" ] && { set -a; . "$HOME/.config/sb/env"; set +a; }
EOF

COPY <<'EOF' /etc/tmux.conf
set -g mouse on
set -g history-limit 50000
set -g default-terminal "tmux-256color"
EOF

# Boot: start enabled services, then the web terminal. tmux keeps the session (and any
# agent running in it) alive when the browser tab closes; reopening reattaches.
COPY --chmod=755 <<'EOF' /usr/local/bin/sb-init
#!/bin/bash
mkdir -p /run/systemd/system      # tells Debian package scripts to use systemctl
systemctl default >/var/log/sb-init.log 2>&1 &   # services start alongside the terminal
cd /home/dev
exec runuser -u dev -- env HOME=/home/dev USER=dev SHELL=/bin/bash \
  ttyd -W -p 7681 -c "$SB_AUTH" tmux new -A -s main
EOF

WORKDIR /home/dev
EXPOSE 7681
# SB_AUTH ("user:pass") is set per sandbox by `sb create`.
CMD ["/usr/local/bin/sb-init"]
