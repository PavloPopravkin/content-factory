#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 ]]; then
    echo "Usage: $0 <snapshot-dir> <out-db>" >&2
    exit 2
fi

# Fail closed: only an explicit "not in the window" result (exit 1 with empty stderr) lets the refresh run.
# Exit 0 means Shabbat, exit 2 means the window is unknown, and a crash prints a traceback to stderr.
guard_status=0
# Capture stderr through a sentinel: $( ) strips trailing newlines, so a lone "\n" would read as empty.
guard_stderr=$(python3 ~/www/server-root/scripts/lib/shabbat.py --check --for content-factory 2>&1 >/dev/null; echo "rc=$?") \
    || true
guard_status=${guard_stderr##*rc=}
guard_stderr=${guard_stderr%rc=*}
if [[ "$guard_status" == 0 ]]; then
    echo 'YourHelp shadow refresh paused during Shabbat' >&2
    exit 1
elif [[ "$guard_status" != 1 || -n "$guard_stderr" ]]; then
    echo 'YourHelp shadow refresh could not verify the Shabbat window' >&2
    exit 1
fi

repo_root=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
snapshot_dir=$(cd -- "$1" && pwd -P)
out_dir=$(cd -- "$(dirname -- "$2")" && pwd -P)
out_db="$out_dir/$(basename -- "$2")"
for name in slots.json slots-state.json posted.jsonl; do
    source_file="$snapshot_dir/$name"
    if [[ ! -f "$source_file" || ! -r "$source_file" ]]; then
        echo "Missing or unreadable snapshot file: $source_file" >&2
        exit 1
    fi
    if [[ "$out_db" -ef "$source_file" ]]; then
        echo "Output database overlaps a snapshot file: $source_file" >&2
        exit 1
    fi
done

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
summary=$(PYTHONPATH=src .venv/bin/python -m content_factory.cli --tenants-root tenants \
    import yourhelp --tenant yourhelp --source "$snapshot_dir/slots.json" \
    --state "$snapshot_dir/slots-state.json" --journal "$snapshot_dir/posted.jsonl" --db "$temp_db" --apply)
printf '%s\n' "$summary"

# An empty or damaged snapshot must never replace a working shadow DB; zero totals cannot be told from damage.
summary_re='total=([0-9]+) published=([0-9]+) planned=([0-9]+)'
if [[ ! "$summary" =~ $summary_re ]]; then
    echo 'Import summary has no totals; keeping the old database' >&2
    exit 1
fi
if [[ "${BASH_REMATCH[1]}" == 0 || "${BASH_REMATCH[2]}" == 0 ]]; then
    echo "Snapshot has no entries or no published history (total=${BASH_REMATCH[1]} published=${BASH_REMATCH[2]}); keeping the old database" >&2
    exit 1
fi
if [[ "$summary" == *$'\n'"  warning: "* ]]; then
    echo 'Import reported warnings; keeping the old database' >&2
    exit 1
fi

while IFS= read -r line; do
    [[ "$line" == '  skipped '* ]] || continue
    case "${line#*: }" in
        'legacy state without a publication receipt' | 'past plan entry without a publication receipt' | \
        'held for manual approval') ;;
        *) echo "Unexpected skip reason: $line" >&2; exit 1 ;;
    esac
done <<< "$summary"

if [[ ! -s "$temp_db" ]]; then
    PYTHONPATH=src .venv/bin/python -m content_factory.cli --db "$temp_db" db migrate
fi

# SQLite sidecars belong to their original database. Never replace a live writer's database.
for db in "$out_db" "$temp_db"; do
    if [[ -e "$db-wal" || -e "$db-shm" || -e "$db-journal" ]]; then
        echo "SQLite sidecar prevents replacement: $db" >&2
        exit 1
    fi
done
mv -fT -- "$temp_db" "$out_db"
