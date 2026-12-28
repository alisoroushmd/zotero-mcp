#!/usr/bin/env bash
# Zotero SQLite snapshot for the Claude Code PreToolUse hook.
#
# Canonical, versioned copy: ~/code/zotero-mcp/scripts/zotero-snapshot.sh
# Installed copy (the one ~/.claude/settings.json runs): ~/Zotero/_scripts/snapshot.sh
# Keep the two identical.
#
# Usage: zotero-snapshot.sh [reason]
#   reason: short tag (e.g. the MCP tool name) recorded in the filename.
# Env overrides: ZOTERO_DB, SNAPSHOT_DIR, KEEP_NEWEST, DAILY_DAYS,
#   RESTORE_POINT_DAYS, SQLITE3.
#
# Cleanup (runs only after the new snapshot has been verified) keeps:
#   - the newest KEEP_NEWEST snapshots, for undoing recent single writes
#   - the first snapshot of each day for DAILY_DAYS days (state before that day)
#   - session restore points (apply-plan*, manual*) and the snapshot taken before
#     emptying the trash, for RESTORE_POINT_DAYS days
# and deletes the rest. Files not named by this script are never touched.
#
# Exit codes (Claude Code hook semantics):
#   0  verified, non-empty snapshot written; path printed on stderr
#   2  snapshot could NOT be taken or verified; the tool call is BLOCKED.
#      (Exit 1 is a *non-blocking* error to Claude Code, which is why the
#      previous version of this script let 909 permanent deletes through on
#      2026-09-16 while leaving 0-byte "snapshots" behind.)
#
# Why not just `sqlite3 src ".backup dest"`?
#   Zotero desktop opens its database with locking_mode=EXCLUSIVE. While it is
#   running, every other connection (including the Backup API and VACUUM INTO)
#   fails with "database is locked", but sqlite3 has already created the empty
#   destination file, and `PRAGMA integrity_check` on a 0-byte file prints "ok".
#   Opening with ?immutable=1 avoids the lock but ignores the WAL, so the copy
#   is stale by everything not yet checkpointed (observed 147 attachments and
#   147 items behind on 2026-09-16).
#
# Strategy:
#   1. Try the Backup API (correct and cheap when Zotero is not running).
#   2. If locked, copy the main file + WAL to a private temp dir, let SQLite
#      replay the WAL on the copy (it rebuilds the -shm index itself), then
#      checkpoint into a single self-contained file. The copy is retried if the
#      source files changed underneath us.
#   3. Verify: file non-empty, valid SQLite header, integrity_check == ok,
#      items table readable and non-empty. Anything else -> cleanup, exit 2.
set -uo pipefail

ZOTERO_DB="${ZOTERO_DB:-$HOME/Zotero/zotero.sqlite}"
SNAPSHOT_DIR="${SNAPSHOT_DIR:-$HOME/Zotero/_snapshots}"
KEEP_NEWEST="${KEEP_NEWEST:-20}"
DAILY_DAYS="${DAILY_DAYS:-30}"
RESTORE_POINT_DAYS="${RESTORE_POINT_DAYS:-90}"
SQLITE3="${SQLITE3:-}"
REASON="${1:-manual}"

fail() {
  echo "zotero-snapshot: BLOCKED: $*" >&2
  exit 2
}

REASON_SAFE=$(printf '%s' "$REASON" | tr -c 'a-zA-Z0-9_-' '_' | cut -c1-64)
[[ -z "$REASON_SAFE" ]] && REASON_SAFE=manual

# Locate sqlite3 even under a minimal hook PATH.
if [[ -z "$SQLITE3" ]]; then
  for cand in "$(command -v sqlite3 2>/dev/null || true)" /opt/homebrew/opt/sqlite/bin/sqlite3 /opt/homebrew/bin/sqlite3 /usr/local/bin/sqlite3 /usr/bin/sqlite3; do
    if [[ -n "$cand" && -x "$cand" ]]; then SQLITE3="$cand"; break; fi
  done
fi
[[ -n "$SQLITE3" && -x "$SQLITE3" ]] || fail "sqlite3 binary not found (PATH=$PATH)"

[[ -f "$ZOTERO_DB" ]] || fail "source DB not found: $ZOTERO_DB"
mkdir -p "$SNAPSHOT_DIR" || fail "cannot create $SNAPSHOT_DIR"

TS=$(date +%Y%m%d-%H%M%S)
# The PID keeps concurrent hook runs (parallel MCP writes) in the same second
# from writing, verifying, or aborting on one shared file (2026-10-03).
DEST="$SNAPSHOT_DIR/${TS}_${REASON_SAFE}_$$.sqlite"
WORK=$(mktemp -d "${TMPDIR:-/tmp}/zotero-snapshot.XXXXXX") || fail "cannot create temp dir"

cleanup() {
  rm -rf "$WORK"
}
abort() {
  rm -f "$DEST" "$DEST-wal" "$DEST-shm"
  cleanup
  fail "$@"
}
trap cleanup EXIT

# --- Step 1: Backup API (works when nothing holds an exclusive lock). --------
method=""
if err=$("$SQLITE3" "$ZOTERO_DB" ".backup '$DEST'" 2>&1) && [[ -s "$DEST" ]]; then
  method="backup-api"
