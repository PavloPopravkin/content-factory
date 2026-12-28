#!/usr/bin/env bash
# Would the gate start with this environment file? Touches no service.
# Usage: preflight.sh <environment file>
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 1 ]] || die 'usage: preflight.sh <environment file>'
read_env "$1"
cd /
# A clean environment: a variable of this shell must not stand in for a line the file lacks.
env -i PATH=/usr/bin:/bin "${gate_env[@]}" "$CF_RELEASE/venv/bin/python" -c \
  'from content_factory.api.gate import app_from_env; app_from_env()' || die "the gate does not start with $1"
echo "ok  the gate starts with $1"
