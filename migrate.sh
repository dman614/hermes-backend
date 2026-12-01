#!/usr/bin/env bash
# =============================================================================
# Full Circle Business Automation — server deployment & migration script
# -----------------------------------------------------------------------------
# Turn a fresh Debian 12 box into the production host: OS packages, app clone,
# PostgreSQL restore, environment, systemd, nginx (website + API), fail2ban.
# Run as root on the new server. Safe to re-run (idempotent where it matters).
#
#   sudo bash migrate.sh                              # run on the new server
#   sudo MIGRATE_FROM='postgresql://...' bash migrate.sh   # + pull the DB from Render
#   sudo DOMAIN='hermes.mycompany.ca' bash migrate.sh       # + domain proxy for API
#   sudo INSTALL_LLM=1 bash migrate.sh                     # + Qwen3-14B on the GPU
#
# What this does NOT do (see checklist at the end):
#   - point the Twilio webhook at the new box   (manual, after DNS is set)
#   - move the 14B model onto the GPU           (optional, section 8)
# =============================================================================
set -euo pipefail

# -----------------------------------------------------------------------------
# 0. Config (edit these)
# -----------------------------------------------------------------------------
APP_DIR="/opt/fullcircle"                 # app lives here
REPO_URL="https://github.com/dman614/hermes-backend.git"
APP_PORT="8000"
DB_NAME="hermes_t245"                     # same name as Render's for a clean swap
DB_USER="hermes"
DB_PASS=""                                # generated on first run, then saved
DOMAIN=""                                 # e.g. hermes.mycompany.ca  (optional)
SITE_DIR="/var/www/fullcircle"            # website files land here
ENV_FILE="${APP_DIR}/.env"
RUN_USER="hermes"

