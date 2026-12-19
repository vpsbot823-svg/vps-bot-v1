#!/bin/bash
# Installs and starts the node agent on any Linux VPS (run as root).
# Usage:
#   BOT_URL=wss://YOUR-BOT.up.railway.app/ws NODE_KEY=L1 NODE_TOKEN=your-secret bash install.sh
set -e
: "${BOT_URL:?Set BOT_URL, e.g. wss://your-bot.up.railway.app/ws}"
: "${NODE_KEY:?Set NODE_KEY, e.g. L1}"
: "${NODE_TOKEN:?Set NODE_TOKEN}"

DIR="$(cd "$(dirname "$0")" && pwd)"

if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq || true
  apt-get install -y -qq python3 python3-venv python3-pip curl tar xz-utils ca-certificates procps proot || true
fi

python3 -m venv "$DIR/venv"
"$DIR/venv/bin/pip" install -q -r "$DIR/requirements.txt"

cat > "$DIR/.env" <<EOF
BOT_URL=$BOT_URL
NODE_KEY=$NODE_KEY
NODE_TOKEN=$NODE_TOKEN
EOF
chmod 600 "$DIR/.env"

if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  cat > /etc/systemd/system/vps-agent.service <<EOF
[Unit]
Description=VPS bot node agent
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$DIR/.env
ExecStart=$DIR/venv/bin/python -u $DIR/agent.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now vps-agent
  echo "Installed as a systemd service. Logs: journalctl -u vps-agent -f"
else
  set -a; . "$DIR/.env"; set +a
  nohup "$DIR/venv/bin/python" -u "$DIR/agent.py" > "$DIR/agent.log" 2>&1 &
  echo "Started in the background. Logs: tail -f $DIR/agent.log"
fi
