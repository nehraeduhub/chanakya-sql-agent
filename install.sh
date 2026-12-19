#!/usr/bin/env bash
# Chanakya SQL Agent - one-command installer for Ubuntu (22.04 / 24.04 / later).
#
#   git clone https://github.com/<you>/chanakya-sql-agent.git && cd chanakya-sql-agent && sudo ./install.sh
#
# Run it again at any time to upgrade: your settings, users and saved passwords are kept.
# Unattended install:  sudo CHANAKYA_ADMIN_USER=admin CHANAKYA_PORT=8085 ./install.sh -y
#   (you are asked for the admin password unless CHANAKYA_ADMIN_PASSWORD is set or an admin exists)
set -euo pipefail

APP_DIR=/opt/chanakya
DATA_DIR=/var/lib/chanakya
CONF_DIR=/etc/chanakya
SERVICE=chanakya
SVC_USER=chanakya
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

YES=0
[[ "${1:-}" == "-y" || "${1:-}" == "--yes" ]] && YES=1

say()  { printf '\033[1;33m✻\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m✓\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }
ask()  { # ask "question" default -> echoes answer
  local q="$1" def="$2" a
  if [[ $YES -eq 1 ]]; then echo "$def"; return; fi
  read -r -p "$q [$def]: " a </dev/tty || true
  echo "${a:-$def}"
}

[[ $EUID -eq 0 ]] || die "Run with sudo:  sudo ./install.sh"
[[ -f "$SRC_DIR/pyproject.toml" && -d "$SRC_DIR/chanakya" ]] || die "Run this from the chanakya-sql-agent folder."
command -v apt-get >/dev/null || die "This installer is for Ubuntu/Debian (apt). See README for other systems."

UPGRADE=0
[[ -f "$CONF_DIR/chanakya.env" ]] && UPGRADE=1
CLI_ALLOW_NETS="${CHANAKYA_ALLOW_NETWORKS-__unset__}"   # a value given on the command line wins on upgrade

# ---------------------------------------------------------------- settings
if [[ $UPGRADE -eq 1 ]]; then
  say "Existing install found. Upgrading and keeping your data and settings."
  # shellcheck disable=SC1091
  source "$CONF_DIR/chanakya.env"
  PORT="${CHANAKYA_PORT:-8085}"; BIND="${CHANAKYA_BIND:-0.0.0.0}"; HTTPS="${CHANAKYA_HTTPS:-1}"
  ALLOW_NETS="${CHANAKYA_ALLOW_NETWORKS:-}"
  [[ "$CLI_ALLOW_NETS" == "__unset__" ]] || ALLOW_NETS="$CLI_ALLOW_NETS"
else
  say "Installing Chanakya SQL Agent"
  PORT="${CHANAKYA_PORT:-$(ask "Port for the web portal" 8085)}"
  if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then die "Port must be a number from 1 to 65535."; fi
  BIND_ANS="${CHANAKYA_BIND:-$(ask "Open the portal to other computers on your network? (y = 0.0.0.0, n = this server only)" y)}"
  case "$BIND_ANS" in y|Y|yes|0.0.0.0) BIND=0.0.0.0 ;; n|N|no|127.0.0.1) BIND=127.0.0.1 ;; *) BIND="$BIND_ANS" ;; esac
  HTTPS_ANS="${CHANAKYA_HTTPS_ANSWER:-$(ask "Use HTTPS with a self-signed certificate? (recommended, passwords are typed in the portal)" y)}"
  case "$HTTPS_ANS" in y|Y|yes|1) HTTPS=1 ;; *) HTTPS=0 ;; esac
  ALLOW_NETS="${CHANAKYA_ALLOW_NETWORKS:-}"
fi
# Only digits, dots, colons, slashes, commas and spaces are accepted in the network list.
[[ "$ALLOW_NETS" =~ ^[0-9a-fA-F.:/,\ ]*$ ]] || die "CHANAKYA_ALLOW_NETWORKS may contain only addresses like 100.64.0.0/10"

# ---------------------------------------------------------------- packages
export DEBIAN_FRONTEND=noninteractive
if python3 -c 'import ensurepip, venv' 2>/dev/null && command -v openssl >/dev/null && command -v curl >/dev/null; then
  ok "System packages already present"
