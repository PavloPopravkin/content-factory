#!/bin/bash
# release-gate.sh in two legs under 15 minutes each, for the S3 short line. Run from the release worktree.
#   release-gate-short.sh          both legs, then the screens and verify fork/neighbors
#   release-gate-short.sh pytest   the full suite only (called through hq-once below)
#   release-gate-short.sh stand    everything after the suite
set -uo pipefail
self=$(readlink -f "$0")
export CF_FORK="$HOME/www/.worktrees/postiz-cf-stand-v2.26.0"
out=.cf/p11-release
mkdir -p "$out"

short() {  # 75 = the slot was refused and nothing started; any other code is final
  local rc=75 i
  for i in $(seq 12); do
    "$HOME/bin/s3" hq run --project content-factory --kind test --short --label rel -- bash -c "$1"; rc=$?
    [ "$rc" -eq 75 ] || break
    sleep 60
  done
  return "$rc"
}
fail() { tail -40 "$2"; echo "GATE rc=$1"; exit "$1"; }

if [ "${1:-all}" = pytest ]; then
  short 'set -euo pipefail
    test -x .venv/bin/python || python3 -m venv .venv
    .venv/bin/pip install -q -e ".[dev]"
    .venv/bin/python -m pytest -q -p no:cacheprovider'
  exit $?
fi

echo "tree $(git rev-parse HEAD) dirty=$(git status --porcelain | wc -l) $(date -u +%FT%TZ)"
if [ "${1:-all}" = all ]; then
  hq-once --project content-factory --suite full --key short-py312 -- bash "$self" pytest >"$out/pytest.out" 2>&1; rc=$?
  grep -E '^(FAILED|ERROR)|passed' "$out/pytest.out"
  echo "PYTEST rc=$rc $(date -u +%FT%TZ)"
  [ "$rc" -eq 0 ] || fail "$rc" "$out/pytest.out"
fi

short 'set -euo pipefail
  rm -rf .cf/p11-release/screens; mkdir -p .cf/p11-release
  test -x .venv/bin/python || { python3 -m venv .venv; .venv/bin/pip install -q -e ".[dev]"; }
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
' >"$out/s3.out" 2>&1; rc=$?
echo "STAND rc=$rc"
[ "$rc" -eq 0 ] || fail "$rc" "$out/s3.out"

rm -rf "$out/screens"
"$HOME/bin/s3" --pull "$out/screens" || { echo "GATE rc=1 (screens not pulled)"; exit 1; }
n=$(find "$out/screens" -name '*.png' | wc -l)
echo "screens $n"
[ "$n" -ge 30 ] || { echo "GATE rc=1"; exit 1; }
bash .claude/skills/verify-content-factory/run.sh fork neighbors; rc=$?
echo "dirty=$(git status --porcelain | wc -l)"
echo "GATE rc=$rc $(date -u +%FT%TZ)"
exit "$rc"
