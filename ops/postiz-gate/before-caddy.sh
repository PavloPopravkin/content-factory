#!/usr/bin/env bash
# The last step before the Caddy block is changed. Exit 0 is the permission to change it, anything else forbids it.
# Usage: before-caddy.sh <environment file> <receipt of the linked restore> <new file for the answers before the change>
# 1. The backup is captured, restored and fresh, Visibility included. The receipt of ops/postiz_linked_restore.sh names
#    the backup generation and the Visibility receipt; all three are checked.
# 2. The gate answers.
# 3. The answers of the present route go to the file: check-caddy.sh compares with them after the reload and after a
#    rollback. Without steps 1 and 2 there is no file, and without the file check-caddy.sh does not pass.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 3 ]] || die 'usage: before-caddy.sh <environment file> <receipt of the linked restore> <new file>'
[[ ! -e $3 ]] || die "$3 already exists: it belongs to an earlier change"
python3 -I "$here/../postiz_backup_checks.py" check-linked-restore "$2" || die "the backup of $2 does not allow the change"
echo "ok  backup and linked restore $2"
"$here/check-gate.sh" "$1" open

former_route
printf '%s\n' "${before[@]}" > "$3"
echo 'CADDY MAY BE CHANGED'