else
  say "Installing system packages (python3-venv, openssl, curl)"
  apt-get update -qq
  apt-get install -y -qq python3 python3-venv python3-pip openssl curl ca-certificates >/dev/null
fi
PYV=$(python3 -c 'import sys; print("%d%02d" % sys.version_info[:2])')
(( PYV >= 310 )) || die "Python 3.10 or newer is needed (found $(python3 --version))."
ok "System packages ready"

# ---------------------------------------------------------------- user and folders
if ! id "$SVC_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$SVC_USER"
fi
install -d -m 755 "$APP_DIR"
install -d -m 700 -o "$SVC_USER" -g "$SVC_USER" "$DATA_DIR"
install -d -m 750 -o root -g "$SVC_USER" "$CONF_DIR"

# ---------------------------------------------------------------- code + python env
say "Copying the app to $APP_DIR and installing Python packages (takes a minute)"
rm -rf "$APP_DIR/src.new"
mkdir -p "$APP_DIR/src.new"
tar -C "$SRC_DIR" --exclude=.git --exclude=data --exclude=wheels --exclude='*.pyc' --exclude=__pycache__ -cf - . | tar -C "$APP_DIR/src.new" -xf -
rm -rf "$APP_DIR/src"
mv "$APP_DIR/src.new" "$APP_DIR/src"
[[ -d "$APP_DIR/venv" ]] || python3 -m venv "$APP_DIR/venv"
if [[ -n "${CHANAKYA_OFFLINE_WHEELS:-}" ]]; then
  [[ -d "$CHANAKYA_OFFLINE_WHEELS" ]] || die "Wheel folder not found: $CHANAKYA_OFFLINE_WHEELS"
  PIP_OFFLINE=(--no-index --find-links "$CHANAKYA_OFFLINE_WHEELS")
else
  PIP_OFFLINE=()
fi
"$APP_DIR/venv/bin/pip" install -q "${PIP_OFFLINE[@]}" --upgrade pip setuptools wheel
"$APP_DIR/venv/bin/pip" install -q "${PIP_OFFLINE[@]}" "$APP_DIR/src[all]"
ok "Python packages installed"

# ---------------------------------------------------------------- TLS certificate
if [[ "$HTTPS" == "1" && ! -f "$CONF_DIR/tls/cert.pem" ]]; then
  say "Creating a self-signed HTTPS certificate"
  install -d -m 750 -o root -g "$SVC_USER" "$CONF_DIR/tls"
  HOST=$(hostname -f 2>/dev/null || hostname)
  SAN="DNS:$HOST,DNS:localhost,IP:127.0.0.1"
  for ip in $(hostname -I 2>/dev/null); do [[ "$ip" == *:* ]] || SAN="$SAN,IP:$ip"; done
  openssl req -x509 -newkey rsa:3072 -sha256 -days 825 -nodes -subj "/CN=$HOST/O=Chanakya SQL Agent" \
    -addext "subjectAltName=$SAN" -keyout "$CONF_DIR/tls/key.pem" -out "$CONF_DIR/tls/cert.pem" 2>/dev/null
  chown root:"$SVC_USER" "$CONF_DIR/tls/key.pem" "$CONF_DIR/tls/cert.pem"
  chmod 640 "$CONF_DIR/tls/key.pem" "$CONF_DIR/tls/cert.pem"
  ok "Certificate created (browsers will warn once because it is self-signed)"
fi

# ---------------------------------------------------------------- config + service
cat > "$CONF_DIR/chanakya.env" <<EOF
# Chanakya SQL Agent service settings. Run 'sudo ./install.sh' again after editing.
CHANAKYA_DATA_DIR=$DATA_DIR
CHANAKYA_PORT=$PORT
CHANAKYA_BIND=$BIND
CHANAKYA_HTTPS=$HTTPS
# Extra internal networks besides 10/8, 172.16/12, 192.168/16 (comma separated), e.g. 100.64.0.0/10
CHANAKYA_ALLOW_NETWORKS=$ALLOW_NETS
EOF
chown root:"$SVC_USER" "$CONF_DIR/chanakya.env"
chmod 640 "$CONF_DIR/chanakya.env"

