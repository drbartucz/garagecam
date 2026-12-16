#!/usr/bin/env bash
# One-time setup on Raspberry Pi OS (Bookworm or Trixie, 64-bit). Run from the repo:
#   bash scripts/install.sh
set -euo pipefail
cd "$(dirname "$0")/.."
REPO="$(pwd)"
RUN_AS="${SUDO_USER:-$USER}"

echo "== System packages"
sudo apt-get update
sudo apt-get install -y python3-venv python3-picamera2 python3-av python3-numpy python3-pil \
  python3-gpiozero python3-lgpio i2c-tools ffmpeg fonts-dejavu-core git

echo "== Enable I2C, set time zone, add $RUN_AS to hardware groups"
sudo raspi-config nonint do_i2c 0
sudo timedatectl set-timezone America/Chicago
sudo usermod -aG video,gpio,i2c "$RUN_AS"

echo "== Python packages"
python3 -m venv --system-site-packages .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e . --no-deps

if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
  sed -i "s|^MEDIA_SIGNING_SECRET=.*|MEDIA_SIGNING_SECRET=$SECRET|" .env
  echo "Created .env with a random MEDIA_SIGNING_SECRET. Fill in the Twilio settings next."
fi

echo "== systemd service"
sed "s|__REPO__|$REPO|g; s|__USER__|$RUN_AS|g" deploy/garagecam.service \
  | sudo tee /etc/systemd/system/garagecam.service > /dev/null
sed "s|__REPO__|$REPO|g" deploy/garagecam-netwatch.service \
  | sudo tee /etc/systemd/system/garagecam-netwatch.service > /dev/null
for unit in garagecam-deploy.service garagecam-deploy.timer; do
  sed "s|__REPO__|$REPO|g" "deploy/$unit" | sudo tee "/etc/systemd/system/$unit" > /dev/null
done
sudo systemctl daemon-reload
sudo systemctl enable garagecam
# The network watchdog only acts when the wired link fails, so it's safe to start now.
sudo systemctl enable garagecam-netwatch
sudo systemctl restart garagecam-netwatch
# Auto-deploy: checks GitHub once a minute and updates + restarts on a new commit.
# Turn off with: sudo systemctl disable --now garagecam-deploy.timer
sudo systemctl enable --now garagecam-deploy.timer

cat <<MSG

Done. Next:
  1. vi .env                                    (Twilio, phone numbers, sensor type)
  2. .venv/bin/python -m garagecam --check-config
  3. .venv/bin/python -m garagecam --test-text
  4. sudo systemctl start garagecam && journalctl -u garagecam -f
Log out and back in (or reboot) first so the new group membership applies.
MSG
