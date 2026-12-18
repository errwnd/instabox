#!/usr/bin/env bash
# Host setup (Debian/Ubuntu). Safe to re-run: it also applies config and image changes.
set -euo pipefail
[[ $EUID -eq 0 ]] || exec sudo "$0" "$@"
cd "$(dirname "$0")"

SUBNET=172.30.0.0/16
ADMIN=${SUDO_USER:-root}
IP=$(hostname -I | awk '{print $1}')

command -v docker >/dev/null || curl -fsSL https://get.docker.com | sh

if ! command -v runsc >/dev/null; then
  curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
    > /etc/apt/sources.list.d/gvisor.list
  apt-get update && apt-get install -y runsc
fi

# SSH server program for ./ui.py's sandbox logins (it runs its own, as your user, on
# SB_SSH_PORT). Installing openssh-server would also open the system SSH service on port
# 22; if this script installed it, turn that off again.
if [[ ! -x /usr/sbin/sshd ]]; then
  apt-get install -y openssh-server
  systemctl disable --now ssh.service ssh.socket >/dev/null 2>&1 || true
fi

# gVisor settings:
#   --allow-suid    sudo works inside a sandbox (the sandbox is the security boundary)
#   --overlay2=none system changes (apt installs, /etc) go to Docker's storage and survive
#                   restarts; gVisor's default keeps them in a layer that is thrown away
#   --platform=kvm  fastest syscall path on bare metal; systrap (default) elsewhere
args=(--allow-suid --overlay2=none)
[[ -w /dev/kvm ]] && args+=(--platform=kvm)
before=$(md5sum /etc/docker/daemon.json 2>/dev/null || true)
runsc install -- "${args[@]}"
[[ $before == "$(md5sum /etc/docker/daemon.json)" ]] || systemctl restart docker

# Sandboxes can't talk to each other (icc=false).
docker network inspect sb-net >/dev/null 2>&1 ||
  docker network create --subnet "$SUBNET" -o com.docker.network.bridge.enable_icc=false sb-net

# State shared by root's cron, the services and anyone in the docker group.
install -d -m 2775 -g docker /var/lib/sb /var/lib/sb/backups

# Site config, read by sb, the dashboard and the gateway. Missing keys are added on
# every run, existing values are kept. Edit it, then re-run setup.sh.
touch /etc/sb.conf && chgrp docker /etc/sb.conf && chmod 640 /etc/sb.conf
add() { grep -q "^$1=" /etc/sb.conf || printf '%s\n' "${3:+# $3}" "$1=$2" | sed '/^$/d' >> /etc/sb.conf; }
add SB_BIND 0.0.0.0 "Where sandbox terminals listen: 127.0.0.1 = this machine only, 0.0.0.0 = the network."
add SB_HOST "" "Address shown in sandbox URLs (empty = this machine's first IP)."
add SB_DNS '"1.1.1.1 8.8.8.8"'
add SB_POOL 5
add SB_UI_BIND 0.0.0.0 "Dashboard: listen address, port and login password (user: admin)."
add SB_UI_PORT 8080
add SB_UI_PASSWORD "$(head -c 18 /dev/urandom | base64 | tr '+/' 'xy')"
add SB_DOMAIN "${IP//./-}.sslip.io" "Gateway: NAME.<domain> and NAME--PORT.<domain> must resolve to this machine. sslip.io does that for any IP (needs internet DNS; update it if the IP changes), or use your own wildcard DNS name."
add SB_GATEWAY_BIND 0.0.0.0
add SB_GATEWAY_PORT 8000
add SB_SSH_PORT 2222 "SSH into sandboxes: ssh -p 2222 <user running ui.py>@<this machine>; the key decides the sandbox."
add SB_SSH_BIND 0.0.0.0
add SB_BACKUP_CMD "" "Optional upload after each nightly backup; {} is the archive, e.g. rclone copy {} s3:bucket/sb"
. /etc/sb.conf

docker build -t sb-image .

# Firewall rules at boot (the only thing that runs without ./ui.py; it exits right away).
cat > /etc/systemd/system/sb-firewall.service <<EOF
[Unit]
Description=sb egress firewall rules
After=docker.service
Requires=docker.service

[Service]
Type=oneshot
ExecStart=$(pwd)/sb firewall

[Install]
WantedBy=multi-user.target
EOF
# Nothing else starts by itself: ./ui.py runs the dashboard, gateway, spares, idle check
# and backups, and stops them all on exit. Remove what older versions installed.
systemctl disable --now sb-ui sb-gateway >/dev/null 2>&1 || true
rm -f /etc/systemd/system/sb-ui.service /etc/systemd/system/sb-gateway.service /etc/cron.d/sb /etc/cron.d/sb-reap
systemctl daemon-reload
systemctl enable sb-firewall >/dev/null 2>&1
systemctl restart sb-firewall

# Let devices on private networks reach the dashboard and gateway through ufw. (Sandbox
# terminal ports don't need this: Docker's published ports bypass ufw.)
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  for port in "${SB_UI_PORT:-8080}" "${SB_GATEWAY_PORT:-8000}" "${SB_SSH_PORT:-2222}"; do
    for net in 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16; do
      ufw allow from "$net" to any port "$port" proto tcp >/dev/null
    done
  done
fi

# Remove spare sandboxes so the next ./ui.py starts fresh ones from the current image
# and config. User sandboxes keep theirs until upgraded (sb upgrade NAME keeps the home).
./sb repool
docker update --restart no $(docker ps -aq --filter label=sb=1) >/dev/null 2>&1 || true

host=${SB_HOST:-$IP}
[[ $SB_UI_BIND == 0.0.0.0 ]] || host=$SB_UI_BIND
echo
echo "ok. Start everything with ./ui.py (Ctrl+C stops the gateway and all sandboxes)."
echo "  Dashboard: http://$host:${SB_UI_PORT:-8080}  user: admin  password: grep PASSWORD /etc/sb.conf"
echo "  Gateway:   http://NAME.$SB_DOMAIN:${SB_GATEWAY_PORT:-8000}"
echo "  SSH:       ssh -p ${SB_SSH_PORT:-2222} $ADMIN@$host  (add keys under More > SSH, or sb ssh-key NAME add)"
echo "  MCP:       claude mcp add sb -- $(pwd)/mcp_server.py"
