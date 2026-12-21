#!/usr/bin/env bash
set -euo pipefail

# Ubuntu 24.04 LTS complete setup script for Kalshi KXBTC15M Research Lab
# Configures OS tooling, Docker Engine, UFW firewall, TLS reverse proxy (Caddy),
# scrypt dashboard auth, /usr/local/bin/kalshi-lab CLI, and verifies tests before boot.

BASE_DIR="/srv/kalshi-btc-lab"
APP_DIR="${BASE_DIR}/app"
DATA_DIR="${BASE_DIR}/data"
SECRETS_DIR="${BASE_DIR}/secrets"
KEYS_DIR="${BASE_DIR}/keys"
CADDY_DIR="${BASE_DIR}/caddy"
REPO_URL="${REPO_URL:-https://github.com/Seckcey/btc_odds.git}"
REPO_BRANCH="${REPO_BRANCH:-main}"
IMAGE_TAG="kalshi-btc-lab:0.2.0"

if [ "$(id -u)" -eq 0 ]; then
  SUDO=""
  TARGET_USER="${SUDO_USER:-root}"
else
  if ! command -v sudo >/dev/null 2>&1; then
    echo "ERROR: Please run as root or install sudo." >&2
    exit 1
  fi
  SUDO="sudo"
  TARGET_USER="${USER}"
fi

TARGET_GROUP="$(id -gn "${TARGET_USER}")"

run_as_target_user() {
  if [ "$(id -u)" -eq 0 ] && [ "${TARGET_USER}" != "root" ]; then
    sudo -u "${TARGET_USER}" "$@"
  else
    "$@"
  fi
}

prompt_tty() {
  local prompt_msg="$1"
  local default_val="${2:-}"
  local reply=""
  if [ -r /dev/tty ]; then
    IFS= read -r -p "${prompt_msg}" reply < /dev/tty || true
  else
    IFS= read -r -p "${prompt_msg}" reply || true
  fi
  if [ -z "${reply}" ]; then
    reply="${default_val}"
  fi
  printf '%s' "${reply}"
}

prompt_secret_tty() {
  local prompt_msg="$1"
  local reply=""
  if [ -r /dev/tty ]; then
    IFS= read -r -s -p "${prompt_msg}" reply < /dev/tty
    printf '\n' > /dev/tty
  else
    IFS= read -r -s -p "${prompt_msg}" reply
    printf '\n' >&2
  fi
  printf '%s' "${reply}"
}

if ! command -v apt-get >/dev/null 2>&1; then
  echo "ERROR: This script targets Ubuntu/Debian systems with apt-get." >&2
  exit 1
fi

if [ -r /etc/os-release ]; then
  . /etc/os-release
  echo "==> Detected OS: ${PRETTY_NAME:-Ubuntu}"
fi

echo "==> Installing base packages, time sync, unattended security updates, and Proxmox agent..."
export DEBIAN_FRONTEND=noninteractive
${SUDO} apt-get update -y
${SUDO} apt-get install -y \
  ca-certificates curl git ufw rsync python3 jq \
  chrony unattended-upgrades qemu-guest-agent

${SUDO} systemctl enable --now chrony >/dev/null 2>&1 || true
${SUDO} timedatectl set-ntp true >/dev/null 2>&1 || true
${SUDO} systemctl enable --now fstrim.timer >/dev/null 2>&1 || true
if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt -v >/dev/null 2>&1; then
  ${SUDO} systemctl enable --now qemu-guest-agent >/dev/null 2>&1 || true
fi

echo "==> Installing Docker Engine + Compose plugin (if missing)..."
if ! command -v docker >/dev/null 2>&1; then
  ${SUDO} install -m 0755 -d /etc/apt/keyrings
  ${SUDO} curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  ${SUDO} chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  ARCH="$(dpkg --print-architecture)"
  echo "deb [arch=${ARCH} signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" | \
    ${SUDO} tee /etc/apt/sources.list.d/docker.list >/dev/null
  ${SUDO} apt-get update -y
  ${SUDO} apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
${SUDO} systemctl enable --now docker
if [ "${TARGET_USER}" != "root" ]; then
  ${SUDO} usermod -aG docker "${TARGET_USER}" || true
fi

