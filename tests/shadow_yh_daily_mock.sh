#!/usr/bin/env bash
# Mock test of scripts/shadow_yh_daily.sh. Fake docker, sudo, guard, refresh, verify and notify in a temp tree:
# no Docker, no network, no real service, no real snapshot. Usage: bash tests/shadow_yh_daily_mock.sh
set -uo pipefail
here=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
fails=0
checks=0

ok() {  # ok NAME COMMAND...
    local name=$1
    shift
    checks=$((checks + 1))
    if "$@"; then echo "ok   $name"; else echo "FAIL $name"; fails=$((fails + 1)); [[ -z "${T:-}" ]] || sed 's/^/     | /' "$T/log" | tail -n 12; fi
}
has() { grep -qF -- "$2" "$1"; }
lacks() { ! grep -qF -- "$2" "$1" 2>/dev/null; }
order() { # order FILE FIRST SECOND: first line matching FIRST comes before the first matching SECOND
    local a b
    a=$(grep -n -m1 -F -- "$2" "$1" | cut -d: -f1)
    b=$(grep -n -m1 -F -- "$3" "$1" | cut -d: -f1)
    [[ -n "$a" && -n "$b" ]] && (( a < b ))
}

IDF=$(printf 'a%.0s' $(seq 64)); IDP=$(printf 'b%.0s' $(seq 64))
# insp FILE ID SERVICE CONFIG MOUNTS_JSON: a fake `docker inspect` answer (JSON array of one container).
insp() {
    printf '[{"Id":"%s","Config":{"Labels":{"com.docker.compose.project":"postiz-cf-shadow","com.docker.compose.service":"%s","com.docker.compose.project.config_files":"%s"}},"Mounts":[%s],"State":{"Running":false}}]\n' \
        "$2" "$3" "$4" "$5" >"$1"
}
bind() { printf '{"Type":"bind","Source":"%s","Destination":"%s"}' "$1" "$2"; }
vol() { printf '{"Type":"volume","Name":"%s","Destination":"%s"}' "$1" "$2"; }

setup() {
    T=$(mktemp -d "${TMPDIR:-/tmp}/cfs-daily-test.XXXXXX"); T=$(cd -- "$T" && pwd -P)
    CTL=$T/ctl; RT=$(mktemp -d /dev/shm/cfs-daily-rt.XXXXXX)
    mkdir -p "$CTL" "$T/bin" "$T/state/factory-db" "$T/fork/deploy" "$T/src" "$T/repo/scripts" "$T/repo/.venv/bin" \
        "$T/home/www/server-root/scripts/lib" "$T/home/www/server-root/scripts/steward"
    cp "$here/scripts/shadow_yh_daily.sh" "$T/repo/scripts/"
    : >"$T/state/compose.env"; : >"$T/fork/deploy/compose.shadow.yml"; echo old >"$T/state/factory-db/shadow.sqlite3"
    for f in slots.json slots-state.json posted.jsonl; do echo '{"u":"https://user:sekret-pass@evil.example/p"}' >"$T/src/$f"; done
    echo clear >"$CTL/guard"; echo 0 >"$CTL/verify_rc"; echo '1|0|0' >"$CTL/counts"
    insp "$CTL/inspect.out" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind "$T/state/factory-db" /var/lib/cfs-factory)"
    echo "$IDF" >"$CTL/ps.out"
    # the live postgres keeps the compose-config path of the earlier postiz-cf-b2 checkout: it must still pass
    mkdir -p "$T/old-b2/deploy"; : >"$T/old-b2/deploy/compose.shadow.yml"
    insp "$CTL/inspect_pg.out" "$IDP" cfs-postgres "$T/old-b2/deploy/compose.shadow.yml" "$(vol postiz-cf-shadow_cfs-postgres-data /var/lib/postgresql/data)"
    echo "$IDP" >"$CTL/ps_pg.out"
    printf 'PASS 1 sends: n=0\nPASS 4 postiz: 1|0|0\nFAIL 2 https://user:sekret-pass@evil.example CAPTION-SECRET\nTraceback sekret-pass\n' >"$CTL/verify.out"
    cat >"$T/home/www/server-root/scripts/lib/shabbat.py" <<'PY'
