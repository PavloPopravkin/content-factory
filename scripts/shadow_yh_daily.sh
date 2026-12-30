#!/usr/bin/env bash
# Daily refresh of the shadow YourHelp plan (NEXT 6, B4), from cron at 04:00 UTC. Read-only preview: the job
# copies 3 files (read-only `sudo -n cat`), rebuilds only the private shadow DB and checks Postiz = 1 org, 0
# integrations, 0 posts. It has no publish path.
#
#   Shabbat guard (now + whole budget) -> prove the container is the shadow one -> check the pair of the working
#   database, if one is set -> capture, stage and check retention
#   -> [guard] stop cfs-factory -> [guard] scripts/shadow_yh_refresh.sh -> [guard] start cfs-factory (one retry)
#   -> scripts/shadow_yh_verify.py with the shadow Postiz counts -> [guard] match closed Kyiv days -> delete snapshot.
#
# Usage: scripts/shadow_yh_daily.sh <state-dir> <fork-dir>
#   <state-dir>  compose.env and factory-db/shadow.sqlite3 of the project postiz-cf-shadow (/var/tmp/cfs-shadow)
#   <fork-dir>   postiz-cf checkout with deploy/compose.shadow.yml
# CFS_YH_SOURCE overrides the refresh source. Only direct reads of the canonical legacy source count as match evidence.
# CFS_YH_FACTORY_DB, set after a channel handoff, is the working factory database: the match reads a snapshot of it to
#   prove the factory's posts. It must equal cf_db in .tgcamp-handoff.json of the legacy source, and that file must not
#   be a symlink. Checked before the capture: when it fails there is no refresh either, the factory keeps running on the
#   old shadow DB, the match report stays as it was and the run exits 1.
#
# Exit: 0 refreshed, verified and reported, or skipped (Shabbat window, or another run is active: nothing touched);
#       1 a step failed; 2 usage.
#
# Guard: [guard] = ~/www/server-root/scripts/lib/shabbat.py --check --for content-factory, asked for "now" and for
#   "now + the time the phase needs" (--at). Only exit 1 with an empty stderr means clear; everything else is closed.
#   BOTH points must be clear. Every guard process has a finite TERM+KILL limit (so has the notify process).
#   Every start, including the retry and the recovery after a failure or TERM, asks again. A blocked start leaves
#   the factory stopped (the preview is down, nothing else) and says so.
# Time: the whole run is capped at BUDGET seconds and every external command at its own limit (`timeout`).
# Logs: phase names, return codes, counts and fixed failure reasons. Source text, subprocess output and compose.env
#   never reach stdout, stderr, the digest or disk: they go to files in the private tmpfs dir and are deleted.
# Snapshot: only in a 0700 dir on tmpfs ($XDG_RUNTIME_DIR, /run/user/UID or /dev/shm), never on a persistent disk.
#   TERM/INT/HUP: the running command is stopped, the snapshot is deleted, no new work starts, and the factory is
#   restarted if this run stopped it and the guard allows it. LIMIT: SIGKILL (or power loss) cannot be trapped. Files stay in the 0700 tmpfs dir
#   until the next run of THIS state dir replaces its own dir (named by a hash of the state dir, made under its lock;
#   nothing else in the runtime dir is touched) or the host reboots; the factory
#   stays stopped until the next run (the next run starts it again after its refresh).
# DB: scripts/shadow_yh_refresh.sh swaps the DB with one atomic rename as its last step, so the DB is either the old
#   or the new valid file. The summary says which one from the file identity before/after, not from the exit code.
#   There is no rollback: a red check after the swap keeps the new DB (its send checks passed before the swap) and
#   a red check 1-4 is evidence that must not be replaced.
set -uo pipefail
umask 077

BUDGET=1800          # whole run, seconds
MAX_BYTES=33554432   # per source file (32 MiB); a larger file fails the run
export PYTHONDONTWRITEBYTECODE=1

