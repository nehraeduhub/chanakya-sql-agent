#!/usr/bin/env bash
# Removes the Chanakya service and program files.
# Your data (users, saved connections, audit log) in /var/lib/chanakya is kept unless you pass --purge.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "Run with sudo"; exit 1; }
systemctl disable --now chanakya >/dev/null 2>&1 || true
rm -f /etc/systemd/system/chanakya.service /usr/local/bin/chanakya-admin
systemctl daemon-reload || true
rm -rf /opt/chanakya
if [[ "${1:-}" == "--purge" ]]; then
  rm -rf /var/lib/chanakya /etc/chanakya
  userdel chanakya >/dev/null 2>&1 || true
  echo "Chanakya removed, including all data."
else
  echo "Chanakya removed. Data kept in /var/lib/chanakya and settings in /etc/chanakya (use --purge to delete)."
fi