import os, pathlib, sys
c = pathlib.Path(os.environ["CTL"]); args = sys.argv[1:]
with open(c / "guard.log", "a") as f: f.write(" ".join(args) + "\n")
mode = (c / "guard").read_text().strip()
n = len((c / "guard.log").read_text().splitlines())
if (c / "guard_sleep_at").exists() and (c / "guard_sleep_at").read_text().strip() == str(n):
    import time; time.sleep(2)
if (c / "started").exists() and (c / "guard_after_start").exists(): mode = (c / "guard_after_start").read_text().strip()
if (c / "stopped").exists() and (c / "guard_after_stop").exists(): mode = (c / "guard_after_stop").read_text().strip()
if mode == "window": sys.exit(0)
if mode == "unknown": print("boom", file=sys.stderr); sys.exit(2)
if mode == "lookahead_window" and "--at" in args: sys.exit(0)
if mode == "now_window" and "--at" not in args: sys.exit(0)
sys.exit(1)
PY
    cat >"$T/home/www/server-root/scripts/steward/notify.py" <<'PY'
import os, sys
open(os.environ["CTL"] + "/notify.out", "a").write(sys.argv[2] + "\n")
PY
    cat >"$T/bin/sudo" <<'SH'
#!/usr/bin/env bash
[[ "$1" == -n ]] && shift
echo "$*" >>"$CTL/sudo.log"
if [[ -f "$CTL/read_sleep" && "$*" == *"$(cat "$CTL/read_sleep")"* ]]; then touch "$CTL/read_started"; sleep 3; fi
[[ "$*" == *"$CTL_FAIL_READ"* && -n "${CTL_FAIL_READ:-}" ]] && exit 1
legacy=/root/compute/yourhelp-autopost
src=${CTL%/ctl}/src
exec "${@//"$legacy"/$src}"
SH
    cat >"$T/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "$* | ORPH=${COMPOSE_REMOVE_ORPHANS-unset} PROJ=${COMPOSE_PROJECT_NAME-unset}" >>"$CTL/docker.log"
case "$1" in
    ps) if [[ "$*" == *service=cfs-postgres* ]]; then cat "$CTL/ps_pg.out"; else cat "$CTL/ps.out"; fi; exit 0 ;;
    inspect) if [[ "$2" == bbbbbbbb* ]]; then cat "$CTL/inspect_pg.out"
             elif [[ -f "$CTL/started" && -f "$CTL/inspect_after_start" ]]; then cat "$CTL/inspect_after_start"
             elif [[ -f "$CTL/stopped" && -f "$CTL/inspect_after_stop" ]]; then cat "$CTL/inspect_after_stop"
             else cat "$CTL/inspect.out"; fi; exit 0 ;;
esac
verb=""
for a in "$@"; do case $a in stop | up | exec) verb=$a; break ;; esac; done
case $verb in
    stop) touch "$CTL/stopped" ;;
    up) n=$(cat "$CTL/up_fail" 2>/dev/null || echo 0)
        if (( n > 0 )); then echo $((n - 1)) >"$CTL/up_fail"; exit 1; fi
        rm -f "$CTL/stopped"; touch "$CTL/started" ;;
    exec) cat "$CTL/counts" ;;
esac
SH
    cat >"$T/repo/scripts/shadow_yh_refresh.sh" <<'SH'
