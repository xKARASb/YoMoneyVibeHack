#!/bin/sh
# Update the stand from origin/develop and reload nginx.
# Run as egorka from anywhere. Does not overwrite secrets already in server.env.
set -eu

ROOT=/home/egorka/ranshe
ENV_FILE=/home/egorka/.config/ranshe/server.env
BRANCH=develop

if ! sudo -n true 2>/dev/null; then
    echo "sudo needs a password; stop." >&2
    exit 1
fi

cd "$ROOT"
git fetch origin "$BRANCH"
if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
    git checkout "$BRANCH"
    git merge --ff-only FETCH_HEAD
else
    git checkout -b "$BRANCH" FETCH_HEAD
fi

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

install -d -m 700 /home/egorka/.config/ranshe /home/egorka/.local/share/ranshe
if [ ! -f "$ENV_FILE" ]; then
    umask 077
    cp deploy/.env.example "$ENV_FILE"
    chmod 600 "$ENV_FILE"
fi
# Add keys that the example has and the server file does not. Keep existing values.
.venv/bin/python - "$ENV_FILE" deploy/.env.example <<'PY'
import sys
from pathlib import Path

path, example = Path(sys.argv[1]), Path(sys.argv[2])
lines = path.read_text(encoding="utf-8").splitlines()
have = set()
for line in lines:
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in line:
        continue
    have.add(line.split("=", 1)[0])
added = []
for line in example.read_text(encoding="utf-8").splitlines():
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in line:
        continue
    key = line.split("=", 1)[0]
    if key not in have:
        added.append(line)
        have.add(key)
if added:
    text = path.read_text(encoding="utf-8")
    if text and not text.endswith("\n"):
        text += "\n"
    text += "\n".join(added) + "\n"
    path.write_text(text, encoding="utf-8")
path.chmod(0o600)
PY

sudo install -m 644 deploy/nginx/ranshe-origin.conf /etc/nginx/conf.d/ranshe-origin.conf
sudo install -m 644 deploy/nginx/ranshe-http /etc/nginx/sites-available/ranshe-http
sudo install -m 644 deploy/nginx/ranshe-https /etc/nginx/sites-available/ranshe-https
sudo ln -sfn /etc/nginx/sites-available/ranshe-http /etc/nginx/sites-enabled/ranshe-http
sudo ln -sfn /etc/nginx/sites-available/ranshe-https /etc/nginx/sites-enabled/ranshe-https
sudo install -m 644 deploy/systemd/ranshe.service /etc/systemd/system/ranshe.service
sudo install -m 644 deploy/systemd/ranshe-yclients.service /etc/systemd/system/ranshe-yclients.service
sudo install -m 644 deploy/systemd/ranshe-cert-renew.service /etc/systemd/system/ranshe-cert-renew.service
sudo install -m 644 deploy/systemd/ranshe-cert-renew.timer /etc/systemd/system/ranshe-cert-renew.timer
sudo install -D -m 755 deploy/reload-nginx.sh /etc/letsencrypt/renewal-hooks/deploy/ranshe-nginx
sudo systemctl daemon-reload
sudo systemctl enable --now ranshe.service ranshe-yclients.service ranshe-cert-renew.timer
sudo systemctl restart ranshe.service ranshe-yclients.service
sudo nginx -t
sudo systemctl reload nginx

curl -fsS --retry 10 --retry-connrefused --retry-delay 1 http://127.0.0.1:8000/health >/dev/null
curl -fsS --retry 10 --retry-connrefused --retry-delay 1 http://127.0.0.1:8001/ >/dev/null
echo "local app and emulator answered"
