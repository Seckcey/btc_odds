#!/usr/bin/env bash
set -euo pipefail

# Ubuntu 24.04 LTS bootstrap for Kalshi KXBTC15M Research Lab (Public HTTPS + Auth)
# Run as a sudo-capable user on the fresh Proxmox Ubuntu VM.

BASE_DIR="/srv/kalshi-btc-lab"
APP_DIR="${BASE_DIR}/app"
DATA_DIR="${BASE_DIR}/data"
SECRETS_DIR="${BASE_DIR}/secrets"
CADDY_DIR="${BASE_DIR}/caddy"
REPO_URL="https://github.com/Seckcey/btc_odds.git"

echo "==> Installing base packages & Docker Engine..."
sudo apt-get update
sudo apt-get install -y ca-certificates curl git ufw rsync python3

if ! command -v docker >/dev/null 2>&1; then
  sudo install -m 0755 -d /etc/apt/keyrings
  sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  sudo chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" | \
    sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  sudo usermod -aG docker "${USER}"
fi

echo "==> Configuring UFW firewall (22, 80, 443 only)..."
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw allow 443/udp
sudo ufw --force enable

echo "==> Creating /srv/kalshi-btc-lab layout..."
sudo mkdir -p "${APP_DIR}" "${DATA_DIR}"/{raw,state,parquet,logs,research} "${SECRETS_DIR}" "${CADDY_DIR}"
sudo chown -R 1000:1000 "${DATA_DIR}"
sudo chown -R "${USER}:${USER}" "${APP_DIR}" "${SECRETS_DIR}" "${CADDY_DIR}"
chmod 700 "${SECRETS_DIR}"

if [ ! -d "${APP_DIR}/.git" ]; then
  git clone "${REPO_URL}" "${APP_DIR}"
else
  git -C "${APP_DIR}" pull --ff-only
fi

cp -n "${APP_DIR}/deploy/proxmox-vm/Caddyfile.example" "${CADDY_DIR}/Caddyfile"

read -rp "Enter public DNS domain (e.g. btc-odds.example.com): " PUBLIC_DOMAIN
read -rp "Enter dashboard admin username [admin]: " ADMIN_USER
ADMIN_USER="${ADMIN_USER:-admin}"

cat <<EOF > "${APP_DIR}/deploy/proxmox-vm/.env"
KALSHI_PUBLIC_DOMAIN=${PUBLIC_DOMAIN}
EOF
chmod 600 "${APP_DIR}/deploy/proxmox-vm/.env"

echo "==> Building application image..."
cd "${APP_DIR}/deploy/proxmox-vm"
sudo docker compose -f compose.public.yaml build

echo "==> Generating session secret & scrypt password hash..."
SESSION_SECRET=$(sudo docker compose -f compose.public.yaml run --rm --no-deps collector python -m kalshi_btc_lab.cli generate-secret)
echo "Enter dashboard password (minimum 12 characters):"
PW_HASH=$(sudo docker compose -f compose.public.yaml run --rm --no-deps -i collector python -m kalshi_btc_lab.cli hash-password)

cat <<EOF > "${SECRETS_DIR}/runtime.env"
EXECUTION_MODE=paper_readonly
KALSHI_SERIES_TICKER=KXBTC15M
AUTH_ENABLED=true
DASHBOARD_USERNAME=${ADMIN_USER}
DASHBOARD_PASSWORD_HASH='${PW_HASH}'
DASHBOARD_SESSION_SECRET=${SESSION_SECRET}
COOKIE_SECURE=true
SESSION_TTL_SECONDS=43200
TRUSTED_PROXY_COUNT=1
DISPLAY_TIMEZONE=America/Los_Angeles
KALSHI_API_BASE=https://external-api.kalshi.com/trade-api/v2
POLL_INTERVAL_SECONDS=2.0
HTTP_TIMEOUT_SECONDS=8.0
STALE_AFTER_SECONDS=5.0
ORDERBOOK_DEPTH=0
SETTLED_REFRESH_SECONDS=60.0
PARQUET_REFRESH_SECONDS=300.0
KALSHI_WS_URL=wss://external-api-ws.kalshi.com/trade-api/ws/v2
KALSHI_API_KEY_ID=
KALSHI_PRIVATE_KEY_PATH=
KALSHI_SUBSCRIPTIONS_ENABLE_BRTI=true
DATA_DIR=/data
RESEARCH_DIR=/data/research/kalshi_research
HTTP_HOST=0.0.0.0
HTTP_PORT=8000
LOG_LEVEL=INFO
EOF
chmod 600 "${SECRETS_DIR}/runtime.env"

echo "==> Ready! Copy your research archive into ${DATA_DIR}/research/kalshi_research (or rsync existing /data), then run:"
echo "    cd ${APP_DIR}/deploy/proxmox-vm && sudo docker compose -f compose.public.yaml up -d"
