#!/bin/bash
# One-shot n8n server setup for Ubuntu (Google Cloud or Oracle). Safe to run on every boot.
# Installs Docker, then runs n8n behind Caddy with free automatic HTTPS on <ip>.sslip.io
exec > >(tee -a /var/log/n8n-setup.log) 2>&1
echo "=== $(date) setup start"

# small swap so n8n never runs out of memory on a small machine
if ! swapon --show | grep -q swapfile; then
  fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
  grep -q swapfile /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# at first boot the cloud's own agents also use apt, so wait and retry instead of failing
for i in $(seq 1 20); do
  command -v docker >/dev/null && break
  while fuser /var/lib/dpkg/lock-frontend /var/lib/apt/lists/lock >/dev/null 2>&1; do echo "apt busy, waiting"; sleep 10; done
  curl -fsSL https://get.docker.com | sh && break
  echo "docker install try $i failed, retrying in 30 s"; sleep 30
done
command -v docker >/dev/null || { echo "docker install failed"; exit 1; }

# public IP: Google metadata first, else ask a public echo service (Oracle)
IP=$(curl -s -H "Metadata-Flavor: Google" http://metadata.google.internal/computeMetadata/v1/instance/network-interfaces/0/access-configs/0/external-ip || true)
[ -z "$IP" ] && IP=$(curl -s https://api.ipify.org)
DOMAIN="${IP//./-}.sslip.io"
echo "domain: $DOMAIN"

mkdir -p /opt/n8n && cd /opt/n8n
cat > docker-compose.yml <<EOF
services:
  n8n:
    image: docker.n8n.io/n8nio/n8n:latest
    restart: always
    environment:
      - N8N_HOST=$DOMAIN
      - N8N_PROTOCOL=https
      - N8N_PORT=5678
      - WEBHOOK_URL=https://$DOMAIN/
      - GENERIC_TIMEZONE=Asia/Kolkata
      - TZ=Asia/Kolkata
      - N8N_RUNNERS_ENABLED=true
      - N8N_DIAGNOSTICS_ENABLED=false
    volumes:
      - n8n_data:/home/node/.n8n
  caddy:
    image: caddy:2
    restart: always
    ports:
      - "80:80"
      - "443:443"
    command: caddy reverse-proxy --from $DOMAIN --to n8n:5678
    volumes:
      - caddy_data:/data
volumes:
  n8n_data:
  caddy_data:
EOF
docker compose up -d
echo "https://$DOMAIN" > /opt/n8n/URL
echo "=== $(date) setup done: https://$DOMAIN"
