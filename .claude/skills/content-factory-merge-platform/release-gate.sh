#!/bin/bash
# Keep the release tree unchanged during this gate. The profile with legacy originals runs separately.
set -euo pipefail
export CF_FORK="$HOME/www/.worktrees/postiz-cf-stand-v2.26.0"
fork_sha=$(git -C "$CF_FORK" rev-parse HEAD)
hq-once --project content-factory --suite full --key "p11-release-$fork_sha-py312-xdist2-loadfile" -- bash -c '
  set -euo pipefail
  out=.cf/p11-release
  mkdir -p "$out"
  "$HOME/bin/s3" hq run --project content-factory --kind test -- bash -c '"'"'
    set -euo pipefail
    mkdir -p .cf/p11-release
    test -x .venv/bin/python || python3 -m venv .venv
    .venv/bin/pip install -q -e ".[dev]"
    .venv/bin/python -m pytest -q -p no:cacheprovider -n 2 --dist loadfile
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
    NODE_PATH="$PWD/.cf/pw/node_modules" PLAYWRIGHT_BROWSERS_PATH=/home/work/.cache/ms-playwright PLAYWRIGHT_SKIP_BROWSER_GC=1       node scripts/shoot_admin.cjs "http://127.0.0.1:$port" .cf/p11-release/screens
  '"'"' >"$out/s3.out" 2>&1 || { rc=$?; tail -50 "$out/s3.out"; exit "$rc"; }
  grep -E "^(=+ )?[0-9]+ (subtests? )?[a-z]+(, [0-9]+ (subtests? )?[a-z]+)* in [0-9.]+s" "$out/s3.out" | tail -1
  "$HOME/bin/s3" --pull "$out/screens"
  n=$(ls "$out/screens" | grep -c "\\.png$")
  [[ "$n" -ge 30 ]]
  printf "OK stand: %s screenshots through Postiz SSO\n" "$n"
  bash .claude/skills/verify-content-factory/run.sh fork neighbors
'
