#!/usr/bin/env bash
# Which route does the live Caddy serve? Run right after every reload.
# Usage: check-caddy.sh gated <file written by before-caddy.sh>
#        check-caddy.sh plain [<file written by before-caddy.sh>]
#   gated   the gate is asked and lets an open page through
#   plain   the gate is not asked; with the file, the answers are also those from before the change
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 2 && $1 == gated || ( $# == 1 || $# == 2 ) && $1 == plain ]] ||
  die 'usage: check-caddy.sh gated <file>, or check-caddy.sh plain [<file>]'
if [[ $# == 2 ]]; then
  [[ -f $2 ]] || die "no answers from before the change: $2"
  mapfile -t before < "$2"
  [[ ${#before[@]} == 2 && ${before[0]} =~ $OPEN && ${before[1]} =~ $UNGATED ]] || die "cannot read $2"
else
  former_route
fi
[[ $1 == plain ]] || before[1]='503 bad_path'
expect "${before[0]}" /launches via /launches
expect "${before[1]}" /a/../launches via /a/../launches
expect 404 /api/docs via /api/docs
echo "ROUTE OK: $1"