#!/usr/bin/env bash
[[ -s "${3:-}" && -s "${4:-}" ]] || exit 1
echo "$1" >"$CTL/snapdir"; stat -f -c %T "$1" >"$CTL/snapfs"; stat -c %a "$1" >"$CTL/snapmode"; ls "$1" >"$CTL/snapfiles"
touch "$CTL/refresh_started"
[[ -f "$CTL/refresh_sleep" ]] && sleep 30
if [[ -f "$CTL/refresh_fail" ]]; then
    echo "Unexpected skip reason: caption CAPTION-SECRET https://user:sekret-pass@evil.example/x"
    printf '%s\n' 'current SQLite sidecar' 'ValueError: PRIVATE-FILENAME https://user:sekret-pass@evil.example' >&2
    exit 1
fi
echo "import yourhelp: total=10 published=4 planned=6 caption CAPTION-SECRET"
echo new >"$2.tmp" && mv -fT "$2.tmp" "$2"
SH
    cat >"$T/repo/.venv/bin/python" <<'SH'
#!/usr/bin/env bash
if [[ "$1" == -m && "$2" == content_factory.shadow_evidence && "$3" == --check ]]; then
    echo "retained history check" >>"$CTL/docker.log"
    if [[ -f "$CTL/retention_fail" ]]; then
        printf '%s\n' 'retained history: confirmed history missing' 'PRIVATE-FILENAME CAPTION-SECRET' >&2
        exit 1
    fi
    exit 0
fi
if [[ "$1" == -m && "$2" == content_factory.cli ]]; then
    if [[ " $* " == *" capture-yourhelp "* ]]; then
        snap=${!#}
        while [[ "$1" != --db ]]; do shift; done
        for pass in 1 2; do
            for name in slots.json slots-state.json posted.jsonl; do
                sudo -n cat -- "/root/compute/yourhelp-autopost/$name" >"$snap/$name" || {
                    echo "Error: snapshot $name" >&2
                    exit 1
                }
            done
        done
        echo staged >"$2"
        echo "applied importer=yourhelp tenant=yourhelp total=10 published=4 planned=6 skipped=0"
        exit 0
    fi
    [[ " $* " == *" --recent "* ]] || exit 1
    echo "$*" >>"$CTL/cli.log"
    [[ " $* " != *" --factory-db "* ]] || echo "factory database sidecars before=none after=-wal,-shm" >&2
    printf 'match day=2026-12-10 matched=true streak=1 mismatches=0\nmatch day=2026-12-11 matched=true streak=2 mismatches=0\nmatch day=2026-12-12 matched=true streak=3 mismatches=0\n'
    exit 0
fi
[[ -f "$CTL/verify_rmdb" ]] && rm -f "$3"
cat "$CTL/verify.out"
exit "$(cat "$CTL/verify_rc")"
SH
    chmod +x "$T/bin/"* "$T/repo/.venv/bin/python"
    : >"$CTL/docker.log"
}
teardown() { rm -rf -- "$T" "$RT"; }

envrun() {  # envrun ARGS...: the daily script with the fake environment
    env HOME="$T/home" PATH="$T/bin:$PATH" CTL="$CTL" XDG_RUNTIME_DIR="$RT" CFS_YH_SOURCE= \
        CTL_FAIL_READ="${CTL_FAIL_READ:-}" "$@"
}
daily() { envrun bash "$T/repo/scripts/shadow_yh_daily.sh" "$T/state" "$T/fork" >"$T/log" 2>&1; }

