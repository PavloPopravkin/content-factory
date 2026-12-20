#!/usr/bin/env bash
set -euo pipefail

# The daily job may supply an already imported DB and its private summary. This script never creates capture evidence.
if [[ $# != 2 && $# != 4 ]]; then
    echo "Usage: $0 <snapshot-dir> <out-db>" >&2
    exit 2
fi

# Only diagnostics authored here leave stderr. In particular, subprocess failures can contain snapshot data.
exec 3>&2 2>/dev/null
fail() { printf '%s\n' "$1" >&3; exit "${2:-1}"; }
trap 'fail "refresh operation failed"' ERR

# Fail closed: only an explicit "not in the window" result (exit 1 with empty stderr) lets the refresh run.
# Exit 0 means Shabbat, exit 2 means the window is unknown, and a crash prints a traceback to stderr.
guard_status=0
# Capture stderr through a sentinel: $( ) strips trailing newlines, so a lone "\n" would read as empty.
guard_stderr=$(python3 ~/www/server-root/scripts/lib/shabbat.py --check --for content-factory 2>&1 >/dev/null; echo "rc=$?") \
    || true
guard_status=${guard_stderr##*rc=}
guard_stderr=${guard_stderr%rc=*}
if [[ "$guard_status" == 0 ]]; then
    fail "Shabbat window"
elif [[ "$guard_status" != 1 || -n "$guard_stderr" ]]; then
    fail "Shabbat window unknown"
fi

repo_root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
snapshot_dir=$(cd -- "$1" && pwd -P)
out_dir=$(cd -- "$(dirname -- "$2")" && pwd -P)
out_db="$out_dir/$(basename -- "$2")"
for name in slots.json slots-state.json posted.jsonl; do
    source_file="$snapshot_dir/$name"
    if [[ ! -f "$source_file" || ! -r "$source_file" ]]; then
        fail "missing or unreadable snapshot"
    fi
    # A failed copy leaves an empty file, and an empty state or journal reads as "nothing was ever published".
    if [[ ! -s "$source_file" ]]; then
        fail "empty snapshot"
    fi
    if [[ "$out_db" -ef "$source_file" ]]; then
        fail "database overlaps snapshot"
    fi
done

# One refresh per output database: a slower parallel run must not swap an older plan over a newer one.
exec 9>>"$out_db.refresh.lock"
if ! flock -n 9; then
    fail "another refresh holds the lock"
fi

db_identity() {
    if [[ -e "$out_db" || -L "$out_db" ]]; then
        stat -Lc '%d:%i|%s|%y|%z' -- "$out_db"
    else
        echo missing
    fi
}
previous_identity=$(db_identity)
if [[ -n "${CFS_YH_EXPECTED_DB_IDENTITY:-}" && "$previous_identity" != "$CFS_YH_EXPECTED_DB_IDENTITY" ]]; then
    fail "current database changed"
fi

# Only sidecars already present on entry to a prepared refresh are eligible for the daily recovery (exit 75).
# A sidecar first seen later can indicate a new writer. Neither case opens or removes the old sidecars.
has_sidecar() {
    local path suffix target
    local paths=("$1")
    if [[ -L "$1" ]]; then
        target=$(realpath -e -- "$1") || return 0
        paths+=("$target")
    fi
    for path in "${paths[@]}"; do
        for suffix in -wal -shm -journal; do
            [[ ! -e "$path$suffix" && ! -L "$path$suffix" ]] || return 0
        done
    done
    return 1
}
if has_sidecar "$out_db"; then
    if [[ $# == 4 ]]; then fail "current SQLite sidecar" 75; fi
    fail "current SQLite sidecar"
fi

scratch=$(mktemp -d -- "$out_dir/.shadow-yh-refresh.XXXXXXXX")
temp_db="$scratch/shadow.sqlite3"
cleanup() {
    rm -f -- "$temp_db" "$temp_db.lock" "$temp_db-wal" "$temp_db-shm" "$temp_db-journal"
    rmdir -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

cd -- "$repo_root"
export PYTHONDONTWRITEBYTECODE=1

# The swap destroys the evidence of anything the current shadow DB did. Prove first that it sent nothing (database
# checks only: the Postiz counts need psql and belong to the caller; the age check is off because a stalled refresh
# must stay repairable). One failed check keeps the old database as evidence and the refresh does not run.
# sends_clean DB: checks 1-3 of scripts/shadow_yh_verify.py, exit 0 and exactly three PASS lines.
sends_clean() {
    local checks rc=0
    checks=$(PYTHONPATH=src .venv/bin/python scripts/shadow_yh_verify.py --db "$1" --sends-only 2>&1) || rc=$?
    if [[ "$rc" != 0 || "$checks" == *'FAIL '* || $(grep -c '^PASS ' <<< "$checks") != 3 ]]; then
        return 1
    fi
}
if [[ -s "$out_db" ]] && ! sends_clean "$out_db"; then
    fail "current database failed send checks"
fi

if [[ $# == 4 ]]; then
    prepared_db="$3"
    [[ -f "$prepared_db" && -s "$prepared_db" && ! "$prepared_db" -ef "$out_db" ]] || fail "invalid staged database"
    if has_sidecar "$prepared_db"; then fail "staged SQLite sidecar"; fi
    cp -- "$prepared_db" "$temp_db" || fail "staged database copy failed"
    summary=$(<"$4")
else
    summary=$(PYTHONPATH=src .venv/bin/python -m content_factory.cli --tenants-root tenants \
        import yourhelp --tenant yourhelp --source "$snapshot_dir/slots.json" \
        --state "$snapshot_dir/slots-state.json" --journal "$snapshot_dir/posted.jsonl" --db "$temp_db" --apply) \
        || fail "snapshot import failed"
fi

# An empty or damaged snapshot must never replace a working shadow DB; zero totals cannot be told from damage.
summary_re='^applied importer=yourhelp tenant=yourhelp (total=([0-9]+) published=([0-9]+) planned=[0-9]+) '
if [[ ! "$summary" =~ $summary_re ]]; then
    fail "missing applied import summary"
fi
totals=${BASH_REMATCH[1]}
if [[ $# == 2 && ( "${BASH_REMATCH[2]}" == 0 || "${BASH_REMATCH[3]}" == 0 ) ]]; then
    fail "no entries or published history"
fi
if [[ "$summary" == *$'\n'"  warning: "* ]]; then
    fail "import reported warnings"
fi

while IFS= read -r line; do
    [[ "$line" == '  skipped '* ]] || continue
    case "${line#*: }" in
        'legacy state without a publication receipt' | 'past plan entry without a publication receipt' | \
        'held for manual approval') ;;
        *) fail "unexpected import skip reason" ;;
    esac
done <<< "$summary"

[[ -s "$temp_db" ]] || fail "invalid staged database"

# SQLite sidecars belong to their original database. Never replace a live writer's database.
check_sidecars() {
    if has_sidecar "$out_db"; then fail "current SQLite sidecar"; fi
    if has_sidecar "$temp_db"; then fail "staged SQLite sidecar"; fi
}
check_sidecars

# Manual refresh retains its published-count check. No writer touches either database at this point.
published_count() {
    PYTHONPATH=src .venv/bin/python - "$@" <<'PY'
import sqlite3
import sys
from pathlib import Path

db = sqlite3.connect(Path(sys.argv[1]).resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
print(db.execute("SELECT count(DISTINCT slot_id) FROM delivery WHERE tenant_slug='yourhelp' AND state='published'")
      .fetchone()[0])
db.close()
PY
}
if [[ $# == 4 ]]; then
    # Repeat the preflight under the refresh lock, against the actual copy about to be swapped in.
    PYTHONPATH=src .venv/bin/python -m content_factory.shadow_evidence --retain \
        "$snapshot_dir/slots.json" "$out_db" "$temp_db" >/dev/null || fail "retained history check failed"
elif [[ -s "$out_db" ]]; then
    PYTHONPATH=src .venv/bin/python -m content_factory.shadow_evidence --check-manual "$out_db" >/dev/null \
        || fail "retained history check failed"
    new_published=$(published_count "$temp_db")
    if ! old_published=$(published_count "$out_db"); then
        fail "cannot count current published posts"
    fi
    if (( new_published < old_published )); then
        fail "fewer published posts"
    fi
fi
# The new database must be as clean as the old one before it takes its place.
if ! sends_clean "$temp_db"; then
    fail "staged database failed send checks"
fi
check_sidecars
if [[ $(db_identity) != "$previous_identity" ]]; then
    fail "current database changed"
fi
mv -fT -- "$temp_db" "$out_db" || fail "database replacement failed"
printf '%s\n' "$totals"
