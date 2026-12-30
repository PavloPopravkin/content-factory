#!/usr/bin/env bash
# verify-content-factory: one pass over the factory as it stands today (no production install yet).
#   run.sh [all|tests|stand|fork|neighbors|matrix] ...   default: all (matrix is never part of all)
# Run from the root of a content-factory git worktree on S2. Tests and Chromium go to S3 through ~/bin/s3
# (S2 host runs neither). Prints "OK|FAIL|INCOMPLETE <scenario>: <check>" lines.
# Exit 0 = green, 1 = a FAIL, 3 = INCOMPLETE only (S3 busy or on air, playwright missing): not green.
# Evidence: .cf/verify/<UTC stamp>/ (pytest tail, stand log, screens 1700 and 390). Nothing here touches
# production: Postiz prod gets one GET of its root, the stand is invented data on 127.0.0.1 of S3.
set -uo pipefail
root=$(git rev-parse --show-toplevel 2>/dev/null) || { echo "INCOMPLETE run: not inside a git worktree"; exit 3; }
cd "$root" || exit 3
[ -f src/content_factory/cli.py ] || { echo "INCOMPLETE run: $root is not content-factory"; exit 3; }
fork_stand=$HOME/www/.worktrees/postiz-cf-stand-v2.26.0  # the branch the live stand runs (cf-stand-v2.26.0)
if [ -n "${CF_FORK:-}" ]; then fork=$CF_FORK; elif [ -d "$fork_stand" ]; then fork=$fork_stand; else fork=$HOME/www/postiz-cf; fi
postiz_url=${CF_PROD_POSTIZ:-http://127.0.0.1:4007/}
stamp=$(date -u +%Y%m%dT%H%M%SZ)
out=.cf/verify/$stamp
mkdir -p "$out"
unset S3_DRY  # a dry ~/bin/s3 exits 0 without running anything
modes=("$@"); [ ${#modes[@]} -eq 0 ] && modes=(all)
for m in "${modes[@]}"; do
  case $m in all|tests|stand|fork|neighbors|matrix) ;; *) echo "INCOMPLETE run: unknown mode '$m' (all|tests|stand|fork|neighbors|matrix)"; exit 2;; esac
done
fail=0 incomplete=0
ok()  { echo "OK $1"; }
bad() { echo "FAIL $1"; fail=1; }
inc() { echo "INCOMPLETE $1"; incomplete=1; }
want() { local m; for m in "${modes[@]}"; do { [ "$m" = all ] && [ "$1" != matrix ]; } || [ "$m" = "$1" ] && return 0; done; return 1; }

s3run() {  # s3run <log> <script>; returns the remote exit code, 74/75 = S3 not available
  local log=$1 script=$2
  shift 2
  timeout 1500 "$HOME/bin/s3" "$@" bash -c "$script" </dev/null >"$log" 2>&1
}

if want tests; then
  bash .claude/skills/content-factory-merge-platform/release-gate-short.sh pytest-cached >"$out/pytest.log" 2>&1
  rc=$?
  # The final pytest line can include two-word counters such as "36 subtests passed".
  summary=$(grep -E '^(=+ )?[0-9]+ (subtests? )?[a-z]+(, [0-9]+ (subtests? )?[a-z]+)* in [0-9.]+s' "$out/pytest.log" | tail -1)
  cached=$(grep -E '^hq-once: content-factory/full is already green on tree [0-9a-f]{12}, ' "$out/pytest.log" | tail -1)
  case $rc in
    0) if grep -Fq 'hq-once: the tree changed during the run' "$out/pytest.log"; then inc "tests: the source tree changed during pytest, see $out/pytest.log"
       elif [[ -n "$cached" ]]; then ok "tests: reused the passing full suite ($cached)"
       elif [[ $summary =~ (^|[=,]\ |^=+\ )[1-9][0-9]*\ passed(,|\ in\ ) ]] && ! [[ $summary =~ [0-9]+\ (subtests?\ )?(failed|errors?)([ ,]|$) ]] && grep -q '^PYTEST-ONLY rc=0 ' "$out/pytest.log"; then ok "tests: pytest on S3 green ($summary)"
       else inc "tests: exit 0 but no passing pytest summary, see $out/pytest.log"; fi;;
    74|75) inc "tests: S3 not available (exit $rc), see $out/pytest.log";;
    97) inc "tests: venv or pip install failed on S3, see $out/pytest.log";;
    *) bad "tests: pytest on S3 exit $rc ($summary), see $out/pytest.log"; grep -E "^(FAILED|ERROR) " "$out/pytest.log" | head -20;;
  esac
fi

