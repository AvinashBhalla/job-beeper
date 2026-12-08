#!/usr/bin/env bash
# Daily production-only SQLite snapshot with seven dated local recovery points.
# Safe while JobBeeper is live: SQLite's online backup API reads a consistent view.
set -Eeuo pipefail
umask 077

BACKUP_DIR=/var/backups/job-radar-daily
DATA_DIR=/var/lib/docker/volumes/v2_radar-data/_data
CONTAINER=v2-radar-1
RETENTION_HELPER=/usr/local/lib/job-radar-backup/retention.py
KEEP_DAILY=7
TODAY=$(date -u +%Y%m%d)

install -d -m 0700 -o root -g root "$BACKUP_DIR"
[[ -f "$DATA_DIR/config.json" ]] || { echo "missing production config.json" >&2; exit 1; }
[[ -f "$DATA_DIR/config_token" ]] || { echo "missing production config_token" >&2; exit 1; }
docker inspect "$CONTAINER" >/dev/null
[[ "$(docker inspect -f '{{.State.Running}}' "$CONTAINER")" == "true" ]]
docker exec "$CONTAINER" true >/dev/null

# Keep large snapshots on the persistent data volume. The application image
# uses a small, bounded /tmp tmpfs and production databases exceed that size.
inside="/data/.production-jobs-$TODAY.$$"
staged="$BACKUP_DIR/.production-jobs-$TODAY.sqlite3.tmp.$$"
alias_staged="$BACKUP_DIR/.production-jobs.sqlite3.tmp.$$"
inside_auth=""
staged_auth=""
cleanup() {
  if [[ -n "$inside" ]]; then
    docker exec "$CONTAINER" rm -f "$inside" "$inside-wal" "$inside-shm" >/dev/null 2>&1 || true
  fi
  if [[ -n "$inside_auth" ]]; then
    docker exec "$CONTAINER" rm -f "$inside_auth" "$inside_auth-wal" "$inside_auth-shm" >/dev/null 2>&1 || true
  fi
  rm -f "$staged" "$staged-wal" "$staged-shm" "$alias_staged"
  rm -f "$staged_auth" "$staged_auth-wal" "$staged_auth-shm"
}
trap cleanup EXIT

# SQLite's online backup API includes committed WAL content without copying a
# live database file or taking the application offline.
docker exec -i "$CONTAINER" python3 - "$inside" <<'PY'
import os
import sqlite3
import sys

target = sys.argv[1]
source = sqlite3.connect("file:/data/jobs.db?mode=ro", uri=True, timeout=30)
destination = sqlite3.connect(target, timeout=30)
try:
    source.backup(destination, pages=256, sleep=0.05)
    integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
    jobs = destination.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {integrity}")
    print(f"integrity={integrity} jobs={jobs} bytes={os.path.getsize(target)}")
finally:
    destination.close()
    source.close()
PY

docker cp "$CONTAINER:$inside" "$staged" >/dev/null
chown root:root "$staged"
chmod 0600 "$staged"

# Verify the copied host-side bytes as well before publishing either filename.
python3 - "$staged" <<'PY'
import os
import sqlite3
import sys

path = sys.argv[1]
db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=30)
try:
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    jobs = db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"host snapshot integrity check failed: {integrity}")
    print(f"host_integrity={integrity} jobs={jobs} bytes={os.path.getsize(path)}")
finally:
    db.close()
PY

dated_db="$BACKUP_DIR/production-jobs-$TODAY.sqlite3"
current_db="$BACKUP_DIR/production-jobs.sqlite3"

# Preserve the last pre-retention snapshot once. This is a hard link (no extra
# database bytes) and is deliberately outside the dated retention pattern.
legacy_db="$BACKUP_DIR/production-jobs-legacy-pre-retention.sqlite3"
if [[ -f "$current_db" && ! -e "$legacy_db" ]]; then
  legacy_tmp="$BACKUP_DIR/.production-jobs-legacy-pre-retention.tmp.$$"
  ln "$current_db" "$legacy_tmp"
  chown root:root "$legacy_tmp"
  chmod 0600 "$legacy_tmp"
  mv -f "$legacy_tmp" "$legacy_db"
  python3 - "$legacy_db" <<'PY'
import sqlite3
import sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro&immutable=1", uri=True, timeout=30)
try:
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"legacy snapshot integrity check failed: {integrity}")
    print("legacy_snapshot_preserved=ok")