else
  rm -f "$DEST"
  case "$err" in
    *"database is locked"*|*"locked"*|"") : ;;  # expected while Zotero desktop runs
    *) echo "zotero-snapshot: .backup failed ($err); falling back to file copy" >&2 ;;
  esac

  # --- Step 2: copy main file + WAL, replay on the copy. --------------------
  WAL="$ZOTERO_DB-wal"
  copied=0
  for attempt in 1 2 3; do
    before=$(stat -f '%z:%m' "$ZOTERO_DB" 2>/dev/null; [[ -f "$WAL" ]] && stat -f '%z:%m' "$WAL")
    cp "$ZOTERO_DB" "$WORK/db.sqlite" || abort "cp of main database failed"
    if [[ -f "$WAL" ]]; then
      cp "$WAL" "$WORK/db.sqlite-wal" || abort "cp of WAL failed"
    fi
    after=$(stat -f '%z:%m' "$ZOTERO_DB" 2>/dev/null; [[ -f "$WAL" ]] && stat -f '%z:%m' "$WAL")
    if [[ "$before" == "$after" ]]; then copied=1; break; fi
    echo "zotero-snapshot: source changed during copy (attempt $attempt), retrying" >&2
    rm -f "$WORK/db.sqlite" "$WORK/db.sqlite-wal" "$WORK/db.sqlite-shm"
    sleep 0.5
  done
  [[ $copied -eq 1 ]] || abort "source database kept changing during copy"

  # Replay WAL into the copy, then write a single-file snapshot.
  if ! out=$("$SQLITE3" "$WORK/db.sqlite" "PRAGMA wal_checkpoint(TRUNCATE);" 2>&1); then
    abort "WAL replay on copy failed: $out"
  fi
  if ! out=$("$SQLITE3" "$WORK/db.sqlite" ".backup '$DEST'" 2>&1); then
    abort "backup from replayed copy failed: $out"
  fi
  method="copy+wal-replay"
fi

# --- Step 3: verify. ---------------------------------------------------------
[[ -s "$DEST" ]] || abort "snapshot file is empty: $DEST"
# The backup inherits WAL mode from its source; make the snapshot a single
# self-contained file so it can be copied or opened read-only anywhere.
"$SQLITE3" "$DEST" "PRAGMA journal_mode=DELETE;" >/dev/null 2>&1 || abort "could not switch snapshot to rollback journal mode"
rm -f "$DEST-wal" "$DEST-shm"
size=$(stat -f '%z' "$DEST")
[[ "$size" -ge 4096 ]] || abort "snapshot implausibly small ($size bytes): $DEST"
header=$(head -c 15 "$DEST" 2>/dev/null)
[[ "$header" == "SQLite format 3" ]] || abort "snapshot lacks SQLite header: $DEST"

integrity=$("$SQLITE3" "$DEST" "PRAGMA integrity_check;" 2>&1) || abort "integrity_check errored: $integrity"
[[ "$integrity" == "ok" ]] || abort "integrity_check failed: ${integrity:0:200}"

items=$("$SQLITE3" "$DEST" "SELECT count(*) FROM items;" 2>&1) || abort "cannot read items table: $items"
[[ "$items" =~ ^[0-9]+$ && "$items" -gt 0 ]] || abort "snapshot has no items (count=$items)"

prune() {
  local daily_cut restore_cut f base day reason prev="" first total i=0 removed=0
  local files=("$SNAPSHOT_DIR"/[0-9]*_*.sqlite)  # names start with a timestamp, so this is oldest first
  daily_cut=$(date -v-"${DAILY_DAYS}"d +%Y%m%d) || return 0
  restore_cut=$(date -v-"${RESTORE_POINT_DAYS}"d +%Y%m%d) || return 0
  [[ "$KEEP_NEWEST" =~ ^[0-9]+$ && "$daily_cut" =~ ^[0-9]{8}$ && "$restore_cut" =~ ^[0-9]{8}$ ]] || return 0
  total=${#files[@]}
  for f in "${files[@]}"; do
    i=$((i + 1))
    base=${f##*/}
    [[ "$base" =~ ^([0-9]{8})-[0-9]{6}_(.+)\.sqlite$ && -f "$f" ]] || continue
    day=${BASH_REMATCH[1]} reason=${BASH_REMATCH[2]}
    if [[ ! -s "$f" ]]; then rm -f -- "$f"; continue; fi  # empty leftover
    first=0; [[ "$day" != "$prev" ]] && first=1
    prev=$day
    [[ $((total - i)) -lt $KEEP_NEWEST ]] && continue
    [[ $first -eq 1 && "$day" -ge "$daily_cut" ]] && continue
    case "$reason" in
      apply-plan*|manual*|empty_trash*) [[ "$day" -ge "$restore_cut" ]] && continue ;;
    esac
    rm -f -- "$f" && removed=$((removed + 1))
  done
  [[ $removed -eq 0 ]] || echo "zotero-snapshot: cleaned up $removed old snapshot(s)" >&2
}
prune || true

echo "zotero-snapshot: OK ($method, $items items, $size bytes): $DEST" >&2
exit 0