if want stand; then
  s3run "$out/stand.log" '
    set -u; mkdir -p .cf; rm -rf .cf/verify-screens
    test -x .venv/bin/python || python3 -m venv .venv || exit 97
    .venv/bin/python -c "import content_factory, fastapi, uvicorn, jinja2" 2>/dev/null || .venv/bin/pip install -q -e ".[dev]" >/dev/null 2>&1 || exit 97
    port=$(python3 -c "import socket;s=socket.socket();s.bind((\"127.0.0.1\",0));print(s.getsockname()[1])")
    PYTHONPATH=src .venv/bin/python scripts/admin_devstand.py --db .cf/verify-stand.sqlite3 --fresh --port "$port" >.cf/verify-stand.log 2>&1 &
    pid=$!; trap "kill $pid 2>/dev/null; wait $pid 2>/dev/null" EXIT
    code=000; for i in $(seq 60); do code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:$port/cf/plan" || true); [ "$code" != 000 ] && break; sleep 0.5; done
    echo "stand: guest GET /cf/plan -> $code (401 expected)"; [ "$code" = 401 ] || { cat .cf/verify-stand.log; exit 1; }
    [ -d .cf/pw/node_modules/playwright ] || npm install --prefix .cf/pw --offline --ignore-scripts --no-audit --no-fund --no-save playwright@1.61.1 >/dev/null 2>&1 || exit 97
    NODE_PATH=$PWD/.cf/pw/node_modules PLAYWRIGHT_BROWSERS_PATH=/home/work/.cache/ms-playwright PLAYWRIGHT_SKIP_BROWSER_GC=1 \
      node scripts/shoot_admin.cjs "http://127.0.0.1:$port" .cf/verify-screens'
  rc=$?
  case $rc in
    0) rm -rf .cf/verify-screens
       if ! "$HOME/bin/s3" --pull .cf/verify-screens </dev/null >>"$out/stand.log" 2>&1; then
         inc "stand: shoot exit 0, screens not copied back from S3, see $out/stand.log"
       else
         rm -rf "$out/screens" && mv .cf/verify-screens "$out/screens"
         n=$(ls "$out/screens" 2>/dev/null | grep -c '\.png$')
         if [ "$n" -ge 30 ]; then ok "stand: admin screens through the Postiz SSO path, $n shots at 1700 and 390 in $out/screens"
         else bad "stand: shoot exit 0 but only $n screens came back"; fi
       fi;;
    74|75) inc "stand: S3 not available (exit $rc), see $out/stand.log";;
    97) inc "stand: venv or playwright install failed on S3, see $out/stand.log";;
    *) bad "stand: exit $rc, see $out/stand.log"; tail -15 "$out/stand.log";;
  esac
fi

if want fork; then
  if [ -x "$fork/scripts/behavior-matrix.sh" ] || [ -f "$fork/scripts/behavior-matrix.sh" ]; then
    (cd "$fork" && timeout 300 bash scripts/behavior-matrix.sh --only BM00) >"$out/fork.log" 2>&1
    rc=$?
    if [ $rc -eq 0 ]; then ok "fork: postiz-cf BM00 static checks PASS ($(git -C "$fork" rev-parse --short HEAD) on $(git -C "$fork" branch --show-current)); live BM01-BM15: mode matrix"
    else bad "fork: behavior-matrix BM00 exit $rc, see $out/fork.log"; tail -8 "$out/fork.log"; fi
  else inc "fork: $fork/scripts/behavior-matrix.sh not found"; fi
fi

if want matrix; then  # the release gate on the live stand: slow, changes stand state, run alone and serially
  if [ -z "$(docker ps -q --filter label=com.docker.compose.project=postiz-cf-test --filter health=healthy)" ]; then
    inc "matrix: stand postiz-cf-test is not up"
  else
    (cd "$fork" && CF_BM01_STAND=1 timeout 1800 bash scripts/behavior-matrix.sh) >"$out/matrix.log" 2>&1
    rc=$?
    line=$(grep -E '^matrix: ' "$out/matrix.log" | tail -1)
    case "$rc:$line" in
      0:"matrix: "[1-9]*" PASS, 0 FAIL, 0 TODO"*) ok "matrix: $line ($(git -C "$fork" rev-parse --short HEAD))";;
      2:"matrix: "*" PASS, 0 FAIL, "[1-9]*" TODO"*) inc "matrix: $line ($(git -C "$fork" rev-parse --short HEAD)), see $out/matrix.log";;
      *) bad "matrix: exit $rc, ${line:-no summary line}, see $out/matrix.log"; grep -E '^FAIL|^[A-Z0-9]+: ' "$out/matrix.log" | head -8;;
    esac
  fi
fi

if want neighbors; then
  code=$(curl -s -o /dev/null -m 15 -w "%{http_code}" "$postiz_url" || true)
  if [ "$code" != 000 ] && [ "$code" -lt 500 ]; then ok "neighbors: prod Postiz $postiz_url answers $code"
  else bad "neighbors: prod Postiz $postiz_url answers $code"; fi
  for c in postiz postiz-postgres postiz-redis temporal; do
    st=$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null || echo missing)
    if [ "$st" = running ]; then ok "neighbors: container $c running"; else bad "neighbors: container $c $st"; fi
  done
fi

echo "evidence: $root/$out"
[ $fail -ne 0 ] && { echo "RESULT FAIL"; exit 1; }
[ $incomplete -ne 0 ] && { echo "RESULT INCOMPLETE (not green)"; exit 3; }
echo "RESULT OK"; exit 0