finally:
    db.close()
PY
fi
mv -f "$staged" "$dated_db"
ln "$dated_db" "$alias_staged"
mv -f "$alias_staged" "$current_db"
docker exec "$CONTAINER" rm -f "$inside" "$inside-wal" "$inside-shm" >/dev/null
inside=""
rm -f "$staged-wal" "$staged-shm"

snapshot_file() {
  local source="$1"
  local dated_name="$2"
  local current_name="$3"
  local tmp="$BACKUP_DIR/.$dated_name.tmp.$$"
  local alias_tmp="$BACKUP_DIR/.$current_name.tmp.$$"
  (
    trap 'rm -f "$tmp" "$alias_tmp"' EXIT
    cp -- "$source" "$tmp"
    chown root:root "$tmp"
    chmod 0600 "$tmp"
    mv -f "$tmp" "$BACKUP_DIR/$dated_name"
    ln "$BACKUP_DIR/$dated_name" "$alias_tmp"
    mv -f "$alias_tmp" "$BACKUP_DIR/$current_name"
  )
}

# Better Auth has a separate SQLite file for credentials, sessions and 2FA.
# Snapshot it online with the same root-only permissions and dated retention.
if docker exec "$CONTAINER" test -s /data/better-auth.db; then
  inside_auth="/data/.production-auth-$TODAY.$$"
  staged_auth="$BACKUP_DIR/.production-auth-$TODAY.sqlite3.tmp.$$"
  docker exec -i "$CONTAINER" python3 - "$inside_auth" <<'PY'
import os
import sqlite3
import sys

target = sys.argv[1]
source = sqlite3.connect("file:/data/better-auth.db?mode=ro", uri=True, timeout=30)
destination = sqlite3.connect(target, timeout=30)
try:
    source.backup(destination, pages=256, sleep=0.05)
    integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"Better Auth SQLite integrity check failed: {integrity}")
    print(f"auth_integrity={integrity} bytes={os.path.getsize(target)}")
finally:
    destination.close()
    source.close()
PY
  docker cp "$CONTAINER:$inside_auth" "$staged_auth" >/dev/null
  chown root:root "$staged_auth"
  chmod 0600 "$staged_auth"
  python3 - "$staged_auth" <<'PY'
import sqlite3
import sys

db = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro&immutable=1", uri=True, timeout=30)
try:
    integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"host Better Auth snapshot integrity check failed: {integrity}")
    print(f"host_auth_integrity={integrity}")
finally:
    db.close()
PY
  snapshot_file "$staged_auth" "production-auth-$TODAY.sqlite3" "production-auth.sqlite3"
  docker exec "$CONTAINER" rm -f "$inside_auth" "$inside_auth-wal" "$inside_auth-shm" >/dev/null
  inside_auth=""
  rm -f "$staged_auth" "$staged_auth-wal" "$staged_auth-shm"
  staged_auth=""
fi

# Pair the DB snapshot with the runtime configuration and its token.
snapshot_file "$DATA_DIR/config.json" "production-config-$TODAY.json" "production-config.json"
python3 -m json.tool "$BACKUP_DIR/production-config-$TODAY.json" >/dev/null
snapshot_file "$DATA_DIR/config_token" "production-config-token-$TODAY" "production-config-token"

# Prune only the three exact dated production families, never old rollbacks.
python3 "$RETENTION_HELPER" --directory "$BACKUP_DIR" --keep "$KEEP_DAILY"

# Preserve the existing pre-release checksum record for historical rollback files.
MANIFEST_TMP=/var/backups/.job-radar-pre-release-20261106.SHA256SUMS.tmp
(
  cd /var/backups
  find job-radar-pre-release-20261106 job-radar-daily -type f \
    ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum
) > "$MANIFEST_TMP"
chown root:root "$MANIFEST_TMP"
chmod 0600 "$MANIFEST_TMP"
mv -f "$MANIFEST_TMP" /var/backups/job-radar-pre-release-20261106/SHA256SUMS

echo "snapshot_ok container=$CONTAINER file=$dated_db bytes=$(stat -c %s "$dated_db")"
echo "current_alias=$current_db"
echo "config_snapshot=production-config-$TODAY.json"
echo "retention_keep=$KEEP_DAILY"
echo "snapshot_manifest=$BACKUP_DIR/SHA256SUMS"