echo "==> Configuring UFW firewall (inbound 22/tcp, 80/tcp, 443/tcp, 443/udp only)..."
${SUDO} ufw default deny incoming
${SUDO} ufw default allow outgoing
${SUDO} ufw allow 22/tcp
${SUDO} ufw allow 80/tcp
${SUDO} ufw allow 443/tcp
${SUDO} ufw allow 443/udp
${SUDO} ufw --force enable

echo "==> Preparing /srv/kalshi-btc-lab directory layout..."
${SUDO} mkdir -p "${BASE_DIR}" "${DATA_DIR}"/{raw,state,parquet,logs,research,quiet,quiet-comparisons/report,maker/report,lab/report,lab/inbox,favorites/report} "${SECRETS_DIR}" "${KEYS_DIR}" "${CADDY_DIR}"
${SUDO} chown -R "${TARGET_USER}:${TARGET_GROUP}" "${BASE_DIR}" "${SECRETS_DIR}" "${CADDY_DIR}"
${SUDO} chown -R 1000:1000 "${DATA_DIR}" "${KEYS_DIR}"
${SUDO} chmod 700 "${SECRETS_DIR}" "${KEYS_DIR}"

echo "==> Fetching Kalshi Research Lab source (${REPO_URL} @ ${REPO_BRANCH})..."
if [ ! -d "${APP_DIR}/.git" ]; then
  if [ -d "${APP_DIR}" ]; then
    ${SUDO} rmdir "${APP_DIR}" 2>/dev/null || {
      echo "ERROR: ${APP_DIR} exists without .git and is not empty." >&2
      exit 1
    }
  fi
  run_as_target_user git clone --branch "${REPO_BRANCH}" "${REPO_URL}" "${APP_DIR}"
else
  run_as_target_user git -C "${APP_DIR}" fetch origin "${REPO_BRANCH}"
  run_as_target_user git -C "${APP_DIR}" checkout "${REPO_BRANCH}"
  run_as_target_user git -C "${APP_DIR}" pull --ff-only origin "${REPO_BRANCH}"
fi

echo "==> Configuring HTTPS domain (or temporary IP-only self-signed HTTPS)..."
PUBLIC_DOMAIN="${KALSHI_PUBLIC_DOMAIN:-}"
if [ -z "${PUBLIC_DOMAIN}" ]; then
  PUBLIC_DOMAIN="$(prompt_tty 'Enter public DNS domain (e.g. btc-odds.yourdomain.com, or press Enter for IP-only HTTPS tonight): ' '')"
fi

write_caddy_config() {
  local dom="$1"
  if [ -z "${dom}" ] || [ "${dom}" = ":443" ]; then
    local primary_ip=""
    local host_short=""
    local site_addrs=""
    local ip=""
    for ip in $(hostname -I 2>/dev/null || true); do
      case "${ip}" in
        *.*)
          site_addrs="${site_addrs}https://${ip}, "
          if [ -z "${primary_ip}" ]; then
            primary_ip="${ip}"
          fi
          case "${ip}" in
            100.*) primary_ip="${ip}" ;;
          esac
          ;;
      esac
    done
    primary_ip="${primary_ip:-127.0.0.1}"
    host_short="$(hostname -s 2>/dev/null || true)"
    site_addrs="${site_addrs}https://127.0.0.1, https://localhost"
    if [ -n "${host_short}" ] && [ "${host_short}" != "localhost" ]; then
      site_addrs="${site_addrs}, https://${host_short}"
    fi
    cat <<EOF > "${CADDY_DIR}/Caddyfile"
{
	default_sni ${primary_ip}
}

${site_addrs} {
	tls internal
	encode gzip zstd

	request_body {
		max_size 1MB
	}

	reverse_proxy collector:8000
}
EOF
    cat <<'EOF' > "${APP_DIR}/deploy/proxmox-vm/.env"
KALSHI_PUBLIC_DOMAIN=:443
EOF
  else
    cp "${APP_DIR}/deploy/proxmox-vm/Caddyfile.example" "${CADDY_DIR}/Caddyfile"
    cat <<EOF > "${APP_DIR}/deploy/proxmox-vm/.env"
KALSHI_PUBLIC_DOMAIN=${dom}
EOF
  fi
  chmod 600 "${APP_DIR}/deploy/proxmox-vm/.env"
}

write_caddy_config "${PUBLIC_DOMAIN}"

echo "==> Building application container image (${IMAGE_TAG})..."
${SUDO} docker build -t "${IMAGE_TAG}" "${APP_DIR}"