echo "== 1 happy path, with hostile inherited Compose env"
setup
COMPOSE_REMOVE_ORPHANS=true COMPOSE_PROJECT_NAME=evil daily; rc=$?
ok "exit 0" test "$rc" = 0
ok "retained history checked before stop" order "$CTL/docker.log" "retained history check" " stop "
ok "stop before up" order "$CTL/docker.log" " stop " " up "
ok "up runs with COMPOSE_REMOVE_ORPHANS=false and no inherited project" bash -c "grep ' up ' '$CTL/docker.log' | grep -q 'ORPH=false PROJ=unset'"
ok "snapshot dir is on tmpfs" test "$(cat "$CTL/snapfs")" = tmpfs
ok "snapshot dir is under the runtime dir" bash -c "[[ \"\$(cat '$CTL/snapdir')\" == '$RT'/cfs-yh-daily.* ]]"
ok "snapshot dir mode 700" test "$(cat "$CTL/snapmode")" = 700
ok "refresh saw the 3 files" test "$(wc -l <"$CTL/snapfiles")" = 3
ok "two whole source reads" test "$(wc -l <"$CTL/sudo.log")" = 6
ok "runtime dir empty after the run" bash -c "[[ -z \"\$(ls -A '$RT')\" ]]"
ok "nothing named .snapshot on disk" bash -c "[[ -z \"\$(find '$T/state' -name '.snapshot*')\" ]]"
ok "counters printed" has "$T/log" "total=10 published=4 planned=6"
ok "text around the counters not printed" lacks "$T/log" CAPTION-SECRET
ok "verify lines reduced to check index and status" bash -c "grep -q '^verify check 4 PASS\$' '$T/log' && grep -q '^verify check 2 FAIL\$' '$T/log'"
ok "match runs after verify" order "$T/log" "phase verify rc=0" "match day="
ok "verify text, source payload and traceback never printed" bash -c "! grep -qE 'Traceback|sekret|CAPTION|evil|postiz: ' '$T/log'"
ok "DB replaced" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = new
teardown

echo "== rejected retained history leaves the factory running"
setup; touch "$CTL/retention_fail"
daily; rc=$?
ok "retention rejection exits 1" test "$rc" = 1
ok "retention rejection never stops the factory" lacks "$CTL/docker.log" " stop "
ok "retention rejection keeps the old DB" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = old
ok "unrecognized retention output gets a fixed reason" has "$T/log" "retained history check failed"
for secret in PRIVATE-FILENAME CAPTION-SECRET; do
    ok "retention log lacks $secret" lacks "$T/log" "$secret"
    ok "retention digest lacks $secret" lacks "$CTL/notify.out" "$secret"
done
teardown

echo "== 2 refresh fails with secret-like userinfo in its output"
setup; touch "$CTL/refresh_fail"
daily; rc=$?
ok "exit 1" test "$rc" = 1
for secret in sekret-pass evil.example CAPTION-SECRET PRIVATE-FILENAME; do
    ok "log lacks $secret" lacks "$T/log" "$secret"
    ok "digest lacks $secret" lacks "$CTL/notify.out" "$secret"
done
ok "unrecognized refresh output gets a fixed reason" has "$T/log" "refresh: refresh operation failed (exit 1)"
ok "output resembling a reason cannot trigger recovery" lacks "$T/log" "refresh recovery"
ok "summary says old DB unchanged" has "$T/log" "DB unchanged (the old one is in place)"
ok "factory started again after the failed refresh" order "$CTL/docker.log" " stop " " up "
ok "service reported running" has "$T/log" "Service: running"
ok "DB is the old one" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = old
ok "runtime dir empty" bash -c "[[ -z \"\$(ls -A '$RT')\" ]]"
teardown

echo "== 3 TERM during the refresh"
setup; touch "$CTL/refresh_sleep"
env HOME="$T/home" PATH="$T/bin:$PATH" CTL="$CTL" XDG_RUNTIME_DIR="$RT" CFS_YH_SOURCE= \
    bash "$T/repo/scripts/shadow_yh_daily.sh" "$T/state" "$T/fork" >"$T/log" 2>&1 &
pid=$!
for _ in $(seq 100); do [[ -f "$CTL/refresh_started" ]] && break; sleep 0.1; done
start=$SECONDS; kill -TERM "$pid"; wait "$pid"; rc=$?
ok "exit 1" test "$rc" = 1
ok "stopped within 15 s, not after the 30 s sleep" test $((SECONDS - start)) -lt 15
ok "factory started after TERM" order "$CTL/docker.log" " stop " " up "
ok "log names the signal" has "$T/log" "terminated by signal"
ok "no Compose exec after TERM" lacks "$CTL/docker.log" " exec "
ok "old DB kept" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = old
ok "runtime dir empty" bash -c "[[ -z \"\$(ls -A '$RT')\" ]]"
teardown

