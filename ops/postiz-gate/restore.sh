#!/usr/bin/env bash
# Bring back what install.sh saved: files, enabled and active.
# Usage: restore.sh <directory saved by install.sh>
# When no gate ran before, this stops the gate. While Caddy still asks it, that is 502 for everybody, so the former
# route must be live before anything is touched: roll Caddy back and reload it first.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
. "$here/common.sh"
[[ $# == 1 && -f $1/state ]] || die 'usage: restore.sh <directory saved by install.sh>'
saved=$1 user_units=$HOME/.config/systemd/user
mapfile -t state < "$saved/state"
[[ ${#state[@]} == "${#RUNNING[@]}" ]] || die "cannot read $saved/state"
for i in "${!RUNNING[@]}"; do
  [[ ${state[i]} == "${RUNNING[i]} "?*' '?* ]] || die "cannot read $saved/state"
done
# The installed unit knows where gate.env is, the saved one where it was.
current=$(unit_env "$user_units/cf-postiz-gate.service")
[[ $current == /*/gate.env ]] || die 'cannot tell the environment file from the installed unit'
former=$current
if [[ -f $saved/${RUNNING[0]} ]]; then former=$(unit_env "$saved/${RUNNING[0]}"); fi
# install.sh left a file of another directory in place, so here it is compared and never written.
if [[ $former != "$current" || -e $saved/moved ]] && [[ -e $saved/gate.env ]]; then
  cmp -s -- "$saved/gate.env" "$former" || die "$former cannot be read or differs from $saved/gate.env"
fi

if [[ ${state[0]} == *' active' ]]; then
  [[ -f $saved/gate.env && -f $saved/${RUNNING[0]} ]] || die "$saved lacks the files of the gate that ran"
else
  "$here/check-caddy.sh" plain || die 'the former route is not live: the gate stays'
fi
# What was off goes off while its unit file is still there. The timer first, or the probe raises an alarm.
for line in "${state[1]}" "${state[0]}"; do
  read -r unit enabled active <<< "$line"
  if [[ $enabled != enabled ]]; then systemctl --user disable "$unit"; fi
  if [[ $active != active ]]; then systemctl --user stop "$unit"; fi
done
for unit in "${UNITS[@]}"; do
  if [[ -e $saved/$unit ]]; then cp -p -- "$saved/$unit" "$user_units/$unit"; else rm -f -- "$user_units/$unit"; fi
done
if [[ -e $saved/moved ]]; then  # an install that stopped half way left it too, with the former units still in place
  rm -f -- "$(cat "$saved/moved")"
elif [[ $former != "$current" || ! -e $saved/gate.env ]]; then
  rm -f -- "$current"
elif ! cmp -s -- "$saved/gate.env" "$current"; then
  cp -p -- "$saved/gate.env" "$current"
fi
systemctl --user daemon-reload
for line in "${state[@]}"; do
  read -r unit enabled active <<< "$line"
  if [[ $enabled == enabled ]]; then systemctl --user enable "$unit"; fi
  if [[ $active == active ]]; then systemctl --user restart "$unit"; fi
done
echo "RESTORED from $saved"
