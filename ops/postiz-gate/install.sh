#!/usr/bin/env bash
# Put a release of the gate into service: the first one or the next one.
# Usage: install.sh <directory>/gate.env.new <new directory for the present state>
# What is there now (units, gate.env, enabled and active) is saved first; restore.sh brings it back.
# The present gate may keep its gate.env in another directory: that file is copied, never changed.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 2 && $1 == /*/gate.env.new && $2 == /* ]] ||
  die 'usage: install.sh <directory>/gate.env.new <new directory for the present state>, absolute paths'
new=$1 current=${1%.new} saved=$2 user_units=$HOME/.config/systemd/user
"$here/preflight.sh" "$new"
read_env "$new"
for unit in "${UNITS[@]}"; do
  [[ -f $CF_RELEASE/deploy/postiz-gate/$unit ]] || die "the release has no $unit"
done
[[ $(unit_env "$CF_RELEASE/deploy/postiz-gate/cf-postiz-gate.service") == "$current" ]] ||
  die "the unit of the release does not read $current"
former=$current
if [[ -e $user_units/cf-postiz-gate.service ]]; then former=$(unit_env "$user_units/cf-postiz-gate.service"); fi
[[ $former == "$current" || ! -e $current ]] ||
  die "$current exists, but the installed unit reads $former: remove it if an install stopped half way"
if systemctl --user is-active --quiet cf-postiz-gate.service; then
  [[ -r $former ]] || die "the gate runs, but its $former cannot be read: there would be no way back"
fi
expect yes 'Linger' loginctl show-user "$(id -un)" -p Linger --value  # or the gate dies with the last session
if ! systemctl --user is-active --quiet cf-postiz-gate.service; then
  busy=$(ss -ltnH "sport = :$CF_GATE_PORT") || die 'cannot list the listening ports'
  [[ -z $busy ]] || die "port $CF_GATE_PORT is taken: $busy"
fi

umask 077
mkdir -- "$saved" || die "the present state needs a new directory"
for unit in "${UNITS[@]}"; do
  if [[ -e $user_units/$unit ]]; then cp -p -- "$user_units/$unit" "$saved/"; fi
done
if [[ -e $former ]]; then cp -p -- "$former" "$saved/gate.env"; fi
if [[ $former != "$current" ]]; then echo "$current" > "$saved/moved"; fi  # restore.sh removes this one and never writes the former
for unit in "${RUNNING[@]}"; do  # both commands exit non-zero for a unit that is off or unknown
  enabled=$(systemctl --user is-enabled "$unit" 2>/dev/null) || :
  active=$(systemctl --user is-active "$unit" 2>/dev/null) || :
  printf '%s %s %s\n' "$unit" "${enabled:-unknown}" "${active:-unknown}"
done > "$saved/state"
echo "ok  present state saved in $saved"

mv -- "$new" "$current"  # before the units: a unit without its file would not start after a boot
mkdir -p -- "$user_units"
for unit in "${UNITS[@]}"; do
  install -m 644 -- "$CF_RELEASE/deploy/postiz-gate/$unit" "$user_units/$unit"
done
systemctl --user daemon-reload
systemctl --user enable "${RUNNING[@]}"
systemctl --user restart "${RUNNING[@]}"
echo 'INSTALLED, now run check-gate.sh'