log()  { printf '\033[1;36m[fullcircle]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root: sudo bash $0"

# -----------------------------------------------------------------------------
# 1. System packages
# -----------------------------------------------------------------------------
log "Installing system packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y \
  python3 python3-venv python3-pip \
  postgresql postgresql-client \
  nginx fail2ban ufw openssh-server cockpit \
  git curl rsync htop \
  || warn "some packages failed (check apt errors above)"
systemctl enable --now cockpit.service 2>/dev/null || true

# -----------------------------------------------------------------------------
# 2. App user + code
# -----------------------------------------------------------------------------
id "$RUN_USER" &>/dev/null || useradd -m -s /bin/bash "$RUN_USER"
mkdir -p "$APP_DIR" "$SITE_DIR"
if [ ! -d "${APP_DIR}/hermes-backend/.git" ]; then
  log "Cloning application code..."
  git clone "$REPO_URL" "${APP_DIR}/hermes-backend"
else
  log "Code already present — pulling latest..."
  git -C "${APP_DIR}/hermes-backend" pull --ff-only || warn "pull failed (uncommitted changes?)"
fi
chown -R "$RUN_USER":"$RUN_USER" "$APP_DIR" "$SITE_DIR"

# -----------------------------------------------------------------------------
# 3. Python venv + deps
# -----------------------------------------------------------------------------
cd "${APP_DIR}/hermes-backend"
if [ ! -d ".venv" ]; then
  log "Creating Python venv + installing requirements..."
  python3 -m venv .venv
  ./.venv/bin/pip install --upgrade pip -q
  ./.venv/bin/pip install -r requirements.txt -q
else
  log "venv exists — syncing requirements..."
  ./.venv/bin/pip install -r requirements.txt -q
fi

# -----------------------------------------------------------------------------
# 4. Secrets / environment  (one-time interactive, or from fullcircle.env)
# -----------------------------------------------------------------------------
if [ ! -f "$ENV_FILE" ]; then
  log "First run — setting up secrets. Paste values when prompted."
  mkdir -p "$(dirname "$ENV_FILE")"
  read -rsp "Anthropic API key: " ANTHROPIC; echo
  read -rsp "OpenAI API key (blank to skip): " OPENAI; echo
  read -rsp "ElevenLabs API key: " ELEVEN_API; echo
  read -r   "ElevenLabs agent id: " ELEVEN_AGENT
  read -r   "Twilio Account SID: " TW_SID
  read -rsp "Twilio Auth Token: " TW_TOKEN; echo
  read -r   "Twilio from number (+1778...): " TW_FROM
  read -r   "Owner phone (lead alerts): " OWNER_PHONE
  read -r   "Business name (default: Comox Valley Home Services): " BIZ_NAME
  BIZ_NAME="${BIZ_NAME:-Comox Valley Home Services}"
  DB_PASS="$(openssl rand -hex 16)"
  DASH_PASS="$(openssl rand -hex 8)"

  cat > "$ENV_FILE" <<EOF
# Full Circle server environment — generated $(date -Is)
DATABASE_URL=postgresql://${DB_USER}:${DB_PASS}@localhost:5432/${DB_NAME}
ANTHROPIC_API_KEY=${ANTHROPIC}
OPENAI_API_KEY=${OPENAI}
ELEVENLABS_API_KEY=${ELEVEN_API}
ELEVENLABS_AGENT_ID=${ELEVEN_AGENT}
TWILIO_ACCOUNT_SID=${TW_SID}
TWILIO_AUTH_TOKEN=${TW_TOKEN}
TWILIO_FROM=${TW_FROM}
OWNER_PHONE=${OWNER_PHONE}
DASHBOARD_PASSWORD=${DASH_PASS}
BUSINESS_NAME=${BIZ_NAME}
BUSINESS_PHONE=${TW_FROM}
BUSINESS_REGION=Comox Valley, BC
BASE_URL=http://localhost:${APP_PORT}
EOF
  chmod 600 "$ENV_FILE"
  chown "$RUN_USER":"$RUN_USER" "$ENV_FILE"
  log "Secrets written to $ENV_FILE (owner dashboard password: ${DASH_PASS} — save it!)"
else
  log "Using existing $ENV_FILE — updating BASE_URL only."
  sed -i "s|^BASE_URL=.*|BASE_URL=http://localhost:${APP_PORT}|" "$ENV_FILE"
fi

# -----------------------------------------------------------------------------
# 5. PostgreSQL — create user/db, then restore a dump if provided
# -----------------------------------------------------------------------------
log "Configuring local PostgreSQL..."
sudo -u postgres psql -v ON_ERROR_STOP=1 <<SQL 2>/dev/null || true
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='${DB_USER}') THEN
    CREATE ROLE ${DB_USER} LOGIN PASSWORD '${DB_PASS}';
  END IF;
END \$\$;
SQL
sudo -u postgres psql -tc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1 \
  || sudo -u postgres createdb -O "$DB_USER" "$DB_NAME"

DUMP="${1:-}"
if [ -n "${MIGRATE_FROM:-}" ]; then
  # e.g. MIGRATE_FROM='postgresql://hermes:PW@dpg-xxx.oregon-postgres.render.com:5432/hermes_t245'
  log "Pulling database dump from Render (this can take a minute)..."
  pg_dump "$MIGRATE_FROM" --clean --if-exists > "${APP_DIR}/dump.sql" \
    || die "pg_dump failed — check MIGRATE_FROM URL"
  log "Restoring into local PostgreSQL..."
  PGPASSWORD="$DB_PASS" psql -h localhost -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=0 < "${APP_DIR}/dump.sql" \
    || warn "restore had errors (often just 'role exists' noise — check tables below)"
  rm -f "${APP_DIR}/dump.sql"
  log "Tables in restored DB:"
  PGPASSWORD="$DB_PASS" psql -h localhost -U "$DB_USER" -d "$DB_NAME" -c '\dt'
else
  log "No MIGRATE_FROM set — schema will be created by the app on first boot."
fi

# -----------------------------------------------------------------------------
# 6. systemd service for the API
# -----------------------------------------------------------------------------
log "Installing systemd service..."
cat > /etc/systemd/system/fullcircle.service <<EOF
[Unit]
Description=Full Circle Business Automation API
After=network.target postgresql.service
Wants=postgresql.service

