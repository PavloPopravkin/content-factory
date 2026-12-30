#!/bin/bash
# release-gate.sh in two legs under 15 minutes each, for the S3 short line. Run from the release worktree.
#   release-gate-short.sh          both legs, then the screens and verify fork/neighbors
#   release-gate-short.sh pytest   the full suite only (called through hq-once below)
#   release-gate-short.sh pytest-cached   the shared suite entry point used by verify
#   release-gate-short.sh stand    everything after the suite
# Only the first one can end with "GATE rc=0". It says where the suite result is from: pytest=run (now) or pytest=cache
# (hq-once named the tree green). The other two end with "PYTEST-ONLY rc=" and "STAND-ONLY rc=".
set -uo pipefail
mode=${1:-all}
case $mode in
  all) total=GATE ;;
  pytest) total=PYTEST-ONLY ;;
  pytest-cached) total=PYTEST-ONLY ;;
  stand) total=STAND-ONLY ;;
  *) echo "GATE rc=2 (unknown mode '$mode': all|pytest|pytest-cached|stand)"; exit 2 ;;
esac
# A dry ~/bin/s3 exits 0 without running anything.
[ -z "${S3_DRY:-}" ] || { echo "$total rc=2 (S3_DRY is set: nothing would run)"; exit 2; }
suite=.claude/skills/content-factory-merge-platform/release-gate-short.sh
if [ "$mode" = pytest-cached ]; then
  exec hq-once --project content-factory --suite full --key short-py312-xdist2-loadfile -- bash "$suite" pytest
fi
export CF_FORK="$HOME/www/.worktrees/postiz-cf-stand-v2.26.0"
out=.cf/p11-release
mkdir -p "$out"
# The mark of this run: a leg writes it on S3 as its last step, and it is pulled back. Files of an older run stay in the
# S3 mirror and carry another mark.
run=$(date -u +%Y%m%dT%H%M%SZ)-$$

short() {  # 75 = the slot was refused and nothing started; any other code is final
  local rc=75 i
  for i in $(seq 12); do
    "$HOME/bin/s3" hq run --project content-factory --kind test --short --label rel -- bash -c "$1"; rc=$?
    [ "$rc" -eq 75 ] || break
    sleep 60
  done
  return "$rc"
}
fail() { tail -40 "$2"; echo "$total rc=$1"; exit "$1"; }

if [ "$mode" = pytest ]; then
  rm -f "$out/pytest.ran"
  short "run=$run;"'set -euo pipefail
    mkdir -p .cf/p11-release; rm -f .cf/p11-release/pytest.ran
    test -x .venv/bin/python || python3 -m venv .venv
    .venv/bin/pip install -q -e ".[dev]"
    .venv/bin/python -m pytest -q -p no:cacheprovider -n 2 --dist loadfile
    echo "$run" >.cf/p11-release/pytest.ran'
  rc=$?
  if [ "$rc" -eq 0 ]; then
    "$HOME/bin/s3" --pull "$out/pytest.ran"
    if [ "$(cat "$out/pytest.ran" 2>/dev/null)" != "$run" ]; then
      rm -f "$out/pytest.ran"; rc=1
      echo "no mark of this run from S3: the suite did not finish there"
    fi
  fi
  echo "$total rc=$rc $(date -u +%FT%TZ)"
  exit "$rc"
fi

echo "tree $(git rev-parse HEAD) dirty=$(git status --porcelain | wc -l) $(date -u +%FT%TZ)"
if [ "$mode" = all ]; then
  rm -f "$out/pytest.ran"  # only a suite that ran now brings it back, a cached answer of hq-once does not
  bash "$suite" pytest-cached >"$out/pytest.out" 2>&1; rc=$?
  grep -E '^(FAILED|ERROR)|passed' "$out/pytest.out"
  if grep -Fq 'hq-once: the tree changed during the run' "$out/pytest.out"; then fail 1 "$out/pytest.out"; fi
  suite=run note=
  if [ "$rc" -eq 0 ] && [ ! -e "$out/pytest.ran" ]; then
    green=$(grep -E '^hq-once: content-factory/full is already green on tree [0-9a-f]{12}, ' "$out/pytest.out") || {
      echo "the suite left no mark and hq-once named no green tree"
      fail 1 "$out/pytest.out"
    }
    suite=cache note=" FROM CACHE, not run now: $green"
  fi
  echo "PYTEST rc=$rc$note $(date -u +%FT%TZ)"
  [ "$rc" -eq 0 ] || fail "$rc" "$out/pytest.out"
fi

rm -rf "$out/screens"
short "run=$run;"'set -euo pipefail
  rm -rf .cf/p11-release/screens; mkdir -p .cf/p11-release
  test -x .venv/bin/python || python3 -m venv .venv
  .venv/bin/pip install -q -e ".[dev]"
  port=$(python3 -c "import socket;s=socket.socket();s.bind((\"127.0.0.1\",0));print(s.getsockname()[1])")
  PYTHONPATH=src .venv/bin/python scripts/admin_devstand.py --fresh --db .cf/p11-release/stand.sqlite3 --port "$port" >.cf/p11-release/stand.out 2>&1 &
  pid=$!
  trap "kill $pid 2>/dev/null || true; wait $pid 2>/dev/null || true" EXIT
  for attempt in $(seq 1 60); do
    code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:$port/cf/plan" || true)
    [[ "$code" == 401 ]] && break
    sleep .5
  done
  [[ "$code" == 401 ]]
  [ -d .cf/pw/node_modules/playwright ] ||
    npm install --prefix .cf/pw --offline --ignore-scripts --no-audit --no-fund --no-save playwright@1.61.1
  NODE_PATH="$PWD/.cf/pw/node_modules" PLAYWRIGHT_BROWSERS_PATH=/home/work/.cache/ms-playwright PLAYWRIGHT_SKIP_BROWSER_GC=1 \
    node scripts/shoot_admin.cjs "http://127.0.0.1:$port" .cf/p11-release/screens
  echo "$run" >.cf/p11-release/screens/run
' >"$out/s3.out" 2>&1; rc=$?
echo "STAND rc=$rc"
[ "$rc" -eq 0 ] || fail "$rc" "$out/s3.out"

"$HOME/bin/s3" --pull "$out/screens" || { echo "$total rc=1 (screens not pulled)"; exit 1; }
[ "$(cat "$out/screens/run" 2>/dev/null)" = "$run" ] || { echo "$total rc=1 (the screens are not from this run)"; exit 1; }
n=$(find "$out/screens" -name '*.png' | wc -l)
echo "screens $n"
[ "$n" -ge 30 ] || { echo "$total rc=1"; exit 1; }
bash .claude/skills/verify-content-factory/run.sh fork neighbors; rc=$?
echo "dirty=$(git status --porcelain | wc -l)"
if [ "$mode" = all ]; then
  echo "GATE rc=$rc pytest=$suite $(date -u +%FT%TZ)"
else
  echo "$total rc=$rc, the suite was not run $(date -u +%FT%TZ)"
fi
exit "$rc"
