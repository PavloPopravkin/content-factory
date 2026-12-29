#!/usr/bin/env bash
# Does the running gate answer as it must? Exit 0 only when every answer is the expected one.
# Usage: check-gate.sh <environment file> open|window [--kill]
#   open     now is outside the Shabbat window, writing is allowed
#   window   now is inside it, writing is refused
#   --kill   also kill the process and wait for systemd to bring back a new one
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
usage='usage: check-gate.sh <environment file> open|window [--kill]'
[[ $# == 2 || $# == 3 && $3 == --kill ]] || die "$usage"
case $2 in
  open) write='204 ok' ;;
  window) write='503 shabbat_window' ;;
  *) die "$usage" ;;
esac
read_env "$1"

ask() {
  curl -q -s -m 5 -o /dev/null -w '%{http_code} %header{x-cf-gate-code}' -H "X-Forwarded-Method: $1" \
    -H "X-Forwarded-Uri: $2" -H "X-Forwarded-Host: ${3:-$SITE}" "http://127.0.0.1:$CF_GATE_PORT/policy/gate"
}
listeners() { ss -ltnH "sport = :$CF_GATE_PORT" | awk '{print $4}'; }
main_pid() { systemctl --user show -p MainPID --value cf-postiz-gate.service; }

expect '204 ok' 'GET /launches' ask GET /launches
expect "$write" 'POST /api/posts' ask POST /api/posts
expect '503 bad_path' 'GET /a/../launches' ask GET /a/../launches
expect '503 unknown_host' 'foreign host' ask GET /launches evil.test
expect "127.0.0.1:$CF_GATE_PORT" 'listens on loopback only' listeners
systemctl --user start cf-postiz-gate-health.service || die 'the probe cf-postiz-gate-health failed'
echo 'ok  probe'

if [[ $# == 3 ]]; then
  old=$(main_pid) || die 'systemctl does not show the process of the gate'
  [[ $old =~ ^[1-9][0-9]*$ ]] || die "cf-postiz-gate has no process (MainPID '$old')"
  # Only the main process: it is the only one, and a sweep of the rest fails when it is already gone (systemd 255).
  systemctl --user kill --kill-whom=main -s KILL cf-postiz-gate.service || die 'the kill failed'
  sleep 10
  new=$(main_pid) || die 'systemctl does not show the process of the gate'
  [[ $new =~ ^[1-9][0-9]*$ && $new != "$old" ]] || die "no new process after the kill (MainPID '$old', then '$new')"
  expect '204 ok' 'GET /launches after a kill' ask GET /launches
fi
echo 'GATE OK'
