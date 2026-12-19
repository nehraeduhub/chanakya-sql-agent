#!/usr/bin/env bash
# Guided repair session with Claude Code, for a Chanakya admin on the server.
#
#   cd ~/chanakya-sql-agent && git pull && ./repair-with-claude.sh
#
# 1. turns repair mode on (chat paused for users), 2. writes a REDACTED health report,
# 3. opens Claude Code in this folder with the project rules (CLAUDE.md),
# 4. offers to install the fix and turns repair mode off again.
# Run it as your own admin user, not as root. Claude Code needs internet while it runs.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
[[ $EUID -ne 0 ]] || { echo "Run as your own user (not with sudo). The script asks for sudo where needed."; exit 1; }
command -v chanakya-admin >/dev/null || { echo "Chanakya is not installed on this server (run sudo ./install.sh first)."; exit 1; }
if ! command -v claude >/dev/null; then
  echo "Claude Code is not installed for your user. Install it (needs Node.js 18+ and internet):"
  echo "    npm install -g @anthropic-ai/claude-code"
  echo "Then run this script again and sign in when Claude Code asks."
  exit 1
fi

REPORT=.chanakya-report.md
finish() {
  echo
  read -r -p "Install the changes now with 'sudo ./install.sh'? [y/N] " a </dev/tty || a=n
  if [[ "$a" =~ ^[yY] ]]; then sudo ./install.sh; fi
  sudo chanakya-admin repair-mode off
  rm -f "$REPORT"
  echo "Repair session closed. Remember to close this server's internet access again."
}

sudo chanakya-admin repair-mode on
echo "Writing the redacted health report ($REPORT)..."
# shellcheck disable=SC2024  # the report is written as you, on purpose
sudo chanakya-admin doctor > "$REPORT"
echo "Recent service log (last 80 lines, addresses removed):" >> "$REPORT"
sudo journalctl -u chanakya -n 80 --no-pager 2>/dev/null \
  | sed -E 's/[0-9]{1,3}(\.[0-9]{1,3}){3}/<ip>/g; s#https?://[^ ]+#<url>#g' >> "$REPORT" || true
trap finish EXIT

read -r -p "Describe the problem in one line (Enter to let Claude look at the report): " problem </dev/tty || problem=""
claude "Read CLAUDE.md first and follow its rules. Then read $REPORT, the redacted health report of the installed Chanakya service. Problem reported by the admin: ${problem:-see the report}. Find the cause in this repository, explain it, and fix it here. Run the tests before you finish. Do not read /var/lib/chanakya or any employee data."