[Service]
Type=simple
User=${RUN_USER}
WorkingDirectory=${APP_DIR}/hermes-backend
EnvironmentFile=${ENV_FILE}
ExecStart=${APP_DIR}/hermes-backend/.venv/bin/uvicorn main:app --host 0.0.0.0 --port ${APP_PORT}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable --now fullcircle.service
sleep 3
curl -sf "http://localhost:${APP_PORT}/health" >/dev/null \
  && log "API is UP: http://localhost:${APP_PORT}/health" \
  || warn "API not answering yet — check: journalctl -u fullcircle -n 50"

# -----------------------------------------------------------------------------
# 7. nginx — website + (optional) domain for the API
# -----------------------------------------------------------------------------
log "Setting up nginx web server..."
# website: plain HTML site (copy from a USB stick or this machine)
if [ -d "$SITE_DIR" ] && [ -n "$(ls -A "$SITE_DIR" 2>/dev/null)" ]; then
  cat > /etc/nginx/sites-available/fullcircle-site <<'SITE'
server {
    listen 80;
    server_name _;
    root /var/www/fullcircle;
    index index.html;
    location / { try_files $uri $uri/ =404; }
}
SITE
  ln -sf /etc/nginx/sites-available/fullcircle-site /etc/nginx/sites-enabled/
fi

if [ -n "$DOMAIN" ]; then
  cat > /etc/nginx/sites-available/fullcircle-api <<API
server {
    listen 80;
    server_name ${DOMAIN};
    location / {
        proxy_pass http://127.0.0.1:${APP_PORT};
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
    }
    client_max_body_size 20m;
}
API
  ln -sf /etc/nginx/sites-available/fullcircle-api /etc/nginx/sites-enabled/
  log "Domain proxy configured for ${DOMAIN} (set DNS A record → this server's IP)."
  warn "HTTPS not enabled yet — run certbot when the domain resolves."
fi
nginx -t && systemctl enable --now nginx && systemctl reload nginx

# -----------------------------------------------------------------------------
# 8. (Optional) local inference: Qwen3-14B on the GPU
# -----------------------------------------------------------------------------
if [ "${INSTALL_LLM:-0}" = "1" ]; then
  log "Installing Ollama + Qwen3-14B (downloads ~9GB)..."
  curl -fsSL https://ollama.com/install.sh | sh
  ollama pull qwen3:14b || warn "ollama pull failed — check GPU/driver"
  systemctl enable --now ollama || true
fi

# -----------------------------------------------------------------------------
# 9. Security baseline
# -----------------------------------------------------------------------------
log "Hardening: firewall + fail2ban..."
ufw allow 22/tcp
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 9090/tcp 2>/dev/null || true          # cockpit
ufw --force enable
systemctl enable --now fail2ban

# -----------------------------------------------------------------------------
# 10. Done — checklist
# -----------------------------------------------------------------------------
cat <<EOF

──────────────────────────────────────────────────────────────
 ✅  Full Circle server deployed.

 After running this script, FINISH THE SWITCH-OVER by hand:
   1. DNS:   point your domain (or a subdomain) → this server's IP
   2. HTTPS: run  certbot --nginx  once DNS resolves (free certs)
   3. Twilio: in the console, change the Voice webhook URL of your
      number from  https://hermes-backend-8j16.onrender.com/webhook/call
      →  https://<your-domain>/webhook/call
      (that redirect is the literal "phone line moves onto this box")
   4. ElevenLabs / Anthropic keys are in ${ENV_FILE} — keep it safe
   5. Dashboard password:  $DASH_PASS   (shown on first run only)
   6. Techs:  set their PINs —  curl 'http://localhost:8000/api/technicians/1/pin?pin=1234'
   7. Backups: nightly pg_dump to an HDD — cron entry below:

      # crontab -e
      15 2 * * * sudo -u ${RUN_USER} pg_dump "${DB_NAME}" > /srv/backups/db-\$(date +%F).sql 2>/dev/null

 Check the app:   journalctl -u fullcircle -f
 Health check:    curl http://localhost:${APP_PORT}/health
──────────────────────────────────────────────────────────────
EOF