echo "== 4 start fails once, then works"
setup; echo 1 >"$CTL/up_fail"
daily; rc=$?
ok "exit 0" test "$rc" = 0
ok "two up calls" test "$(grep -c ' up ' "$CTL/docker.log")" = 2
ok "second attempt reported" has "$T/log" "running (second attempt)"
teardown

echo "== 5 start fails twice"
setup; echo 5 >"$CTL/up_fail"
daily; rc=$?
ok "exit 1" test "$rc" = 1
ok "exactly two up calls" test "$(grep -c ' up ' "$CTL/docker.log")" = 2
ok "reported as stopped" has "$T/log" "Service: stopped: start failed"
ok "the refresh itself went through: DB replaced is reported, not the old one" has "$T/log" "DB replaced"
teardown

echo "== 6 Shabbat window begins after the stop: no refresh, no restart"
setup; echo window >"$CTL/guard_after_stop"
daily; rc=$?
ok "exit 1" test "$rc" = 1
ok "refresh did not run" test ! -f "$CTL/refresh_started"
ok "up was not called" lacks "$CTL/docker.log" " up "
ok "service reported stopped by the window" has "$T/log" "Service: stopped: Shabbat window"
ok "DB unchanged" has "$T/log" "DB unchanged"
teardown

echo "== 7 guard: window now, window inside the budget, unknown"
setup; echo window >"$CTL/guard"; daily; rc=$?
ok "window: exit 0" test "$rc" = 0
ok "window: skip line" has "$T/log" "skip: Shabbat window"
ok "window: docker never called" test ! -s "$CTL/docker.log"
teardown
setup; echo lookahead_window >"$CTL/guard"; daily; rc=$?
ok "window inside the budget: exit 0, nothing touched" bash -c "[[ $rc == 0 && ! -s '$CTL/docker.log' ]]"
ok "guard asked with --at" has "$CTL/guard.log" "--at"
teardown
setup; echo unknown >"$CTL/guard"; daily; rc=$?
ok "unknown: exit 1, nothing touched" bash -c "[[ $rc == 1 && ! -s '$CTL/docker.log' ]]"
teardown

echo "== 8 container is not provably the shadow one"
setup; insp "$CTL/inspect.out" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind /srv/other-db /srv/other-db)"
daily; rc=$?
ok "exit 1" test "$rc" = 1
ok "no stop, no up" bash -c "! grep -qE ' (stop|up) ' '$CTL/docker.log'"
ok "ownership reported" has "$T/log" "ownership"
teardown
setup; printf '%s\n%s\n' "$IDF" "$IDP" >"$CTL/ps.out"; daily; rc=$?
ok "two containers: exit 1, no stop" bash -c "[[ $rc == 1 ]] && ! grep -qE ' (stop|up) ' '$CTL/docker.log'"
teardown

setup; insp "$CTL/inspect.out" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind "$T/state/factory-db" /other)"
daily; rc=$?
ok "wrong mount destination: exit 1, no stop, up, exec" bash -c "[[ $rc == 1 ]] && ! grep -qE ' (stop|up|exec) ' '$CTL/docker.log'"
teardown
setup; insp "$CTL/inspect_after_stop" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind /srv/x /var/lib/cfs-factory)"
daily; rc=$?
ok "ownership lost after stop: exit 1, no up, no exec" bash -c "[[ $rc == 1 ]] && ! grep -qE ' (up|exec) ' '$CTL/docker.log'"
ok "ownership failure reported, service stays stopped" bash -c "grep -q 'ownership before restore' '$T/log' && grep -q 'Service: stopped: ownership' '$T/log'"
teardown
setup; insp "$CTL/inspect_after_start" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind /srv/x /var/lib/cfs-factory)"
daily; rc=$?
ok "ownership lost after restore: exit 1, no exec" bash -c "[[ $rc == 1 ]] && grep -q ' up ' '$CTL/docker.log' && ! grep -q ' exec ' '$CTL/docker.log'"
ok "after-restore failure reported" has "$T/log" "ownership after restore"
teardown

