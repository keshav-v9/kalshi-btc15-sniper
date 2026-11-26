#!/usr/bin/env bash
# One-time setup for an Ubuntu 24.04 VM (US-East). Run as root:
#   sudo bash deploy/setup_vm.sh https://github.com/<you>/kalshi-btc15-sniper.git
# Then, by hand: copy the Kalshi private key to /home/sniper/keys/ (chmod 600) and
# create /home/sniper/app/.env from .env.example (chmod 600).
set -euo pipefail
REPO="${1:?usage: setup_vm.sh <git-repo-url>}"

apt-get update
apt-get install -y chrony git curl ca-certificates
systemctl enable --now chrony

id sniper >/dev/null 2>&1 || useradd --create-home --shell /bin/bash sniper
install -d -m 700 -o sniper -g sniper /home/sniper/keys
sudo -u sniper bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
if [ ! -d /home/sniper/app ]; then
  sudo -u sniper git clone "$REPO" /home/sniper/app
fi
cd /home/sniper/app
sudo -u sniper /home/sniper/.local/bin/uv sync --frozen || sudo -u sniper /home/sniper/.local/bin/uv sync
install -d -m 750 -o sniper -g sniper /home/sniper/app/data

cp deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now recorder-kalshi.service
for v in coinbase kraken bitstamp gemini bullish cryptocom; do
  systemctl enable --now "recorder-spot@${v}.service"
done
systemctl enable --now nightly.timer
# The bot is enabled by hand once Gates 1-3 pass:  systemctl enable --now bot.service

# log chrony offset every minute (latency studies need it)
cat >/etc/cron.d/chrony-log <<'CRON'
* * * * * root chronyc tracking | awk '/System time/ {print strftime("%FT%TZ",systime(),1), $4, $5}' >> /var/log/chrony-offset.log
CRON
echo "done. Check: systemctl status 'recorder-*'"
