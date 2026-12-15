#!/usr/bin/env bash
# Daily refresh of the shadow YourHelp plan (NEXT 6, B4), from cron at 06:00 Kyiv:
#   Shabbat check -> read-only snapshot of the old pipeline -> stop the shadow factory -> scripts/shadow_yh_refresh.sh
#   -> delete the snapshot -> start the factory -> scripts/shadow_yh_verify.py with the shadow Postiz counts.
#
# Usage: scripts/shadow_yh_daily.sh <state-dir> <fork-dir>
#   <state-dir>  compose.env and factory-db/shadow.sqlite3 of the project postiz-cf-shadow (/var/tmp/cfs-shadow)
#   <fork-dir>   postiz-cf checkout with deploy/compose.shadow.yml
# CFS_YH_SOURCE overrides the snapshot source (default /root/compute/yourhelp-autopost, read with `sudo -n cat`).
#
# Exit: 0 refreshed and verified, or skipped in the Shabbat window (nothing touched); 1 a step failed (the old DB
# stays when the refresh fails, and the factory is started again in every case); 2 usage.
# Output: counts and check lines only, never captions or links. A failure also goes to the steward digest.
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "Usage: $0 <state-dir> <fork-dir>" >&2
    exit 2
fi
state=$(cd -- "$1" && pwd -P)
fork=$(cd -- "$2" && pwd -P)
repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
source_dir=${CFS_YH_SOURCE:-/root/compute/yourhelp-autopost}
db="$state/factory-db/shadow.sqlite3"
cd -- "$repo"
export PYTHONDONTWRITEBYTECODE=1
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock
compose=(docker compose --env-file "$state/compose.env" -p postiz-cf-shadow -f "$fork/deploy/compose.shadow.yml")
echo "start $(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Shabbat: the whole run is skipped, nothing is stopped or read. Fail closed like the refresh script: only exit 1
# with an empty stderr means "not in the window".
guard=$(python3 ~/www/server-root/scripts/lib/shabbat.py --check --for content-factory 2>&1 >/dev/null; echo "rc=$?") \
    || true
guard_rc=${guard##*rc=}
guard_err=${guard%rc=*}
if [[ "$guard_rc" == 0 ]]; then
    echo "skip: Shabbat window"
    exit 0
elif [[ "$guard_rc" != 1 || -n "$guard_err" ]]; then
    echo "skip: the Shabbat window is unknown" >&2
    exit 1
fi

failed=()
umask 077
snapshot=$(mktemp -d -- "$state/.snapshot.XXXXXXXX")
drop_snapshot() {
    rm -f -- "$snapshot/slots.json" "$snapshot/slots-state.json" "$snapshot/posted.jsonl"
    rmdir -- "$snapshot" 2>/dev/null || true
}
trap drop_snapshot EXIT

for name in slots.json slots-state.json posted.jsonl; do
    if ! sudo -n cat -- "$source_dir/$name" >"$snapshot/$name"; then
        failed+=("snapshot $name")
    fi
done

if (( ${#failed[@]} == 0 )); then
    # The refresh swaps the DB file: the factory must not hold it open (docs/importers.md, "Shadow").
    if "${compose[@]}" stop cfs-factory >/dev/null 2>&1; then
        if refresh=$(bash scripts/shadow_yh_refresh.sh "$snapshot" "$db" 2>&1); then
            grep -E 'total=[0-9]+' <<<"$refresh" | head -n 1 || true
        else
            printf '%s\n' "$refresh" | tail -n 5 >&2
            failed+=("refresh")
        fi
    else
        failed+=("stop cfs-factory")
    fi
fi
drop_snapshot

if ! "${compose[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 300 cfs-factory >/dev/null 2>&1; then
    failed+=("start cfs-factory")
fi

counts=$("${compose[@]}" exec -T cfs-postgres psql -X -U cfs_postiz -d cfs_postiz -qAt -c \
    'SELECT (SELECT count(*) FROM "Organization"), (SELECT count(*) FROM "Integration"), (SELECT count(*) FROM "Post")' \
    2>/dev/null) || counts=""
if ! PYTHONPATH=src .venv/bin/python scripts/shadow_yh_verify.py --db "$db" --postiz-counts "$counts"; then
    failed+=("verify")
fi

if (( ${#failed[@]} )); then
    summary="Shadow YourHelp: обновление $(date -u +%d.%m\ %H:%M) UTC не прошло: ${failed[*]}. Старая база на месте. Лог: $state/daily.log."
    echo "$summary" >&2
    python3 ~/www/server-root/scripts/steward/notify.py content-factory "$summary" >/dev/null 2>&1 || true
    exit 1
fi
echo "done $(date -u +%Y-%m-%dT%H:%M:%SZ)"