WRITE_RUNTIME_ENV="yes"
if [ -f "${SECRETS_DIR}/runtime.env" ]; then
  KEEP_ENV="$(prompt_tty 'Existing runtime.env detected. Keep existing credentials and settings? [Y/n]: ' 'Y')"
  case "${KEEP_ENV}" in
    [nN]|[nN][oO]) WRITE_RUNTIME_ENV="yes" ;;
    *) WRITE_RUNTIME_ENV="no" ;;
  esac
fi

if [ "${WRITE_RUNTIME_ENV}" = "yes" ]; then
  ADMIN_USER="${DASHBOARD_USERNAME:-}"
  if [ -z "${ADMIN_USER}" ]; then
    ADMIN_USER="$(prompt_tty 'Enter dashboard admin username [admin]: ' 'admin')"
  fi

  PW1="${DASHBOARD_PASSWORD:-}"
  if [ -z "${PW1}" ]; then
    while true; do
      PW1="$(prompt_secret_tty 'Enter dashboard password (minimum 12 characters): ')"
      if [ "${#PW1}" -lt 12 ]; then
        echo "Password must be at least 12 characters. Please try again." >&2
        continue
      fi
      PW2="$(prompt_secret_tty 'Confirm dashboard password: ')"
      if [ "${PW1}" != "${PW2}" ]; then
        echo "Passwords do not match. Please try again." >&2
        unset PW1 PW2
        continue
      fi
      unset PW2
      break
    done
  elif [ "${#PW1}" -lt 12 ]; then
    echo "ERROR: DASHBOARD_PASSWORD must be at least 12 characters." >&2
    exit 1
  fi

  echo "==> Generating cryptographic session secret and scrypt password hash..."
  SESSION_SECRET="$(${SUDO} docker run --rm --user 1000:1000 "${IMAGE_TAG}" python -m kalshi_btc_lab.cli generate-secret)"
  PW_HASH="$(printf '%s\n' "${PW1}" | ${SUDO} docker run --rm -i --user 1000:1000 "${IMAGE_TAG}" python -m kalshi_btc_lab.cli hash-password --stdin)"
  unset PW1

  case "${PW_HASH}" in
    scrypt:*) ;;
    *)
      echo "ERROR: Generated hash did not start with scrypt:" >&2
      exit 1
      ;;
  esac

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
  unset PW_HASH SESSION_SECRET
  chmod 600 "${SECRETS_DIR}/runtime.env"
fi

COMPOSE_FILE="${APP_DIR}/deploy/proxmox-vm/compose.public.yaml"

echo "==> Validating Compose manifest and running container unit tests..."
${SUDO} docker compose -f "${COMPOSE_FILE}" config -q
${SUDO} docker run --rm --user 1000:1000 "${IMAGE_TAG}" python -m pytest -q -o cache_dir=/tmp/pytest_cache

echo "==> Installing /usr/local/bin/kalshi-lab helper command..."
${SUDO} tee /usr/local/bin/kalshi-lab >/dev/null <<'HELPER'
#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="/srv/kalshi-btc-lab"
APP_DIR="${BASE_DIR}/app"
DATA_DIR="${BASE_DIR}/data"
SECRETS_DIR="${BASE_DIR}/secrets"
KEYS_DIR="${BASE_DIR}/keys"
CADDY_DIR="${BASE_DIR}/caddy"
COMPOSE_FILE="${APP_DIR}/deploy/proxmox-vm/compose.public.yaml"

DOCKER=(docker)
if [ "$(id -u)" -ne 0 ] && ! docker info >/dev/null 2>&1; then
  DOCKER=(sudo docker)
fi

compose() {
  "${DOCKER[@]}" compose -f "${COMPOSE_FILE}" "$@"
}