echo "== 8a structured inspect: semicolon in a foreign source; postgres identity"
setup; insp "$CTL/inspect.out" "$IDF" cfs-factory "$T/fork/deploy/compose.shadow.yml" "$(bind "/srv/x;$T/state/factory-db" /srv/y),$(bind /srv/z /var/lib/cfs-factory)"
daily; rc=$?
ok "semicolon in a foreign source: exit 1, no stop, up, exec" bash -c "[[ $rc == 1 ]] && ! grep -qE ' (stop|up|exec) ' '$CTL/docker.log'"
teardown
setup; daily; rc=$?
ok "good run: read-only local socket through the full postgres ID" bash -c "[[ $rc == 0 ]] && grep -q 'exec -e PGOPTIONS=-c default_transaction_read_only=on $IDP env -u PGHOSTADDR -u PGSERVICE -u PGSERVICEFILE psql -X -h /var/run/postgresql -p 5432 ' '$CTL/docker.log' && ! grep -q 'compose.*exec' '$CTL/docker.log'"
ok "postgres with the earlier b2 config path accepted" has "$T/log" "verify check 4 PASS"
teardown
for bad in "wrong volume name|$(vol other_cfs-postgres-data /var/lib/postgresql/data)" \
           "bind instead of volume|$(bind /srv/pg /var/lib/postgresql/data)" \
           "wrong destination|$(vol postiz-cf-shadow_cfs-postgres-data /elsewhere)"; do
    setup; insp "$CTL/inspect_pg.out" "$IDP" cfs-postgres "$T/old-b2/deploy/compose.shadow.yml" "${bad#*|}"
    daily; rc=$?
    ok "postgres $bad: exit 1, no exec, reported" bash -c "[[ $rc == 1 ]] && ! grep -q ' exec ' '$CTL/docker.log' && grep -q 'postgres ownership or counts' '$T/log'"
    teardown
done
setup; insp "$CTL/inspect_pg.out" "$IDP" cfs-factory "$T/old-b2/deploy/compose.shadow.yml" "$(vol postiz-cf-shadow_cfs-postgres-data /var/lib/postgresql/data)"
daily; rc=$?
ok "postgres wrong service label: exit 1, no exec" bash -c "[[ $rc == 1 ]] && ! grep -q ' exec ' '$CTL/docker.log'"
teardown
setup; printf '%s\n%s\n' "$IDP" "$IDF" >"$CTL/ps_pg.out"; daily; rc=$?
ok "two postgres containers: exit 1, no exec" bash -c "[[ $rc == 1 ]] && ! grep -q ' exec ' '$CTL/docker.log'"
teardown

echo "== 8c TERM right after an interrupted snapshot read"
setup; echo slots-state.json >"$CTL/read_sleep"
env HOME="$T/home" PATH="$T/bin:$PATH" CTL="$CTL" XDG_RUNTIME_DIR="$RT" CFS_YH_SOURCE= \
    bash "$T/repo/scripts/shadow_yh_daily.sh" "$T/state" "$T/fork" >"$T/log" 2>&1 &
