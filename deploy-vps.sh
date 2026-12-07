#!/usr/bin/env bash
# Install this file as /usr/local/sbin/defense-booking-deploy (root:root, 0755).
# The SSH account is restricted to this forced command; --root is allowed only
# through the matching, argument-exact sudoers rule documented in the workflow.
set -Eeuo pipefail
umask 077

readonly DEPLOY_COMMAND=/usr/local/sbin/defense-booking-deploy
readonly APP_DIR=/opt/defense-booking
readonly DATA_DIR=/var/lib/defense-booking
readonly BACKUP_DIR=/var/backups/defense-booking/releases
readonly SERVICE=defense-booking

fail() {
  printf 'defense-booking deploy: %s\n' "$*" >&2
  exit 1
}

if [[ "${1:-}" != --root ]]; then
  [[ $# -eq 0 ]] || fail 'unexpected gateway arguments'
  [[ "$(id -u)" -ne 0 ]] || fail 'gateway must be invoked as the restricted SSH user'
  original_command="${SSH_ORIGINAL_COMMAND:-}"
  [[ "$original_command" =~ ^deploy\ ([0-9a-f]{40})$ ]] || fail 'expected: deploy <40-character commit SHA>'
  release_sha="${BASH_REMATCH[1]}"
  [[ -n "${SSH_TTY:-}" ]] && fail 'interactive sessions are not supported'
  command -v sudo >/dev/null || fail 'sudo is required'
  { printf '%s\n' "$release_sha"; cat; } | sudo -n "$DEPLOY_COMMAND" --root
  exit $?
fi

[[ $# -eq 1 && "$(id -u)" -eq 0 ]] || fail '--root is reserved for root via the restricted sudo rule'
IFS= read -r release_sha || fail 'missing release SHA'
[[ "$release_sha" =~ ^[0-9a-f]{40}$ ]] || fail 'invalid release SHA'

[[ -d "$APP_DIR" && ! -L "$APP_DIR" ]] || fail "expected existing application directory: $APP_DIR"
[[ -d "$DATA_DIR" && ! -L "$DATA_DIR" ]] || fail "expected existing data directory: $DATA_DIR"
[[ -s "$DATA_DIR/booking.sqlite3" && ! -L "$DATA_DIR/booking.sqlite3" ]] || fail 'existing non-empty SQLite database is required'
[[ -f /etc/systemd/system/defense-booking.service || -f /lib/systemd/system/defense-booking.service ]] || fail 'defense-booking systemd unit is not installed'
command -v python3 >/dev/null || fail 'python3 is required'
exec 9>/run/lock/defense-booking-release.lock
flock -n 9 || fail 'another release is running' 

work_dir="$(mktemp -d /var/tmp/defense-booking-release.XXXXXXXX)"
archive="$work_dir/release.tar.gz"
stage="$(dirname "$APP_DIR")/.defense-booking.stage.$release_sha.$$.${RANDOM}"
previous="$(dirname "$APP_DIR")/.defense-booking.previous.$release_sha.$$.${RANDOM}"
failed="$(dirname "$APP_DIR")/.defense-booking.failed.$release_sha.$$.${RANDOM}"
swapped=0
finished=0

cleanup() {
  status=$?
  trap - EXIT INT TERM HUP
  if ((swapped)) && ((!finished)); then
    printf 'defense-booking deploy: deployment failed; restoring previous code\n' >&2
    if { [[ ! -d "$APP_DIR" ]] || mv "$APP_DIR" "$failed"; } &&
       mv "$previous" "$APP_DIR" &&
       systemctl restart "$SERVICE" &&
       health_check; then
      rm -rf -- "$failed"
    else
      status=1
      printf 'defense-booking deploy: rollback needs attention; inspect %s and %s\n' "$previous" "$failed" >&2
    fi
  fi
  [[ -d "$stage" ]] && rm -rf -- "$stage"
  [[ -d "$work_dir" ]] && rm -rf -- "$work_dir"
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

health_check() {
  local attempt response error
  for attempt in {1..20}; do
    if systemctl is-active --quiet "$SERVICE"; then
      if response=$(curl -fsS --max-time 2 http://127.0.0.1:8097/api/health 2>&1); then
        if python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("ok") is not True)' <<< "$response" 2>/dev/null; then
          return 0
        fi
        error='unexpected response from /api/health'
      else
        error="$response"
      fi
    else
      error='systemd service is not active'
    fi
    sleep 2
  done
  printf 'Health check failed: %s\n' "$error" >&2
  journalctl -u "$SERVICE" -n 15 --no-pager >&2 || true
  return 1
}

# Keep the upload in a private root-owned directory. Only a fixed SHA is accepted
# from the forced command; the archive itself is never read from a user path.
cat > "$archive"
[[ -s "$archive" ]] || fail 'empty release archive'
archive_size="$(stat -c '%s' "$archive")"
((archive_size <= 52428800)) || fail 'release archive exceeds 50 MiB'

python3 - "$archive" "$stage" <<'PY'
import pathlib
import sys
import tarfile

archive = pathlib.Path(sys.argv[1])
destination = pathlib.Path(sys.argv[2])
destination.mkdir(mode=0o700)
seen = set()
total_size = 0
with tarfile.open(archive, "r:gz") as tar:
    members = tar.getmembers()
    if not members or len(members) > 2000:
        raise SystemExit("invalid archive entry count")
    for member in members:
        name = member.name
        while name.startswith("./"):
            name = name[2:]
        path = pathlib.PurePosixPath(name)
        if name in ("", "."):
            continue
        if path.is_absolute() or any(part in ("", ".", "..") for part in path.parts):
            raise SystemExit(f"unsafe archive path: {member.name!r}")
        if name in seen:
            raise SystemExit(f"duplicate archive path: {name!r}")
        seen.add(name)
        if not (member.isfile() or member.isdir()):
            raise SystemExit(f"unsupported archive entry type: {name!r}")
        total_size += member.size
        if total_size > 104857600:
            raise SystemExit("expanded release exceeds 100 MiB")
    for member in members:
        if member.name in ("", ".", "./"):
            continue
        target = destination / member.name
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as source, target.open("xb") as output:
                import shutil
                shutil.copyfileobj(source, output)

# Do not honor archive ownership or permissive mode bits. The service only needs
# read access to code; directories must be traversable by its service account.
for path in sorted(destination.rglob("*"), key=lambda p: len(p.parts), reverse=True):
    if path.is_dir():
        path.chmod(0o755)
    else:
        path.chmod(0o644)
destination.chmod(0o755)
if not (destination / "app.py").is_file() or not (destination / "tests" / "test_app.py").is_file():
    raise SystemExit("archive is missing app.py or tests/test_app.py")
PY

runuser -u defense-booking -- env PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s "$stage/tests" -v

# Online SQLite backup includes committed WAL contents and is retained separately
# from the daily rotation so a release cannot immediately prune its safety copy.
install -d -o root -g root -m 0700 "$BACKUP_DIR"
backup_file="$BACKUP_DIR/release-${release_sha}-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
python3 - "$DATA_DIR/booking.sqlite3" "$backup_file" <<'PY'
import os
import sqlite3
import sys

source_path, backup_path = sys.argv[1:]
source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True, timeout=30)
target = sqlite3.connect(backup_path, timeout=30)
try:
    source.backup(target)
    result = target.execute("PRAGMA integrity_check").fetchone()[0]
    if result != "ok":
        raise SystemExit(f"backup integrity check failed: {result}")
finally:
    target.close()
    source.close()
os.chmod(backup_path, 0o600)
PY
[[ -s "$backup_file" ]] || fail 'database backup was not created'
printf 'Database backup: %s\n' "$backup_file"

mv "$APP_DIR" "$previous"
swapped=1
mv "$stage" "$APP_DIR"
systemctl restart "$SERVICE"
health_check || fail 'new release did not become healthy'

finished=1
rm -rf -- "$previous"
printf 'Release %s deployed successfully\n' "$release_sha"
