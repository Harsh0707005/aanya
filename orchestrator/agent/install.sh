#!/bin/sh
# Installs aanya's agent on a Linux or macOS machine and connects it.
#   curl -fsSL __SERVER__/device/install.sh | sh -s -- <join-code> [name]
# Run as root on a server (cloud "user data" does) and it becomes a system
# service; run as a normal user and it starts for that user only.
set -eu
SERVER="__SERVER__"
CODE="${1:-${AANYA_JOIN_CODE:-}}"
NAME="${2:-$(hostname)}"
[ -n "$CODE" ] || { echo "usage: install.sh <join-code> [name]" >&2; exit 1; }

if ! command -v python3 >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then apt-get update -y && apt-get install -y python3
  elif command -v dnf >/dev/null 2>&1; then dnf install -y python3
  elif command -v yum >/dev/null 2>&1; then yum install -y python3
  elif command -v apk >/dev/null 2>&1; then apk add --no-cache python3
  else echo "python3 is needed and could not be installed automatically" >&2; exit 1; fi
fi

if [ "$(id -u)" = "0" ]; then DIR=/opt/aanya-agent; else DIR="$HOME/.aanya-agent"; fi
mkdir -p "$DIR"
if command -v curl >/dev/null 2>&1; then curl -fsSL "$SERVER/device/agent.py" -o "$DIR/aanya_agent.py"
else python3 -c "import urllib.request,sys;open(sys.argv[2],'wb').write(urllib.request.urlopen(sys.argv[1]).read())" "$SERVER/device/agent.py" "$DIR/aanya_agent.py"; fi
python3 "$DIR/aanya_agent.py" join --server "$SERVER" --code "$CODE" --name "$NAME"

if [ "$(id -u)" = "0" ] && command -v systemctl >/dev/null 2>&1; then
  cat > /etc/systemd/system/aanya-agent.service <<UNIT
[Unit]
Description=aanya agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$(command -v python3) $DIR/aanya_agent.py run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNIT
  systemctl daemon-reload
  systemctl enable --now aanya-agent.service
else
  nohup python3 "$DIR/aanya_agent.py" run >"$DIR/agent.log" 2>&1 &
  ( crontab -l 2>/dev/null | grep -v aanya_agent.py; echo "@reboot python3 $DIR/aanya_agent.py run >$DIR/agent.log 2>&1" ) | crontab - 2>/dev/null || true
fi
echo "aanya agent installed and started as '$NAME'."