set_kalshi_key() {
  local api_key_id="${1:-}"
  local key_src="${2:-}"
  local sudo_cmd=""
  if [ "$(id -u)" -ne 0 ]; then
    sudo_cmd="sudo"
  fi
  if [ -z "${api_key_id}" ]; then
    read -r -p "Kalshi Read-Only API Key ID: " api_key_id
  fi
  if [ -z "${api_key_id}" ]; then
    echo "ERROR: API Key ID is required." >&2
    exit 1
  fi

  local tmp_key
  tmp_key="$(mktemp)"
  chmod 600 "${tmp_key}"
  trap 'rm -f "${tmp_key}"' RETURN

  if [ -n "${key_src}" ]; then
    if [ ! -r "${key_src}" ]; then
      echo "ERROR: Cannot read key file: ${key_src}" >&2
      exit 1
    fi
    cp "${key_src}" "${tmp_key}"
  else
    echo "Paste your Kalshi Private Key PEM block now (starts with -----BEGIN ...----- and ends with -----END ...-----):"
    while IFS= read -r line; do
      line="${line%$'\r'}"
      printf '%s\n' "${line}" >> "${tmp_key}"
      case "${line}" in
        *"-----END "*) break ;;
      esac
    done
  fi

  "${DOCKER[@]}" run --rm -i --user 1000:1000 kalshi-btc-lab:0.2.0 \
    python -c "import sys; from kalshi_btc_lab.collectors.ws_adapter import sign_ws_handshake; pem=sys.stdin.buffer.read(); sign_ws_handshake(api_key_id=sys.argv[1], private_key_pem=pem, ws_url='wss://external-api-ws.kalshi.com/trade-api/ws/v2'); print('Verified Kalshi key signature format OK')" "${api_key_id}" < "${tmp_key}"

  ${sudo_cmd} mkdir -p "${KEYS_DIR}"
  ${sudo_cmd} install -o 1000 -g 1000 -m 600 "${tmp_key}" "${KEYS_DIR}/kalshi_readonly.pem"
  ${sudo_cmd} chown 1000:1000 "${KEYS_DIR}"
  ${sudo_cmd} chmod 700 "${KEYS_DIR}"

  local env_write_cmd=(python3)
  if [ ! -w "${SECRETS_DIR}/runtime.env" ] && [ -n "${sudo_cmd}" ]; then
    env_write_cmd=(sudo python3)
  fi
  "${env_write_cmd[@]}" - "${SECRETS_DIR}/runtime.env" "${api_key_id}" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
key_id = sys.argv[2].strip()
lines = [
    ln for ln in p.read_text().splitlines()
    if not ln.startswith("KALSHI_API_KEY_ID=") and not ln.startswith("KALSHI_PRIVATE_KEY_PATH=")
]
lines.append(f"KALSHI_API_KEY_ID={key_id}")
lines.append("KALSHI_PRIVATE_KEY_PATH=/run/kalshi-keys/kalshi_readonly.pem")
p.write_text("\n".join(lines) + "\n")
PY
  chmod 600 "${SECRETS_DIR}/runtime.env" 2>/dev/null || ${sudo_cmd} chmod 600 "${SECRETS_DIR}/runtime.env"
  compose up -d --force-recreate collector
  echo "Saved key to ${KEYS_DIR}/kalshi_readonly.pem and restarted collector with WebSocket/BRTI enabled."
}

cmd="${1:-help}"
shift || true

case "${cmd}" in
  start)
    compose up -d "$@"
    ;;
  stop)
    compose down "$@"
    ;;
  restart)
    compose up -d --force-recreate "$@"
    ;;
  status)
    compose ps
    echo ""
    du -sh "${DATA_DIR}/raw" "${DATA_DIR}/state" "${DATA_DIR}/parquet" 2>/dev/null || true
    ;;
  logs)
    compose logs -f --tail=100 "$@"
    ;;
  replay)
    compose exec collector python -m kalshi_btc_lab.cli run-replay
    ;;
  set-domain)
    new_domain="${1:-}"
    if [ -z "${new_domain}" ]; then
      echo "Usage: kalshi-lab set-domain <your.domain.com>" >&2
      exit 1
    fi
    cp "${APP_DIR}/deploy/proxmox-vm/Caddyfile.example" "${CADDY_DIR}/Caddyfile"
    printf 'KALSHI_PUBLIC_DOMAIN=%s\n' "${new_domain}" > "${APP_DIR}/deploy/proxmox-vm/.env"
    chmod 600 "${APP_DIR}/deploy/proxmox-vm/.env"
    compose up -d --force-recreate caddy
    echo "Updated HTTPS domain to https://${new_domain}"
    ;;
  set-kalshi-key)
    set_kalshi_key "$@"
    ;;
  reset-password)
    curr_user="$(grep -E '^DASHBOARD_USERNAME=' "${SECRETS_DIR}/runtime.env" 2>/dev/null | head -n 1 | cut -d= -f2- || echo 'admin')"
    curr_user="${curr_user:-admin}"
    read -r -p "New dashboard username [${curr_user}]: " new_user
    new_user="${new_user:-${curr_user}}"
    read -r -s -p "New dashboard password (min 12 chars): " p1
    echo ""
    if [ "${#p1}" -lt 12 ]; then
      echo "ERROR: Password must be at least 12 characters." >&2
      exit 1
    fi
    read -r -s -p "Confirm new password: " p2
    echo ""
    if [ "${p1}" != "${p2}" ]; then
      echo "ERROR: Passwords do not match." >&2
      exit 1
    fi
    new_hash="$(printf '%s\n' "${p1}" | "${DOCKER[@]}" run --rm -i --user 1000:1000 kalshi-btc-lab:0.2.0 python -m kalshi_btc_lab.cli hash-password --stdin)"
    unset p1 p2
    case "${new_hash}" in
      scrypt:*) ;;
      *) echo "ERROR: Failed to generate scrypt hash." >&2; exit 1 ;;
    esac
    python3 - "${SECRETS_DIR}/runtime.env" "${new_user}" "${new_hash}" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