pid=$!
for _ in $(seq 100); do [[ -f "$CTL/read_started" ]] && break; sleep 0.05; done
kill -TERM "$pid"; wait "$pid"; rc=$?
ok "exit 1" test "$rc" = 1
ok "first read done, interrupted read started, no read after it" bash -c "grep -q slots.json '$CTL/sudo.log' && grep -q slots-state.json '$CTL/sudo.log' && ! grep -q posted.jsonl '$CTL/sudo.log'"
ok "no stop, up, exec, refresh" bash -c "! grep -qE ' (stop|up|exec) ' '$CTL/docker.log' && [[ ! -f '$CTL/refresh_started' ]]"
ok "log names the signal" has "$T/log" "terminated by signal"
ok "runtime dir empty" bash -c "[[ -z \"\$(ls -A '$RT')\" ]]"
teardown

echo "== 8b now blocked with future clear; window after restore; TERM in the stop guard; shared tmpfs"
setup; echo now_window >"$CTL/guard"; daily; rc=$?
ok "now blocked, future clear: exit 0, nothing touched" bash -c "[[ $rc == 0 && ! -s '$CTL/docker.log' ]] && grep -q 'skip: Shabbat window' '$T/log'"
teardown
setup; echo window >"$CTL/guard_after_start"; daily; rc=$?
ok "window after restore: exit 1, no Compose exec" bash -c "[[ $rc == 1 ]] && ! grep -q ' exec ' '$CTL/docker.log' && grep -q 'postiz counts blocked' '$T/log'"
teardown
setup; echo 3 >"$CTL/guard_sleep_at"
env HOME="$T/home" PATH="$T/bin:$PATH" CTL="$CTL" XDG_RUNTIME_DIR="$RT" CFS_YH_SOURCE= \
    bash "$T/repo/scripts/shadow_yh_daily.sh" "$T/state" "$T/fork" >"$T/log" 2>&1 &
pid=$!
for _ in $(seq 100); do [[ -f "$CTL/guard.log" && $(wc -l <"$CTL/guard.log") -ge 3 ]] && break; sleep 0.05; done
kill -TERM "$pid"; wait "$pid"; rc=$?
ok "TERM in the stop guard: exit 1" test "$rc" = 1
ok "no mutation after TERM: no stop, up, exec, refresh" bash -c "! grep -qE ' (stop|up|exec) ' '$CTL/docker.log' && [[ ! -f '$CTL/refresh_started' ]]"
ok "old DB kept" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = old
teardown
setup; mkdir -m 700 "$RT/cfs-yh-daily.other-state"; echo keep >"$RT/cfs-yh-daily.other-state/f"
daily; rc=$?
ok "another state dir's runtime dir is not swept" test "$(cat "$RT/cfs-yh-daily.other-state/f" 2>/dev/null)" = keep
ok "own runtime dir gone" bash -c "[[ \$(ls -A '$RT') == cfs-yh-daily.other-state ]]"
teardown

echo "== stale private snapshot and low tmpfs space"
setup
leftover="$RT/cfs-yh-daily.$(printf %s "$T/state" | sha256sum | cut -c1-16)"
mkdir -m 700 "$leftover"
cat >"$T/bin/df" <<SH
#!/bin/bash
echo Avail
if [[ -e '$leftover' ]]; then echo 100663296; else echo 134217728; fi
SH
chmod +x "$T/bin/df"
daily; rc=$?
ok "own snapshot is removed before the space check" test "$rc" = 0
teardown

setup
cat >"$T/bin/df" <<'SH'
#!/bin/sh
printf 'Avail\n100663296\n'
SH
chmod +x "$T/bin/df"
daily; rc=$?
ok "low space after cleanup fails" test "$rc" = 1
ok "low space sends an alert before touching the service" has "$CTL/notify.out" "not enough tmpfs space"
ok "low space does not stop the factory" lacks "$CTL/docker.log" " stop "
teardown

echo "== 9 verify fails after the swap"
setup; echo 1 >"$CTL/verify_rc"
daily; rc=$?
ok "exit 1" test "$rc" = 1
ok "summary says the new DB is in place" has "$T/log" "DB replaced: the new one is in place"
ok "summary does not claim the old DB" lacks "$T/log" "the old one is in place"
teardown
setup; echo 1 >"$CTL/verify_rc"; touch "$CTL/verify_rmdb"
daily; rc=$?
ok "DB gone after verify: exit 1, summary re-read says missing" bash -c "[[ $rc == 1 ]] && grep -q 'DB missing' '$T/log' && ! grep -q 'DB replaced' '$T/log'"
teardown

