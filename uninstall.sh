#!/usr/bin/env bash
# Removes the Sutra AI service and program files.
# Your data (users, saved connections, audit log) in /var/lib/sutra is kept unless you pass --purge.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
systemctl disable --now sutra >/dev/null 2>&1 || true
rm -f /etc/systemd/system/sutra.service /usr/local/bin/sutra-admin
systemctl daemon-reload || true
rm -rf /opt/sutra
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf /var/lib/sutra /etc/sutra
  userdel sutra >/dev/null 2>&1 || true
  echo "Sutra AI removed, including all data."
else
  echo "Sutra AI removed. Data kept in /var/lib/sutra and settings in /etc/sutra (use --purge to delete)."
fi