TLS_ARGS=""
[[ "$HTTPS" == "1" ]] && TLS_ARGS="--certfile $CONF_DIR/tls/cert.pem --keyfile $CONF_DIR/tls/key.pem"

cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Chanakya SQL Agent (offline chat-to-SQL portal)
After=network-online.target
Wants=network-online.target

[Service]
User=$SVC_USER
Group=$SVC_USER
EnvironmentFile=$CONF_DIR/chanakya.env
WorkingDirectory=$DATA_DIR
ExecStart=$APP_DIR/venv/bin/gunicorn --workers 1 --worker-class gthread --threads 16 --timeout 120 \\
  --bind $BIND:$PORT $TLS_ARGS --access-logfile - chanakya.wsgi:app
Restart=on-failure
RestartSec=3
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$DATA_DIR
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictSUIDSGID=true
# Stay in-house: the kernel drops every connection outside this server and your private network.
IPAddressDeny=any
IPAddressAllow=localhost link-local 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 fc00::/7 ${ALLOW_NETS//,/ }
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=

[Install]
WantedBy=multi-user.target
EOF

cat > /usr/local/bin/chanakya-admin <<EOF
#!/usr/bin/env bash
# Runs the Chanakya admin tool as the service user, on the live data folder.
exec sudo -u $SVC_USER env CHANAKYA_DATA_DIR=$DATA_DIR $APP_DIR/venv/bin/chanakya-admin "\$@"
EOF
chmod 755 /usr/local/bin/chanakya-admin

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null 2>&1
systemctl restart "$SERVICE"

# ---------------------------------------------------------------- admin account
NUSERS=$(sudo -u "$SVC_USER" env CHANAKYA_DATA_DIR="$DATA_DIR" "$APP_DIR/venv/bin/python" -c \
  'import os; from chanakya.store import Store; print(Store(os.environ["CHANAKYA_DATA_DIR"]).user_count())')
if [[ "$NUSERS" == "0" ]]; then
  ADMIN="${CHANAKYA_ADMIN_USER:-$(ask "Admin username for the portal" admin)}"
  if [[ -n "${CHANAKYA_ADMIN_PASSWORD:-}" ]]; then
    printf '%s\n' "$CHANAKYA_ADMIN_PASSWORD" | /usr/local/bin/chanakya-admin create-user "$ADMIN" --role admin --password-stdin
  else
    say "Choose a password for $ADMIN (at least 8 characters)"
    until /usr/local/bin/chanakya-admin create-user "$ADMIN" --role admin </dev/tty; do
      say "Let's try that again."
    done
  fi
fi

# ---------------------------------------------------------------- check
SCHEME=http; [[ "$HTTPS" == "1" ]] && SCHEME=https
for _ in $(seq 1 30); do
  if curl -fsk "$SCHEME://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
  sleep 1
done
if curl -fsk "$SCHEME://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
  ok "Chanakya is running"
else
  die "The service did not start. See:  sudo journalctl -u $SERVICE -n 50"
fi

echo
if curl -fs --max-time 3 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  ok "Ollama found on this server. Models: $(curl -fs http://127.0.0.1:11434/api/tags | python3 -c 'import sys,json; print(", ".join(m["name"] for m in json.load(sys.stdin).get("models",[])) or "none pulled yet")')"
  echo "   In the portal, add a model with URL http://127.0.0.1:11434"
fi
if command -v ufw >/dev/null && grep -q "Status: active" <<<"$(ufw status 2>/dev/null)" && [[ "$BIND" != "127.0.0.1" ]]; then
  echo "   Your firewall (ufw) is on. To let other computers reach the portal:  sudo ufw allow $PORT/tcp"
fi
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
ok "Open the portal:  $SCHEME://${IP:-127.0.0.1}:$PORT"
echo "   In-house only: the service can reach only this server and private networks (10.x, 172.16-31.x, 192.168.x)."
echo "   If your model or database uses another internal range, add it:  sudo CHANAKYA_ALLOW_NETWORKS=a.b.c.d/16 ./install.sh"
echo "   Sign in, then add your model (Models) and your database (Databases)."
echo "   Admin tool:      sudo chanakya-admin --help"
echo "   Logs:            sudo journalctl -u $SERVICE -f"
echo "   Upgrade later:   git pull && sudo ./install.sh"
