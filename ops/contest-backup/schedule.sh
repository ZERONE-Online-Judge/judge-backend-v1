#!/usr/bin/env bash
# Install only the managed cron entries. Require a working repository first.
set -euo pipefail
umask 077
cd "$HOME/zoj-maintenance/contest-backup"
[[ $(hostname) == zoj-app && $(id -un) == zoj && -s last-success && -s last-drill ]]
systemctl is-active --quiet cron
python3 backup.py status >/dev/null
work=$(mktemp -d)
trap 'rm -f "$work/old" "$work/new" "$work/error"; rmdir "$work"' EXIT
if ! LC_ALL=C crontab -l >"$work/old" 2>"$work/error"; then
  grep -qx "no crontab for zoj" "$work/error"
fi
if [[ -s "$work/old" ]]; then
  cp "$work/old" "cron-before-$(date -u +%Y%m%dT%H%M%SZ)"
fi
sed '/# zoj-contest-v1$/d' "$work/old" >"$work/new"
cat >>"$work/new" <<'CRON'
*/15 * * * * cd "$HOME/zoj-maintenance/contest-backup" && umask 077 && /usr/bin/python3 backup.py backup >cron-backup.log 2>&1 || /usr/bin/logger -p user.err -t zoj-contest "Backup failed or deploy busy" # zoj-contest-v1
35 18 * * * cd "$HOME/zoj-maintenance/contest-backup" && umask 077 && /usr/bin/python3 backup.py maintain >cron-check.log 2>&1 || /usr/bin/logger -p user.err -t zoj-contest "Repository maintenance failed" # zoj-contest-v1
5 19 * * 0 cd "$HOME/zoj-maintenance/contest-backup" && umask 077 && /usr/bin/python3 backup.py drill >cron-drill.log 2>&1 || /usr/bin/logger -p user.err -t zoj-contest "Restore drill failed" # zoj-contest-v1
CRON
crontab "$work/new"
crontab -l | cmp - "$work/new"
echo "Contest backup schedule verified."