if [[ $# != 2 ]]; then
    echo "Usage: $0 <state-dir> <fork-dir>" >&2
    exit 2
fi
state=$(cd -- "$1" 2>/dev/null && pwd -P) || { echo "Usage: $0 <state-dir> <fork-dir>" >&2; exit 2; }
fork=$(cd -- "$2" 2>/dev/null && pwd -P) || { echo "Usage: $0 <state-dir> <fork-dir>" >&2; exit 2; }
repo=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
legacy_dir=/root/compute/yourhelp-autopost
source_dir=${CFS_YH_SOURCE:-$legacy_dir}
factory_db=${CFS_YH_FACTORY_DB:-}
db="$state/factory-db/shadow.sqlite3"
compose_file="$fork/deploy/compose.shadow.yml"
guard_py="$HOME/www/server-root/scripts/lib/shabbat.py"
notify_py="$HOME/www/server-root/scripts/steward/notify.py"
cd -- "$repo" || exit 1

# Compose reads COMPOSE_* from the environment before it reads the env file: one inherited
# COMPOSE_REMOVE_ORPHANS=true would let `up` delete containers of the project that this file does not list.
while IFS= read -r var; do unset "$var"; done < <(compgen -e | grep -E '^COMPOSE_' || true)
export COMPOSE_REMOVE_ORPHANS=false
unset DOCKER_CONTEXT
export DOCKER_HOST=unix:///var/run/docker.sock
compose=(docker compose --env-file "$state/compose.env" -p postiz-cf-shadow -f "$compose_file")

echo "start $(date -u +%Y-%m-%dT%H:%M:%SZ)"
deadline=$((SECONDS + BUDGET))

# One run at a time: two overlapping runs would stop and start the same container.
exec 8>>"$state/.daily.lock"
if ! flock -n 8; then
    echo "skip: another run is active, nothing touched"
    exit 0
fi

# --- Shabbat guard --------------------------------------------------------------------------------------------
block=""
block_kind=""
# guard1 [AT_SECONDS]: one canonical check, for now or for now + AT_SECONDS. 0 = clear; 1 = blocked.
guard1() {
    local at=() out rc err
    [[ -z "${1:-}" ]] || at=(--at "$(date -u -d "+$1 seconds" +%Y-%m-%dT%H:%M:%S+00:00)")
    # stderr is captured through a sentinel: $( ) strips trailing newlines, a lone "\n" would read as empty.
    out=$(timeout -k 5 30 python3 "$guard_py" --check --for content-factory ${at[@]+"${at[@]}"} 2>&1 >/dev/null </dev/null
          echo "rc=$?") || true
    rc=${out##*rc=}
    err=${out%rc=*}
    if [[ "$rc" == 1 && -z "$err" ]]; then
        return 0
    elif [[ "$rc" == 0 ]]; then
        block="Shabbat window"; block_kind=window
    else
        block="Shabbat window unknown"; block_kind=unknown
    fi
    return 1
}
# guard LOOKAHEAD_SECONDS: clear now AND at now + LOOKAHEAD; 1 = blocked ($block, $block_kind set).
guard() {
    guard1 || return 1
    (( $1 > 0 )) || return 0
    guard1 "$1"
}
# stateful_ok PHASE NEED_SECONDS [LOOKAHEAD]: enough budget left and the guard clear for the whole phase.
stateful_ok() {
    local left=$((deadline - SECONDS))
    if (( left < $2 )); then
        block="no time left ($left s < $2 s)"; block_kind=time
        return 1
    fi
    guard "${3:-$2}" || return 1
    # After TERM no new work starts; only the recovery of the owned factory goes on.
    if (( terminated && ! recovering )); then block="terminated"; block_kind=term; return 1; fi
    return 0
}

# Skip before touching anything when the window is now or begins within the budget.
if ! guard "$BUDGET"; then
    if [[ "$block_kind" == window ]]; then
        echo "skip: Shabbat window (now or within the $BUDGET s budget), nothing touched"
        exit 0
    fi
    echo "skip: the Shabbat window is unknown" >&2
    exit 1
fi

# --- private ephemeral runtime dir ----------------------------------------------------------------------------
runtime=""
for base in "${XDG_RUNTIME_DIR:-}" "/run/user/$(id -u)" /dev/shm; do
    [[ -n "$base" && -d "$base" && -w "$base" ]] || continue
    case $(stat -f -c %T -- "$base" 2>/dev/null) in tmpfs | ramfs) runtime=$base; break ;; esac
done
if [[ -z "$runtime" ]]; then
    echo "no tmpfs runtime dir for the snapshot; nothing touched" >&2
    exit 1
fi
avail=$(df --output=avail -B1 -- "$runtime" 2>/dev/null | tail -n 1 | tr -d ' ')
if [[ ! "$avail" =~ ^[0-9]+$ ]] || (( avail < 3 * MAX_BYTES + 16777216 )); then
    echo "not enough tmpfs space for the snapshot; nothing touched" >&2
    exit 1
fi
# The lock is held: a leftover dir of ours belongs to a run that was killed.
# The dir name comes from this state dir and the lock above is per state dir: only our own leftover is replaced.
work="$runtime/cfs-yh-daily.$(printf %s "$state" | sha256sum | cut -c1-16)"
if [[ -e "$work" || -L "$work" ]]; then
    [[ -d "$work" && ! -L "$work" && -O "$work" ]] && rm -rf -- "$work"
fi
mkdir -m 700 -- "$work" || { echo "cannot create the runtime dir" >&2; exit 1; }
snap="$work/snap"
mkdir -m 700 -- "$snap"
drop_snapshot() {
    rm -f -- "$snap"/* "$work"/*.out "$work/staged.sqlite3"{,-wal,-shm,-journal,.lock} 2>/dev/null
}
cleanup() { drop_snapshot; rmdir -- "$snap" "$work" 2>/dev/null || true; }
trap cleanup EXIT

# --- bounded commands, signals ---------------------------------------------------------------------------------
child=0
terminated=0
recovering=0
on_signal() {
    terminated=1
    # While recovering, the restart is the point of the signal handling: it is bounded and runs to its end.
    if (( ! recovering && child )); then kill -TERM "$child" 2>/dev/null || true; fi
}
trap on_signal TERM INT HUP
# run SECONDS CMD...: CMD in the background under `timeout`, so a signal to this script is handled at once.
# The caller redirects the output.
run() {
    local secs=$1 rc=0
    shift
    # After TERM nothing new starts, except the recovery of the known factory.
    if (( terminated && ! recovering )); then return 143; fi
    timeout -k 10 "$secs" "$@" </dev/null &
    child=$!
    # TERM between the check and here: stop the command that just started.
    if (( terminated && ! recovering )); then kill -TERM "$child" 2>/dev/null || true; fi
    while :; do
        wait "$child"; rc=$?
        kill -0 "$child" 2>/dev/null || break   # interrupted by a deferred signal: the command still runs
    done
    child=0
    return "$rc"
}
phase() { echo "phase $1 rc=$2 t=$((BUDGET - deadline + SECONDS))s"; }

failed=()
stopped=0
svc="not touched"
skipped=0
db_sig() { stat -Lc '%d:%i' -- "$db" 2>/dev/null || echo none; }
db_before=$(db_sig)

# read_source NAME: one source file into the tmpfs snapshot, at most MAX_BYTES, never empty.
read_source() {
    local size
    (( ! terminated )) || return 1
    run 30 bash -c 'set -o pipefail; sudo -n cat -- "$1" | head -c "$2"' _ "$source_dir/$1" "$((MAX_BYTES + 1))" \
        >"$snap/$1" 2>/dev/null || return 1
    size=$(stat -c %s -- "$snap/$1") || return 1
    (( size > 0 && size <= MAX_BYTES ))
}

PAIR_PY='
import json, sys
path, cf_db, legacy_root = sys.argv[1:4]
try:
    pair = json.load(open(path, encoding="utf-8"))
    ok = cf_db.startswith("/") and pair == {"cf_db": cf_db, "legacy_root": legacy_root}
except Exception:
    ok = False
sys.exit(0 if ok else 1)
'
# factory_db_paired: no working database is asked for, or it is the one the legacy side handed the channel to.
factory_db_paired() {
    [[ -n "$factory_db" ]] || return 0
    # nofollow: the handoff refuses a symlink here too (O_NOFOLLOW in yourhelp_handoff.configured_root).
    run 30 sudo -n dd "if=$legacy_dir/.tgcamp-handoff.json" iflag=nofollow bs=4096 count=1 status=none \
        >"$work/pair.out" 2>/dev/null || return 1
    run 30 python3 -I -c "$PAIR_PY" "$work/pair.out" "$factory_db" "$legacy_dir" >/dev/null 2>&1
}

# resolve_one SERVICE: the full ID of the one container of project postiz-cf-shadow / SERVICE, else failure.
resolve_one() {
    local ids
    run 30 docker ps -aq --no-trunc --filter label=com.docker.compose.project=postiz-cf-shadow \
        --filter "label=com.docker.compose.service=$1" >"$work/ids.out" 2>/dev/null || return 1
    ids=$(<"$work/ids.out")
    [[ "$ids" =~ ^[0-9a-f]{64}$ ]] || return 1
    printf %s "$ids"
}

# `docker inspect ID` is read as JSON, never sliced by separators.
INSPECT_PY='
import json, os, sys
kind, cid, compose_file, db_dir, path, require_stopped = sys.argv[1:7]
try:
    data = json.load(open(path))
    assert isinstance(data, list) and len(data) == 1
    c = data[0]
    labels = (c.get("Config") or {}).get("Labels") or {}
    mounts = c.get("Mounts") or []
    assert c.get("Id") == cid
    assert labels.get("com.docker.compose.project") == "postiz-cf-shadow"
    if kind == "factory":
        assert labels.get("com.docker.compose.service") == "cfs-factory"
        cfg = labels.get("com.docker.compose.project.config_files") or ""
        assert os.path.exists(cfg) and os.path.realpath(cfg) == compose_file
        assert any(m.get("Source") == db_dir and m.get("Destination") == "/var/lib/cfs-factory" for m in mounts)
        if require_stopped:
            assert (c.get("State") or {}).get("Running") is False
    else:
        assert labels.get("com.docker.compose.service") == "cfs-postgres"
        assert any(m.get("Type") == "volume" and m.get("Name") == "postiz-cf-shadow_cfs-postgres-data"
                   and m.get("Destination") == "/var/lib/postgresql/data" for m in mounts)
except Exception:
    sys.exit(1)
'
# inspect_ok KIND ID: exact project/service labels and exact mounts. Only the factory must come from THIS fork's
# compose file; the live postgres container legitimately keeps the compose-config path of the earlier
# postiz-cf-b2 checkout, so its config path is not checked.
inspect_ok() {
    run 30 docker inspect "$2" >"$work/info.out" 2>/dev/null || return 1
    python3 -I -c "$INSPECT_PY" "$1" "$2" "$compose_file" "$state/factory-db" "$work/info.out" "${3:-}"
}

# prove_owner [STOPPED_ID]: exactly one container of this project, service, fork and DB dir.
# Refresh also requires the same stopped container.
prove_owner() {
    local id expected_stopped_id=${1:-}
    [[ -f "$compose_file" && -f "$state/compose.env" && -d "$state/factory-db" ]] || return 1
    id=$(resolve_one cfs-factory) || return 1
    [[ -z "$expected_stopped_id" || "$id" == "$expected_stopped_id" ]] || return 1
    inspect_ok factory "$id" "$expected_stopped_id" || return 1
    factory_id=$id
}

# postiz_counts: counts from the verified cfs-postgres container, by its full ID, in a read-only session.
postiz_counts() {
    local id
    id=$(resolve_one cfs-postgres) || return 1
    inspect_ok postgres "$id" || return 1
    run 60 docker exec -e "PGOPTIONS=-c default_transaction_read_only=on" "$id" \
        env -u PGHOSTADDR -u PGSERVICE -u PGSERVICEFILE \
        psql -X -h /var/run/postgresql -p 5432 -U cfs_postiz -d cfs_postiz -qAt -v ON_ERROR_STOP=1 -c \
        'SELECT (SELECT count(*) FROM "Organization"), (SELECT count(*) FROM "Integration"), (SELECT count(*) FROM "Post")' \
        >"$work/counts.out" 2>/dev/null
}

# start_factory: up to 2 attempts, the guard asked before each one.
start_factory() {
    local attempt
    for attempt in 1 2; do
        if ! stateful_ok start 270; then
            svc="stopped: $block"
            return 1
        fi
        if ! prove_owner; then
            svc="stopped: ownership"; failed+=("ownership before restore")
            return 1
        fi
        run 270 "${compose[@]}" up -d --no-build --pull never --no-deps --wait --wait-timeout 240 cfs-factory \
            >/dev/null 2>&1
        local rc=$?
        phase "start#$attempt" "$rc"
        if (( rc == 0 )); then
            svc="running"
            (( attempt == 1 )) || svc="running (second attempt)"
            prove_owner || failed+=("ownership after restore")
            return 0
        fi
        svc="stopped: start failed"
        sleep 5
    done
    return 1
}

retention_reason() {
    local reason
    reason=$(<"$work/retention.out")
    case "$reason" in
        'retained history: unsupported snapshot records'|'retained history: no confirmed history'|\
        'retained history: stale capture'|'retained history: confirmed history missing'|\
        'retained history: current database changed'|'retained history: current SQLite sidecar'|\
        'retained history: invalid staged database'|'retained history: staged SQLite sidecar'|\
        'retained history: manual refresh requires a separate diagnostic database'|\
        'retained history: SQLite busy'|'retained history: SQLite check failed'|\
        'retained history: invalid capture or unreadable input') printf '%s' "$reason" ;;
        *) printf '%s' 'retained history check failed' ;;
    esac
}

refresh_reason() {
    local reason
    reason=$(<"$work/refresh-error.out")
    case "$reason" in
        'Shabbat window'|'Shabbat window unknown'|'missing or unreadable snapshot'|'empty snapshot'|\
        'database overlaps snapshot'|'another refresh holds the lock'|'current database changed'|\
        'current SQLite sidecar'|'current database failed send checks'|'invalid staged database'|\
        'staged SQLite sidecar'|'staged database copy failed'|'snapshot import failed'|\
        'missing applied import summary'|'no entries or published history'|'import reported warnings'|\
        'unexpected import skip reason'|'retained history check failed'|'cannot count current published posts'|\
        'fewer published posts'|'staged database failed send checks'|'database replacement failed') printf '%s' "$reason" ;;
        *) printf '%s' 'refresh operation failed' ;;
    esac
}

# Match shadow_yh_refresh.sh: check the physical directory and, for a DB symlink, its target too.
refresh_has_sidecar() {
    local dir path suffix target
    dir=$(cd -- "${db%/*}" 2>/dev/null && pwd -P 2>/dev/null) || return 0
    local paths=("$dir/${db##*/}")
    if [[ -L "${paths[0]}" ]]; then
        target=$(realpath -e -- "${paths[0]}" 2>/dev/null) || return 0
        paths+=("$target")
    fi
    for path in "${paths[@]}"; do
        for suffix in -wal -shm -journal; do
            [[ -e "$path$suffix" || -L "$path$suffix" ]] && return 0
        done
    done
    return 1
}

refresh_phases() {
    local name rc line stopped_id prior_inode prior_identity installed_inode
    local poll_deadline poll_left poll_delay polls=0
    local -r poll_window=90 poll_interval=5 retry_budget=390
    local prepared=() retention=(--check-manual "$db")
    if ! prove_owner; then
        failed+=("ownership (container is not the shadow one)")
        return
    fi
    if [[ "$source_dir" == "$legacy_dir" ]]; then
        if ! factory_db_paired; then
            failed+=("match refused: CFS_YH_FACTORY_DB is not cf_db of the handoff configuration")
            return
        fi
        prepared=("$work/staged.sqlite3" "$work/import.out")
        retention=(--check "$snap/slots.json" "$db" "${prepared[0]}")
        # Both sets of reads and the staged import share the previous 120-second capture window.
        if ! run 120 env PYTHONPATH=src .venv/bin/python -m content_factory.cli --tenants-root tenants \
                --db "${prepared[0]}" shadow capture-yourhelp "$snap" >"${prepared[1]}" 2>"$work/capture.out"; then
            line=$(<"$work/capture.out")
            case "$line" in
                'Error: snapshot slots.json'|'Error: snapshot slots-state.json'|'Error: snapshot posted.jsonl')
                    failed+=("${line#Error: }") ;;
                'Error: unstable YourHelp snapshot'|'Error: YourHelp capture timed out')
                    failed+=("${line#Error: }") ;;
                *) failed+=("snapshot capture or import") ;;
            esac
        fi
    else
        for name in slots.json slots-state.json posted.jsonl; do
            (( ! terminated )) || break
            read_source "$name" || failed+=("snapshot $name")
        done
    fi
    phase snapshot "${#failed[@]}"
    (( ${#failed[@]} == 0 && ! terminated )) || return
    run 60 env PYTHONPATH=src .venv/bin/python -m content_factory.shadow_evidence "${retention[@]}" \
        >"$work/retention.out" 2>&1; rc=$?
    phase retention "$rc"
    if (( rc != 0 )); then failed+=("$(retention_reason)"); return; fi
    if ! stateful_ok stop 90 $((deadline - SECONDS)); then
        if [[ "$block_kind" == window ]]; then skipped=1; else failed+=("stop blocked: $block"); fi
        return
    fi
    if ! prove_owner; then failed+=("ownership before stop"); return; fi
    stopped_id=$factory_id
    # The refresh swaps the DB file: the factory must not hold it open (docs/importers.md, "Shadow").
    stopped=1
    svc="stopped by this run"
    run 90 "${compose[@]}" stop cfs-factory >/dev/null 2>&1; rc=$?
    phase stop "$rc"
    if (( rc != 0 )); then failed+=("stop cfs-factory"); return; fi
    (( ! terminated )) || return
    if ! stateful_ok refresh 300; then failed+=("refresh blocked: $block"); return; fi
    if ! prove_owner "$stopped_id"; then failed+=("refresh blocked: stopped ownership"); return; fi
    if [[ -e "$db" || -L "$db" ]]; then
        prior_identity=$(stat -Lc '%d:%i|%s|%y|%z' -- "$db" 2>/dev/null) || {
            failed+=("refresh: cannot identify current database"); return;
        }
        prior_inode=${prior_identity%%|*}
    else
        prior_identity=missing
        prior_inode=none
    fi
    run 300 env CFS_YH_EXPECTED_DB_IDENTITY="$prior_identity" bash scripts/shadow_yh_refresh.sh \
        "$snap" "$db" "${prepared[@]}" >"$work/refresh.out" 2>"$work/refresh-error.out"; rc=$?
    phase refresh "$rc"
    if (( rc == 75 && ${#prepared[@]} && ! terminated )) && [[ $(refresh_reason) == 'current SQLite sidecar' ]]; then
        echo "refresh recovery: current SQLite sidecar"
        if ! stateful_ok refresh "$((poll_window + retry_budget))"; then failed+=("refresh recovery blocked: $block"); return; fi
        if ! prove_owner "$stopped_id"; then failed+=("refresh recovery blocked: stopped ownership"); return; fi
        poll_deadline=$((SECONDS + poll_window))
        while refresh_has_sidecar; do
            poll_left=$((poll_deadline - SECONDS))
            if (( polls >= poll_window / poll_interval || poll_left <= 0 )); then
                failed+=("refresh: current SQLite sidecar (exit 75), still present after waiting up to $poll_window s")
                return
            fi
            poll_delay=$((poll_left < poll_interval ? poll_left : poll_interval))
            run "$((poll_delay + 1))" sleep "$poll_delay" >/dev/null 2>&1 || { failed+=("refresh recovery interrupted"); return; }
            (( ++polls ))
        done
        if ! stateful_ok refresh "$retry_budget"; then failed+=("refresh recovery blocked: $block"); return; fi
        if ! prove_owner "$stopped_id"; then failed+=("refresh recovery blocked: stopped ownership"); return; fi
        # The refresh lock protects the identity comparison and repeats retention on the staged copy.
        run 300 env CFS_YH_EXPECTED_DB_IDENTITY="$prior_identity" bash scripts/shadow_yh_refresh.sh \
            "$snap" "$db" "${prepared[@]}" >"$work/refresh.out" 2>"$work/refresh-error.out"; rc=$?
        phase refresh-retry "$rc"
    fi
    if (( rc != 0 )); then
        failed+=("refresh: $(refresh_reason) (exit $rc)")
        return
    fi
    installed_inode=$(db_sig)
    if [[ "$installed_inode" == none || "$installed_inode" == "$prior_inode" ]]; then
        failed+=("refresh: database was not replaced")
    fi
}

refresh_phases
if (( skipped || terminated || ${#failed[@]} )); then drop_snapshot; fi
if (( stopped )); then
    recovering=1
    start_factory || failed+=("start cfs-factory")
    recovering=0
fi

if (( ! skipped && ! terminated )); then
    counts=""
    if ! stateful_ok counts 90; then
        failed+=("postiz counts blocked: $block")
    elif ! prove_owner; then
        failed+=("ownership before postiz counts")
    elif ! postiz_counts; then
        failed+=("postgres ownership or counts")
    else
        counts=$(tr -d '[:space:]' <"$work/counts.out")
    fi
    run 120 env PYTHONPATH=src .venv/bin/python scripts/shadow_yh_verify.py --db "$db" --postiz-counts "$counts" \
        >"$work/verify.out" 2>&1
    vrc=$?
    # Only a fixed name, the check index and the status leave the verify output; its text never does.
    while IFS= read -r line; do
        [[ "$line" =~ ^(PASS|FAIL|SKIP)[[:space:]]([0-9]+)([^0-9]|$) ]] && echo "verify check ${BASH_REMATCH[2]} ${BASH_REMATCH[1]}"
    done <"$work/verify.out"
    phase verify "$vrc"
    (( vrc == 0 )) || failed+=("verify")
fi
if (( ! skipped && ! terminated && ${#failed[@]} == 0 )); then
    re='total=([0-9]+) published=([0-9]+) planned=([0-9]+)'
    line=$(grep -E -m1 "$re" "$work/refresh.out" || true)
    # Only the three counters are printed, never the surrounding text.
    if [[ "$line" =~ $re ]]; then
        echo "total=${BASH_REMATCH[1]} published=${BASH_REMATCH[2]} planned=${BASH_REMATCH[3]}"
    fi
    if [[ "$source_dir" != "$legacy_dir" ]]; then
        echo "skip: match requires the authoritative YourHelp source"
    elif ! stateful_ok match 120; then
        failed+=("match blocked: $block")
    else
        run 120 env PYTHONPATH=src .venv/bin/python -m content_factory.cli --tenants-root tenants --db "$db" \
            shadow match --tenant yourhelp --recent --source "$snap/slots.json" \
            ${factory_db:+--factory-db "$factory_db"} >"$work/match.out" 2>&1
        rc=$?
        mapfile -t match_lines <"$work/match.out"
        re='^factory database sidecars before=[a-z,-]+ after=[a-z,-]+$'
        if [[ -n "$factory_db" && "${match_lines[0]-}" =~ $re ]]; then
            echo "${match_lines[0]}"
            match_lines=("${match_lines[@]:1}")
        fi
        re='^match day=([0-9]{4}-[0-9]{2}-[0-9]{2}) matched=(true|false) streak=([0-9]+) mismatches=([0-9]+)$'
        if (( rc != 0 )); then
            failed+=("match (exit $rc)")
        else
            for line in "${match_lines[@]}"; do
                [[ "$line" =~ $re ]] || { failed+=("match summary"); break; }
            done
            if (( ${#match_lines[@]} != 3 )); then failed+=("match summary"); fi
            if (( ${#failed[@]} == 0 )); then printf '%s\n' "${match_lines[@]}"; fi
        fi
    fi
fi
drop_snapshot
(( ! terminated )) || failed+=("terminated by signal")

if (( skipped && ${#failed[@]} == 0 )); then
    echo "skip: $block, nothing touched"
    exit 0
fi

if (( ${#failed[@]} )); then
    db_after=$(db_sig)   # the identity now, not the one taken after the refresh
    if [[ "$db_after" == "$db_before" ]]; then
        db_text="DB unchanged (the old one is in place)"
    else
        db_text="DB replaced: the new one is in place, the old one is not kept"
    fi
    [[ "$db_after" != none ]] || db_text="DB missing"
    summary="Shadow YourHelp: refresh $(date -u '+%d.%m %H:%M') UTC failed: ${failed[*]}. $db_text. Service: $svc."
    echo "$summary" >&2
    timeout -k 5 20 python3 "$notify_py" content-factory "$summary" >/dev/null 2>&1 </dev/null || true
    exit 1
fi
echo "done $(date -u +%Y-%m-%dT%H:%M:%SZ) service=$svc"