u = sys.argv[2].strip()
h = sys.argv[3]
lines = [
    ln for ln in p.read_text().splitlines()
    if not ln.startswith("DASHBOARD_USERNAME=") and not ln.startswith("DASHBOARD_PASSWORD_HASH=")
]
lines.append(f"DASHBOARD_USERNAME={u}")
lines.append(f"DASHBOARD_PASSWORD_HASH='{h}'")
p.write_text("\n".join(lines) + "\n")
PY
    chmod 600 "${SECRETS_DIR}/runtime.env"
    compose up -d --force-recreate collector
    echo "Updated dashboard login for user '${new_user}'."
    ;;
  update)
    git -c safe.directory="${APP_DIR}" -C "${APP_DIR}" pull --ff-only
    compose build
    compose up -d
    ;;
  *)
    cat <<'USAGE'
Usage: kalshi-lab <command>
  start               Start collector + Caddy HTTPS proxy in background
  stop                Stop stack cleanly (checkpoints SQLite WAL)
  restart             Recreate containers
  status              Show container status and disk growth
  logs [service]      Follow container logs (collector or caddy)
  replay              Run incremental L2 first-passage replay on collected windows
  set-domain <host>   Switch from IP-only TLS to a real domain with Let's Encrypt HTTPS
  set-kalshi-key      Install a read-only Kalshi API Key ID + PEM private key for WS/BRTI
  reset-password      Change dashboard username and/or password in runtime.env
  update              Pull latest main branch from GitHub, rebuild, and restart
USAGE
    ;;
esac
HELPER
${SUDO} chmod 755 /usr/local/bin/kalshi-lab

echo ""
echo "==> Bootstrap configuration and preflight tests complete."
START_NOW="${KALSHI_START_NOW:-}"
if [ -z "${START_NOW}" ]; then
  START_NOW="$(prompt_tty 'Start the stack now? (Pick N if rsyncing staging /data first) [Y/n]: ' 'Y')"
fi

VM_IP="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"

case "${START_NOW}" in
  [nN]|[nN][oO])
    echo ""
    echo "==> Stack not started yet so you can migrate existing data cleanly:"
    echo "    1) Copy raw/state/parquet/research into ${DATA_DIR} (with container stopped on source)"
    echo "    2) Fix data ownership:  sudo chown -R 1000:1000 ${DATA_DIR}"
    echo "    3) Start the stack:     kalshi-lab start"
    echo "    4) Watch startup logs:  kalshi-lab logs collector"
    ;;
  *)
    echo "==> Starting Kalshi Research Lab + Caddy HTTPS reverse proxy..."
    /usr/local/bin/kalshi-lab start
    echo "==> Waiting for collector healthcheck..."
    for _ in $(seq 1 20); do
      HEALTH="$(${SUDO} docker inspect -f '{{.State.Health.Status}}' kalshi-btc-lab-collector 2>/dev/null || echo 'starting')"
      if [ "${HEALTH}" = "healthy" ]; then
        break
      fi
      sleep 2
    done
    echo ""
    /usr/local/bin/kalshi-lab status
    if [ -n "${PUBLIC_DOMAIN}" ] && [ "${PUBLIC_DOMAIN}" != ":443" ]; then
      echo ""
      echo "Dashboard URL: https://${PUBLIC_DOMAIN}/"
    else
      echo ""
      echo "Dashboard URL (self-signed until you run 'kalshi-lab set-domain <your.domain.com>'): https://${VM_IP:-<VM-IP>}/"
    fi
    ;;
esac
