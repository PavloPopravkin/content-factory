# Shared by the scripts of this directory; sourced, never run. The order of the steps is in README.md.
export LC_ALL=C
readonly SITE=postiz.croscor.com
readonly SETTINGS=(CF_RELEASE CF_TENANTS_ROOT CF_GATE_TENANTS CF_POSTIZ_HOSTS CF_GATE_PORT)
readonly UNITS=(cf-postiz-gate.service cf-postiz-gate-health.service cf-postiz-gate-health.timer cf-postiz-gate-alert@.service)
readonly RUNNING=(cf-postiz-gate.service cf-postiz-gate-health.timer)

die() { printf 'STOP: %s\n' "$1" >&2; exit 1; }

# The environment file is data, as it is for systemd: nothing in it is run. The allowed characters leave out spaces and
# quotes, so systemd and this loop read every line the same way. Fills the variables of SETTINGS and the array gate_env.
read_env() {
  local file=$1 line name
  [[ -f $file && -r $file ]] || die "no readable environment file $file"
  unset "${SETTINGS[@]}"
  gate_env=()
  while IFS= read -r line || [[ -n $line ]]; do
    [[ $line =~ ^([A-Z_]+)=([A-Za-z0-9._/,:-]+)$ ]] || die "$file: cannot read the line '$line'"
    name=${BASH_REMATCH[1]}
    [[ " ${SETTINGS[*]} " == *" $name "* ]] || die "$file: unknown name $name"
    [[ -z ${!name:-} ]] || die "$file: $name is set twice"
    printf -v "$name" %s "${BASH_REMATCH[2]}"
    gate_env+=("$line")
  done < "$file"
  for name in "${SETTINGS[@]}"; do
    [[ -n ${!name:-} ]] || die "$file: $name is missing"
  done
  [[ $CF_RELEASE == /* && -d $CF_RELEASE ]] || die "$file: no release directory $CF_RELEASE"
  [[ $CF_TENANTS_ROOT == /* && -d $CF_TENANTS_ROOT ]] || die "$file: no tenants directory $CF_TENANTS_ROOT"
  [[ $CF_GATE_PORT =~ ^[1-9][0-9]{0,4}$ ]] || die "$file: CF_GATE_PORT is not a port"
}

# The environment file that a unit file reads. %h is the home directory, as in systemd.
unit_env() {
  local path
  path=$(sed -n 's/^EnvironmentFile=//p' "$1")
  printf '%s\n' "${path/#%h/$HOME}"
}

# One request to the site through the local Caddy: "<HTTP code> <gate code>", the gate code only when the gate refused.
via() {
  curl -q -s -m 10 -o /dev/null -w '%{http_code} %header{x-cf-gate-code}' --path-as-is \
    --resolve "$SITE:443:127.0.0.1" "https://$SITE$1"
}

# The answers of a route without the gate, into the array `before`. With the gate in the route this always stops: a gate
# that works answers "503 bad_path" to the second question, and without one /launches is 502.
readonly OPEN='^[23][0-9][0-9]$' UNGATED='^[1-5][0-9][0-9]$'
former_route() {
  local path answer
  before=()
  for path in /launches /a/../launches; do  # curl can fail after it has the status: such an answer is not complete
    answer=$(via "$path") || die "$path: no complete answer (curl exit $?, got '${answer% }')"
    before+=("${answer% }")
  done
  [[ ${before[0]} =~ $OPEN ]] || die "/launches answers '${before[0]}'"
  [[ ${before[1]} =~ $UNGATED ]] || die "/a/../launches answers '${before[1]}': the gate is in the route"
}

# expect <wanted answer> <label> <command...>: the command must succeed and print exactly the wanted answer.
expect() {
  local want=$1 label=$2 got
  shift 2
  got=$("$@") || die "$label: no answer (exit $?)"
  got=${got% }
  [[ $got == "$want" ]] || die "$label: expected '$want', got '$got'"
  printf 'ok  %s: %s\n' "$label" "$got"
}
