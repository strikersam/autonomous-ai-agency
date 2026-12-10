#!/usr/bin/env bash
# One-time host hardening + Docker install for a fresh Hoody Linux server.
# Run as root ON THE SERVER:  sudo bash bootstrap.sh "<ssh public key line>"
# Idempotent: safe to re-run. Targets Debian/Ubuntu (apt).
set -euo pipefail

PUBKEY="${1:?usage: bootstrap.sh '<ssh-ed25519 AAAA... comment>'}"
APP_USER="agency"
APP_DIR="/opt/agency"

[[ $EUID -eq 0 ]] || { echo "run as root" >&2; exit 1; }
command -v apt-get >/dev/null || { echo "apt-get not found: this script targets Debian/Ubuntu" >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y --no-install-recommends ca-certificates curl git ufw fail2ban unattended-upgrades

# Docker Engine + compose plugin from Docker's apt repo.
if ! command -v docker >/dev/null; then
  install -m 0755 -d /etc/apt/keyrings
  . /etc/os-release
  curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -y
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker

# Non-root deploy user with the given key.
id "$APP_USER" >/dev/null 2>&1 || useradd -m -s /bin/bash "$APP_USER"
usermod -aG docker "$APP_USER"
install -d -m 700 -o "$APP_USER" -g "$APP_USER" "/home/$APP_USER/.ssh"
AUTH="/home/$APP_USER/.ssh/authorized_keys"
touch "$AUTH"
grep -qxF "$PUBKEY" "$AUTH" || echo "$PUBKEY" >> "$AUTH"
chown "$APP_USER:$APP_USER" "$AUTH"; chmod 600 "$AUTH"
install -d -m 750 -o "$APP_USER" -g "$APP_USER" "$APP_DIR"

# SSH: keys only, no root login. Verify the agency login works BEFORE closing your root session.
cat > /etc/ssh/sshd_config.d/10-agency-hardening.conf <<'CONF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
CONF
sshd -t && systemctl reload ssh 2>/dev/null || systemctl reload sshd

# Firewall: SSH + HTTP(S) only. Backend port 8001 stays private behind Caddy.
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw --force enable

systemctl enable --now fail2ban unattended-upgrades

echo "bootstrap done. Next: ssh as $APP_USER, clone the repo into $APP_DIR, see docs/deploy/hoody.md"
df -h / | tail -1