echo "== 10 a source cannot be read"
setup; CTL_FAIL_READ=posted.jsonl daily; rc=$?
ok "exit 1" test "$rc" = 1
ok "factory never stopped" bash -c "! grep -qE ' (stop|up) ' '$CTL/docker.log'"
ok "service not touched" has "$T/log" "Service: not touched"
ok "failed phase named" has "$T/log" "snapshot posted.jsonl"
teardown

echo "== 11 second run while one is active, and usage"
setup
( flock -n 7; daily ) 7>>"$T/state/.daily.lock"; rc=$?
ok "locked: exit 0, nothing touched" bash -c "[[ $rc == 0 && ! -s '$CTL/docker.log' ]] && grep -q 'another run' '$T/log'"
envrun bash "$T/repo/scripts/shadow_yh_daily.sh" "$T/state" >/dev/null 2>&1; rc=$?
ok "one argument: exit 2" test "$rc" = 2
teardown

echo "== 12 the working factory database after a channel handoff"
FACTORY=/var/lib/content-factory/factory.sqlite3
setup; printf '{"cf_db":"%s","legacy_root":"/root/compute/yourhelp-autopost"}\n' "$FACTORY" >"$T/src/.tgcamp-handoff.json"
CFS_YH_FACTORY_DB=$FACTORY daily; rc=$?
ok "paired: exit 0" test "$rc" = 0
ok "paired: the match gets the database" has "$CTL/cli.log" "--factory-db $FACTORY"
ok "paired: the sidecar line is logged" has "$T/log" "factory database sidecars before=none after=-wal,-shm"
ok "paired: the match lines are printed" has "$T/log" "match day=2026-12-12"
ok "paired: one more read" test "$(wc -l <"$CTL/sudo.log")" = 7
teardown
setup; printf '{"cf_db":"/elsewhere.sqlite3","legacy_root":"/root/compute/yourhelp-autopost"}\n' >"$T/src/.tgcamp-handoff.json"
CFS_YH_FACTORY_DB=$FACTORY daily; rc=$?
ok "another path: exit 1" test "$rc" = 1
ok "another path: the fixed reason" has "$T/log" "match refused: CFS_YH_FACTORY_DB is not cf_db of the handoff configuration"
ok "another path: no match ran" test ! -e "$CTL/cli.log"
ok "another path: the factory was never stopped" lacks "$CTL/docker.log" " stop "
ok "another path: the old DB stays" test "$(cat "$T/state/factory-db/shadow.sqlite3")" = old
ok "another path: no path in the log" bash -c "! grep -qE 'elsewhere|$FACTORY' '$T/log'"
teardown
setup; printf '{"cf_db":"%s","legacy_root":"/root/compute/yourhelp-autopost"}\n' "$FACTORY" >"$T/src/pair.json"
ln -s pair.json "$T/src/.tgcamp-handoff.json"
CFS_YH_FACTORY_DB=$FACTORY daily; rc=$?
ok "symlinked configuration: exit 1, no match" bash -c "[[ $rc == 1 && ! -e '$CTL/cli.log' ]]"
ok "symlinked configuration: the factory was never stopped" lacks "$CTL/docker.log" " stop "
teardown
setup
CFS_YH_FACTORY_DB=$FACTORY daily; rc=$?
ok "no handoff configuration: exit 1, no match" bash -c "[[ $rc == 1 && ! -e '$CTL/cli.log' ]]"
teardown
setup
daily
ok "unset: the match command is the old one" lacks "$CTL/cli.log" "--factory-db"
teardown

echo "== $((checks - fails))/$checks passed"
exit $(( fails > 0 ))
