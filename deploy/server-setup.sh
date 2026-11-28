#!/bin/sh
# One-time setup for a fresh Ubuntu 22.04/24.04 server. Run as root (deploy.ps1 does this for you).
set -eu
export DEBIAN_FRONTEND=noninteractive

if ! command -v docker >/dev/null 2>&1; then
  apt-get update -q
  apt-get install -y -q ca-certificates curl gnupg unattended-upgrades
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update -q
  apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker            # start Docker (and the app) automatically after reboots

# Automatic security updates
dpkg-reconfigure -f noninteractive unattended-upgrades || true

# Firewall: SSH + web only
if [ -f /etc/iptables/rules.v4 ] && grep -q REJECT /etc/iptables/rules.v4; then
  # Oracle Cloud images ship their own iptables rules (and must not use ufw):
  # open 80/443 just before the catch-all REJECT and persist the change.
  for port in 80 443; do
    if ! iptables -C INPUT -p tcp -m state --state NEW --dport "$port" -j ACCEPT 2>/dev/null; then
      pos=$(iptables -L INPUT --line-numbers -n | awk '/REJECT/ {print $1; exit}')
      iptables -I INPUT "${pos:-1}" -p tcp -m state --state NEW --dport "$port" -j ACCEPT
    fi
  done
  netfilter-persistent save >/dev/null 2>&1 || iptables-save > /etc/iptables/rules.v4
else
  command -v ufw >/dev/null 2>&1 || apt-get install -y -q ufw
  ufw allow OpenSSH >/dev/null
  ufw allow 80/tcp >/dev/null
  ufw allow 443/tcp >/dev/null
  ufw --force enable >/dev/null
fi

# Swap so small servers don't run out of memory during builds
if ! swapon --show | grep -q /swapfile; then
  mem_kb=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
  if [ "$mem_kb" -lt 2000000 ]; then SWAP=3G; else SWAP=2G; fi
  fallocate -l "$SWAP" /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile
  grep -q /swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  sysctl -q vm.swappiness=20 && echo 'vm.swappiness=20' > /etc/sysctl.d/99-trading-ai.conf
fi

mkdir -p /opt/trading-ai/backups
chmod 700 /opt/trading-ai/backups   # backups contain the full ledger
echo "server ready"
