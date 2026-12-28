#!/usr/bin/env bash
# Write the environment file of the gate and prove that the release starts with it.
# Usage: write-env.sh <release directory> <tenant,tenant,...> <new file>
# The tenants are typed by a person: a list read from the release would not notice a tenant missing there.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 3 && -n $1 && -n $2 && -n $3 ]] || die 'usage: write-env.sh <release directory> <tenant,tenant,...> <new file>'
release=$1 tenants=$2 file=$3
[[ $release == /* && -d $release ]] || die "no release directory '$release'"
[[ ! -e $file ]] || die "$file already exists"
umask 077
printf '%s\n' "CF_RELEASE=$release" "CF_TENANTS_ROOT=$release/tenants" "CF_GATE_TENANTS=$tenants" \
  "CF_POSTIZ_HOSTS=$SITE" CF_GATE_PORT=8913 > "$file"
"$here/preflight.sh" "$file" || { rm -f -- "$file"; die "$file is not written"; }
