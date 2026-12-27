#!/usr/bin/env bash
# scripts/clean-install-check.sh - run README.md "Clean install (second tenant)" on a fresh root and check the result.
#
#   scripts/clean-install-check.sh --postiz-src URL|BUNDLE [--postiz-ref REF] [--factory-src URL|BUNDLE]
#       [--factory-ref REF] [--port N] [--dist-cache DIR] [--horizon MIN] [--root-parent DIR] [--readme FILE] [--keep]
#       [--stand-subnet CIDR --gateway-subnet CIDR]   (only on a host whose Docker address pools are exhausted)
#   scripts/clean-install-check.sh --list-blocks [--readme FILE]
#   scripts/clean-install-check.sh --gate-paths factory=DIR postiz=DIR
#
# The script keeps no install command of its own: it cuts the blocks between `<!-- clean-install:N -->` and
# `<!-- /clean-install:N -->` out of the README and runs them in order, each from the root under
#   env -i HOME=$root/home PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 bash --noprofile --norc -euo pipefail
# Block 1 alone also gets the inputs (CF_FACTORY_SRC, CF_FACTORY_REF, CF_POSTIZ_SRC, CF_POSTIZ_REF, CFT_PORT,
# CF_DIST_CACHE). --factory-src defaults to a bundle of this checkout's HEAD.
#
# Preflight, before anything is created or started: the README blocks; the Shabbat window through the factory's
# content_factory.shabbat (the places of examples/tenants/{kolos,demo} plus examples/platform/places.json, the file the
# tenants block installs) for the whole horizon of the run (exit 10, HOLD); the port (not 4007, 4017, 4027, 4047, and
# free on 127.0.0.1); the voice fixture examples/clean-install/materials/voice.ogg (OGG Opus, under 100 KB); the host,
# each requirement named when it is missing (Linux amd64, git, curl, ss, openssl, rootful Docker on /var/run/docker.sock
# with compose v2 and buildx, python3 3.12+ with venv, /usr/bin/python3 with system tzdata, bubblewrap that starts a
# jail); 25 GB free next to the root and in the Docker root.
# Gates: the factory clone's README has the same blocks; no author path (any user's /home/<user>/ or /Users/<user>/
# included) in either clone except scripts/clean-install-allow.txt; before the overlay block every bind of
# `docker compose config` lies under the root (only the bind list is kept, the config holds secrets); at the end no
# credential file in $root/home. Checks: one receipt with a message_id in the stub, the slot's delivery published
# with that release ID, shown by `cf status` under the slot's own line, the approval audit via=admin of the slot's
# current version, no Postiz row of tenant demo, the slot made by the curator job of the batch of the voice note that
# block 8 sent (by its update ID), with the transcript (and its key words) in that job's notes. Every run includes
# voice: voice=ok is printed only after that check.
# A relative --postiz-src, --factory-src or --dist-cache is resolved against the caller's cwd, not the root.
# Without --keep the teardown block runs and a passing run removes its root; with --keep the install stays up.
# Only the project of the README (postiz-cf-clean) is used; a block naming another project fails the preflight.
#
# Output: one line on stdout, `PASS curator=offline voice=ok dist=<build|cache> t=<seconds>s` or
# `FAIL <step> <reason>`, or `HOLD shabbat ...`; dist=cache only when build.sh printed dist=cache (it reused the
# cache). Progress goes to stderr, block logs to $root/check/logs.
# Exit: 0 PASS, 1 FAIL, 2 usage, 10 HOLD (Shabbat window open or within the horizon; nothing started).
# Test hook: CF_CLEAN_NOW=<ISO time with offset> replaces the clock of the Shabbat preflight.

set -euo pipefail

REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
STEPS=(inputs clone build-postiz build-stt reset tenants overlay bot curator approve wait receipt teardown)
GATE_BINDS_BEFORE=7   # the overlay block: clean.env exists, nothing of the overlay runs yet
GATE_PATHS_AFTER=2    # the clone block
PROJECT=postiz-cf-clean
FOREIGN_PROJECTS=(postiz-cf-test postiz-cf-shadow postiz-cf-pilot postiz-prod)
TAKEN_PORTS=(4007 4017 4027 4047)
MIN_FREE_GB=25
CLEAN_PATH=/usr/local/bin:/usr/bin:/bin
DOCKER_SOCK=/var/run/docker.sock   # reset.sh pins this socket; rootless Docker has another one
SYSTEM_PYTHON=/usr/bin/python3     # the command of examples/tenants/kolos/curator.yaml
VOICE_FIXTURE=$REPO/examples/clean-install/materials/voice.ogg
BLOCK_TIMEOUT=${CF_CLEAN_BLOCK_TIMEOUT:-3600}

say() { printf '[clean-install %s] %s\n' "$(date -u +%H:%M:%S)" "$*" >&2; }

usage() { sed -n '4,7p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//' >&2; exit 2; }

one_line() { printf '%s' "$*" | tr '\r\n\t' '   ' | sed 's/  */ /g; s/^ //; s/ $//' | cut -c1-240; }

result_pass() {  # curator voice dist seconds
  printf 'PASS curator=%s voice=%s dist=%s t=%ss\n' "$1" "$2" "$3" "$4"
}

result_fail() {  # step reason...
  local step=$1 reason
  shift
  reason=$(one_line "$*")
  printf 'FAIL %s %s\n' "$step" "${reason:-no reason given}"
}

# extract_blocks README [OUTDIR]: check the markers and print "N name lines" per block; with OUTDIR write OUTDIR/N.sh.
extract_blocks() {
  python3 -I - "$1" "${2:-}" "${STEPS[@]}" <<'PY'
import re
import sys
from pathlib import Path

readme, out, steps = Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
open_re = re.compile(r"^<!-- clean-install:(\d+) -->$")
close_re = re.compile(r"^<!-- /clean-install:(\d+) -->$")
fence_re = re.compile(r"^```(bash|sh)?$")
try:
    lines = readme.read_text(encoding="utf-8").splitlines()
except OSError as exc:
    sys.exit(f"cannot read {readme}: {exc.strerror}")
blocks, current, body, fence = [], None, [], 0
for number, line in enumerate(lines, 1):
    opened, closed = open_re.match(line), close_re.match(line)
    if opened:
        if current is not None:
            sys.exit(f"line {number}: block {opened[1]} opens inside block {current}")
        current, body, fence = int(opened[1]), [], 0
        if current != len(blocks) + 1:
            sys.exit(f"line {number}: block {current} where block {len(blocks) + 1} is expected")
    elif closed:
        if current is None or int(closed[1]) != current:
            sys.exit(f"line {number}: block {closed[1]} closes without its opening marker")
        if fence != 2:
            sys.exit(f"block {current}: expected one fenced shell block between the markers")
        blocks.append("\n".join(body) + "\n")
        current = None
    elif current is not None:
        if fence_re.match(line) and fence in (0, 1):
            if fence == 0 and line == "```":
                sys.exit(f"line {number}: block {current} needs a ```bash fence")
            fence += 1
        elif fence == 1:
            body.append(line)
        elif line.strip():
            sys.exit(f"line {number}: text outside the fence of block {current}")
if current is not None:
    sys.exit(f"block {current} is not closed")
if len(blocks) != len(steps):
    sys.exit(f"{len(blocks)} blocks, the check knows {len(steps)} steps ({' '.join(steps)})")
for index, (name, text) in enumerate(zip(steps, blocks), 1):
    if out:
        Path(out, f"{index}.sh").write_text(text, encoding="utf-8")
    print(index, name, text.count("\n"))
PY
}

# Blocks must not name a project other than the install's: the check never touches the stand, shadow, pilot or prod.
foreign_projects() {  # BLOCKDIR
  local name
  for name in "${FOREIGN_PROJECTS[@]}"; do
    if grep -n -F -e "$name" -- "$1"/*.sh >/dev/null 2>&1; then echo "$name"; return 0; fi
  done
  return 1
}

# shabbat_verdict NOW HORIZON_MIN: 0 allowed, 10 window open or starting within the horizon, 1 error (fail closed).
shabbat_verdict() {
  # The platform baseline is the file the README blocks install. The host's own file is not read: a clean install must
  # pass on a host that has none.
  CF_PLATFORM_PLACES="$REPO/examples/platform/places.json" python3 -I - "$REPO" "$1" "$2" <<'PY'
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

repo, now_text, horizon = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
sys.path.insert(0, str(repo / "src"))
from content_factory import shabbat  # noqa: E402  (stdlib only)


def places(path):
    """shabbat_locations of a tenant.yaml, read without a YAML library: `- name:` starts a place."""
    found, inside, place = [], False, None
    for line in path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^shabbat_locations:\s*$", line):
            inside = True
            continue
        if inside and line and not line[0].isspace() and not line.startswith("-"):
            break
        item = re.match(r"^\s*(-\s+)?(name|lat|lon|tz):\s*(.+?)\s*$", line) if inside else None
        if item:
            if item[1]:
                place = {}
                found.append(place)
            if place is not None:
                value = item[3].strip("'\"")
                place[item[2]] = float(value) if item[2] in ("lat", "lon") else value
    return found


try:
    now = datetime.now(timezone.utc) if now_text == "now" else datetime.fromisoformat(now_text)
    locations = [p for slug in ("kolos", "demo") for p in places(repo / "examples/tenants" / slug / "tenant.yaml")]
    if not locations:
        raise ValueError("no shabbat_locations in examples/tenants/kolos and demo")
except (OSError, ValueError) as exc:
    print(f"error_input {exc}")
    sys.exit(1)
verdict = shabbat.check(now, locations, lead_min=horizon)
data = verdict.as_dict()
window = data["window"] or {}
print(verdict.code.value, data["resume_at"] or window.get("end") or "-", window.get("start") or "-")
sys.exit(0 if verdict.allowed else 1 if verdict.is_error else 10)
PY
}

# port_problem PORT: prints why the port cannot be used, or nothing.
port_problem() {
  local port=$1 taken
  if [[ ! $port =~ ^[1-9][0-9]{3,4}$ ]] || ((port < 1024 || port > 65535)); then
    echo "port $port is not 1024-65535"; return
  fi
  for taken in "${TAKEN_PORTS[@]}"; do
    if ((port == taken)); then echo "port $port belongs to another project (4007 4017 4027 4047 are refused)"; return; fi
  done
  python3 -I - "$port" <<'PY' || echo "port $port is in use on 127.0.0.1"
import socket
import sys

with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
    try:
        probe.bind(("127.0.0.1", int(sys.argv[1])))
    except OSError:
        sys.exit(1)
PY
}

# voice_problem FILE: prints why the voice note cannot be used, or nothing.
voice_problem() {
  python3 -I - "$1" <<'PY'
import sys

try:
    with open(sys.argv[1], "rb") as source:
        data = source.read(100_001)
except OSError as exc:
    print(f"voice fixture {sys.argv[1]}: {exc.strerror} (see the README next to it)")
    sys.exit()
if not data.startswith(b"OggS") or b"OpusHead" not in data[:256]:
    print(f"voice fixture {sys.argv[1]} is not OGG Opus")
elif len(data) > 100_000:
    print(f"voice fixture {sys.argv[1]} is over 100 KB")
PY
}

free_gb() { LC_ALL=C df -Pk "$1" | awk 'END { printf "%d", $4 * 1024 / 1000000000 }'; }

# abs_source VALUE: a path that exists is made absolute against the caller's cwd (the blocks run from the root, a
# relative bundle name would be looked up there); a URL, an absolute path and anything else stay as given.
abs_source() {
  local value=$1
  if [[ $value != /* && $value != *://* && -e $value ]]; then
    printf '%s/%s' "$(cd "$(dirname -- "$value")" && pwd -P)" "$(basename -- "$value")"
  else
    printf '%s' "$value"
  fi
}

# abs_dir VALUE: a directory that may not exist yet (the dist cache) becomes absolute against the caller's cwd.
abs_dir() { if [[ -z $1 || $1 == /* ]]; then printf '%s' "$1"; else printf '%s/%s' "$PWD" "$1"; fi; }

# tail_of TEXT: the last 200 bytes of a tool's message (${var: -200} gives nothing on a shorter text).
tail_of() { printf '%s' "$1" | tail -c 200; }

# on_clean_path TOOL: the tool is found where the blocks look for it.
on_clean_path() { (PATH=$CLEAN_PATH; hash -r; command -v "$1" >/dev/null 2>&1); }

# clean_docker ARGS: the Docker CLI as reset.sh uses it: no context, the system socket, no HOME of the caller.
clean_docker() {
  env -i PATH="$CLEAN_PATH" HOME=/nonexistent DOCKER_HOST="unix://$DOCKER_SOCK" docker "$@"
}

# jail_problem ZONE: runs the system python3 in a bubblewrap jail built like the curator's (src/content_factory/
# curator/sandbox.py); prints why it cannot, or nothing.
jail_problem() {
  local zone=$1 name out
  local -a args=(--die-with-parent --new-session --unshare-all --share-net --ro-bind /usr /usr)
  for name in bin lib lib64 sbin; do
    if [[ -L /$name ]]; then args+=(--symlink "$(readlink "/$name")" "/$name")
    elif [[ -d /$name ]]; then args+=(--ro-bind "/$name" "/$name"); fi
  done
  args+=(--proc /proc --dev /dev --tmpfs /tmp)
  if ! out=$(env -i PATH="$CLEAN_PATH" bwrap "${args[@]}" -- "$SYSTEM_PYTHON" -I -c 'pass' 2>&1 </dev/null); then
    echo "bubblewrap cannot start a jail (unprivileged user namespaces must be allowed for this user): $(tail_of "$out")"
    return
  fi
  if ! env -i PATH="$CLEAN_PATH" bwrap "${args[@]}" -- "$SYSTEM_PYTHON" -I -c \
       'import sys, zoneinfo; zoneinfo.ZoneInfo(sys.argv[1])' "$zone" >/dev/null 2>&1 </dev/null; then
    echo "$SYSTEM_PYTHON in the jail has no system tzdata for $zone (install the OS package tzdata; the pip tzdata in a venv does not count)"
  fi
}

# host_problem: the first thing the host lacks, named in one line, or nothing. Nothing is created or started.
host_problem() {
  local tool info zone
  [[ $(uname -s) == Linux ]] || { echo "Linux is required, this host is $(uname -s)"; return; }
  case $(uname -m) in
    x86_64|amd64) ;;
    *) echo "amd64 is required (the wheel lock of the fork has amd64 hashes only), this host is $(uname -m)"; return ;;
  esac
  for tool in git curl ss openssl docker python3 bwrap; do
    on_clean_path "$tool" || { echo "$tool is missing from PATH=$CLEAN_PATH, where the blocks look for it"; return; }
  done
  [[ -S $DOCKER_SOCK ]] ||
    { echo "no Docker socket at $DOCKER_SOCK (the install needs rootful Docker on the system socket)"; return; }
  if ! info=$(clean_docker info --format '{{.DockerRootDir}}|{{join .SecurityOptions ","}}' 2>&1 </dev/null); then
    echo "the Docker daemon at $DOCKER_SOCK does not answer: $(tail_of "$info")"; return
  fi
  # Rootless is a security option of the daemon (name=rootless), not a word in its data path.
  [[ ,${info##*|}, != *,name=rootless,* ]] ||   # the options follow the LAST "|": the data path may hold one
    { echo "the Docker daemon at $DOCKER_SOCK is rootless, the install needs rootful Docker"; return; }
  clean_docker compose version >/dev/null 2>&1 </dev/null || { echo "docker compose v2 is missing"; return; }
  clean_docker buildx version >/dev/null 2>&1 </dev/null || { echo "docker buildx is missing"; return; }
  env -i PATH="$CLEAN_PATH" python3 -c 'import sys, venv, ensurepip; sys.exit(sys.version_info < (3, 12))' \
    >/dev/null 2>&1 </dev/null || { echo "python3 3.12 or newer with venv is missing from PATH=$CLEAN_PATH"; return; }
  [[ -x $SYSTEM_PYTHON ]] || { echo "$SYSTEM_PYTHON is missing (the offline curator of kolos runs it)"; return; }
  zone=$(sed -n 's/^timezone:[[:space:]]*//p' "$REPO/examples/tenants/kolos/tenant.yaml" | tr -d "'\"")
  jail_problem "${zone:-Europe/Kyiv}"
}

# docker_root_dir: where Docker keeps its data, asked the way the blocks ask.
docker_root_dir() { clean_docker info --format '{{.DockerRootDir}}' 2>&1 </dev/null; }

# gate_paths factory=DIR postiz=DIR: author paths in the tracked files of each clone, minus the allow file.
# Any user's home counts (/Users/<user>/ and /home/<user>/), not only the one who runs the check.
gate_paths() {
  python3 -I - "$REPO/scripts/clean-install-allow.txt" "$@" <<'PY'
import fnmatch
import re
import subprocess
import sys
from pathlib import Path

allow_file, pairs = Path(sys.argv[1]), sys.argv[2:]
fixed = ["/Users/", "~/www", "$HOME/www", "${HOME}/www", "/mnt/", "/secure", "server-root",
         "vault", "inv-", "mint ", "~/.claude", "heavy ", "/root/compute"]
home_path = re.compile(r"/home/[A-Za-z0-9._-]+/")
allow = []
for number, line in enumerate(allow_file.read_text(encoding="utf-8").splitlines(), 1):
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    parts = line.split(None, 2)
    if len(parts) < 2 or parts[0] not in ("factory", "postiz"):
        sys.exit(f"{allow_file.name}:{number}: expected '<factory|postiz> <glob> [text]'")
    allow.append((parts[0], parts[1], parts[2] if len(parts) == 3 else None))


def allowed(repo, path, line):
    return any(r == repo and fnmatch.fnmatchcase(path, glob) and (text is None or text in line)
               for r, glob, text in allow)


hits, files = [], 0
for pair in pairs:
    repo, _, root = pair.partition("=")
    if repo not in ("factory", "postiz") or not root:
        sys.exit(f"expected factory=DIR or postiz=DIR, got {pair!r}")
    listing = subprocess.run(["git", "-C", root, "ls-files", "-z"], capture_output=True, check=True).stdout
    for name in filter(None, listing.decode("utf-8", "surrogateescape").split("\0")):
        path = Path(root, name)
        if not path.is_file() or path.is_symlink():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8192]:
            continue
        files += 1
        for number, line in enumerate(data.decode("utf-8", "replace").splitlines(), 1):
            found = [p for p in fixed if p in line] + home_path.findall(line)
            if found and not allowed(repo, name, line):
                hits.append(f"{repo}:{name}:{number}: {found[0]}")
for hit in hits[:30]:
    print(hit, file=sys.stderr)
if hits:
    print(f"{len(hits)} author paths, first {hits[0]}")
    sys.exit(1)
print(f"no author path in {files} files")
PY
}

# gate_binds ROOT BINDS_JSON: every bind source of the rendered compose lies under ROOT. BINDS_JSON is the bind list
# alone, [{"service": ..., "source": ...}, ...] (write_config); the rendered config holds the install's secrets.
gate_binds() {
  python3 -I - "$1" "$2" <<'PY'
import json
import os
import sys

root, binds = os.path.realpath(sys.argv[1]), json.load(open(sys.argv[2], encoding="utf-8"))
bad, count = [], 0
for bind in binds:
    count += 1
    source = os.path.realpath(bind.get("source", ""))
    if os.path.commonpath([root, source]) != root:
        bad.append(f"{bind.get('service')}:{bind.get('source')}")
if bad:
    print(f"{len(bad)} binds outside the root, first {bad[0]}")
    sys.exit(1)
if not count:
    print("no bind in the rendered compose")
    sys.exit(1)
print(f"{count} binds, all under the root")
PY
}

# gate_home HOME: credential files that a run must not leave behind.
gate_home() {
  python3 -I - "$1" <<'PY'
import fnmatch
import os
import sys

home = sys.argv[1]
names = [".netrc", ".git-credentials", ".pypirc", ".pgpass", ".ssh/*", ".aws/credentials", ".aws/config",
         ".config/gh/hosts.yml", ".kube/config", ".claude*", ".config/gcloud/*", ".config/git/credentials"]
found = []
for top, dirs, files in os.walk(home):
    for name in files:
        path = os.path.relpath(os.path.join(top, name), home)
        if any(fnmatch.fnmatchcase(path, pattern) for pattern in names):
            found.append(path)
        elif path in (".docker/config.json", ".npmrc"):
            text = open(os.path.join(top, name), encoding="utf-8", errors="replace").read()
            if any(key in text for key in ('"auth"', "credsStore", "credHelpers", "_authToken", "_auth=")):
                found.append(path)
if found:
    print(f"credential files in home: {' '.join(sorted(found)[:5])}")
    sys.exit(1)
print("no credential file in home")
PY
}

# check_result CHECKDIR: the evidence written by the check snippet; prints "<step> <reason>" on a failure.
check_result() {
  python3 -I - "$1" <<'PY'
import json
import re
import sys
from pathlib import Path

check = Path(sys.argv[1])


def fail(step, reason):
    print(step, reason)
    sys.exit(1)


receipts = json.loads((check / "receipts.json").read_text(encoding="utf-8"))
db = json.loads((check / "db.json").read_text(encoding="utf-8"))
status = (check / "status.txt").read_text(encoding="utf-8").splitlines()
slot = (check / "slot.txt").read_text(encoding="utf-8").strip()
sent = receipts.get("receipts") or []
if len(sent) != 1:
    fail("check-receipts", f"{len(sent)} receipts in the stub, expected exactly 1")

def missing(value):
    return value is None or str(value).strip() == ""


# An ID that is absent on either side is no match: "None" must never equal "None".
if missing(sent[0].get("message_id")) or not re.fullmatch(r"[0-9]+", str(sent[0].get("message_id"))):
    fail("check-receipts", "the receipt in the stub has no message_id")
message = str(sent[0]["message_id"])
# The post of kolos carries a photo: the stub must have taken it through sendPhoto, not a text-only sendMessage.
if sent[0].get("method") != "sendPhoto":
    fail("check-receipts", f"the receipt was made by {sent[0].get('method')!r}, expected 'sendPhoto' (the post has a photo)")
if len(db["deliveries"]) != 1:
    fail("check-status", f"{len(db['deliveries'])} deliveries of slot {slot}, expected 1")
state, ids = db["deliveries"][0][0], json.loads(db["deliveries"][0][1] or "{}")
if state != "published" or missing(ids.get("release_id")) or str(ids["release_id"]) != message:
    fail("check-status", f"delivery {state} release {ids.get('release_id')}, receipt message {message}")
# `cf status` prints the slot's head line, then its indented lines up to the next head line: only those are the
# slot's own.
head = next((i for i, line in enumerate(status) if line.startswith(slot + " ")), None)
if head is None or "cft-telegram=published" not in status[head]:
    fail("check-status", f"cf status does not show slot {slot} published")
under = []
for line in status[head + 1:]:
    if not line[:1].isspace():
        break
    under.append(line)
prefix = "  cft-telegram: external_ids="
shown = None
for line in under:
    if line.startswith(prefix):
        try:
            # The line may end with " (+N not shown)" after the JSON: read the JSON value alone.
            shown = json.JSONDecoder().raw_decode(line[len(prefix):])[0]
        except ValueError:
            shown = None
        break
if not isinstance(shown, dict) or missing(shown.get("release_id")) or str(shown["release_id"]) != message:
    fail("check-status", f"cf status does not show release_id {message} under slot {slot}")
version, approved = db["slot"][0] if db["slot"] else (None, None)
if version is None or str(approved) != str(version) or \
        not any(via == "admin" and str(v) == str(version) for via, v in db["approvals"]):
    fail("check-audit", f"no slot_approved via=admin for the current version {version} "
                        f"(approved_version {approved}, audit {db['approvals']})")
if not db["kolos_drafts"] or not db["kolos_drafts"][0][0]:
    fail("check-audit", "no Postiz DRAFT recorded for the slot")
if db["demo_postiz"][0][0] != 0:
    fail("check-demo", f"tenant demo has {db['demo_postiz'][0][0]} Postiz rows")
# Voice: what the bot stored for the update block 8 sent, and what the curator job of this slot was given to read. The
# two belong together by the batch: an equal text in the job of another batch proves nothing.
voices, jobs = db["voices"], db["curator_jobs"]
words = (check / "voice-words.txt").read_text(encoding="utf-8").split()
if len(voices) != 1:
    fail("check-voice", f"{len(voices)} voice notes of kolos for the update that block 8 sent, expected 1")
transcript, media_error, batch = voices[0]
if missing(transcript):
    fail("check-voice", f"the voice note has no transcript (media_error {media_error})")
if len(set(re.findall(r"\w+", transcript.casefold())).intersection(words)) < 2:
    fail("check-voice", f"the transcript has fewer than two of the words {words}: {transcript!r}")
if len(jobs) != 1:
    fail("check-voice", f"{len(jobs)} curator jobs made slot {slot}, expected 1")
job_batch, notes = jobs[0]
if missing(batch) or job_batch != batch:
    fail("check-voice", f"the voice note is in batch {batch}, slot {slot} was made from batch {job_batch}")
if transcript not in (notes or ""):
    fail("check-voice", f"the transcript is not in the notes of the curator job of slot {slot}")
print(f"receipt message {message}, published, via=admin, demo untouched, voice in the curator's notes")
PY
}

# write_checks FILE: the evidence of the run, collected the way the README's blocks work (block 12 shows the same).
write_checks() {
  cat >"$1" <<'SH'
. ./cf-clean.rc
clean exec -T cft-bot python - > check/receipts.json <<'PY'
import json
import ssl
import urllib.request

context = ssl.create_default_context(cafile="/run/cft-tls/ca.pem")
with urllib.request.urlopen("https://cft-fake/receipts", context=context, timeout=10) as reply:
    print(json.dumps(json.load(reply)))
PY
cf status --tenant kolos > check/status.txt
printf '%s\n' "$slot" > check/slot.txt
printf '%s\n' "$voice_words" > check/voice-words.txt
"$venv/bin/python" - "$state/factory-data/factory.sqlite3" "$slot" "$voice_update" > check/db.json <<'PY'
import json
import sqlite3
import sys

from content_factory.curator.runner import BOT_ATTEMPT_SUFFIX, BOT_BATCH_PREFIX

con = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=10)
slot, voice_update = sys.argv[2], int(sys.argv[3])


def rows(sql, *args):
    return [list(row) for row in con.execute(sql, args)]


print(json.dumps({
    "slot": rows("SELECT version, approved_version FROM slot WHERE tenant_slug='kolos' AND id=?", slot),
    "approvals": rows("""SELECT json_extract(details, '$.via'), json_extract(details, '$.version') FROM event_log
                         WHERE tenant_slug='kolos' AND slot_id=? AND event='slot_approved'""", slot),
    "deliveries": rows("SELECT state, external_ids FROM delivery WHERE tenant_slug='kolos' AND slot_id=?", slot),
    "kolos_drafts": rows("SELECT post_id FROM postiz_draft WHERE tenant_slug='kolos' AND slot_id=?", slot),
    "demo_postiz": rows("""SELECT (SELECT count(*) FROM postiz_draft WHERE tenant_slug='demo')
                                + (SELECT count(*) FROM postiz_post WHERE tenant_slug='demo')"""),
    "voices": rows("""SELECT json_extract(a.data, '$.transcript'), u.media_error, u.batch_id FROM ingress_update u
                      LEFT JOIN asset a ON a.id=u.asset_id AND a.tenant_slug=u.tenant_slug
                      WHERE u.tenant_slug='kolos' AND u.kind='voice' AND u.bot_id='7001' AND u.update_id=?""",
                   voice_update),
    # The batch of the job, from its key ("bot:<batch>", "bot:<batch>:attempt:<n>"; any other key names no batch), and
    # its notes. A job's input is frozen when it is queued: these notes are what the runner wrote into input.json.
    "curator_jobs": [[key.removeprefix(BOT_BATCH_PREFIX).partition(BOT_ATTEMPT_SUFFIX)[0]
                      if key.startswith(BOT_BATCH_PREFIX) else None, notes] for key, notes in rows(
        """SELECT j.batch_key, json_extract(j.input, '$.notes') FROM curator_job j
           WHERE j.tenant_slug='kolos' AND j.state='done' AND EXISTS (
             SELECT 1 FROM json_each(j.result, '$.slots') s
             WHERE json_extract(s.value, '$.slot_id')=?)""", slot)],
}))
PY
SH
}

# write_config FILE: the bind list of the install's Compose project, for the bind gate. The rendered config holds the
# install's secrets (JWT, webhook and org keys): only the services' bind sources leave the pipe, nothing else is saved.
write_config() {
  cat >"$1" <<'SH'
. ./cf-clean.rc
clean config --format json | python3 -I -c '
import json
import sys

config = json.load(sys.stdin)
binds = [{"service": name, "source": volume.get("source", "")}
         for name, service in sorted((config.get("services") or {}).items())
         for volume in service.get("volumes") or [] if volume.get("type") == "bind"]
with open(sys.argv[1], "w", encoding="utf-8") as out:
    json.dump(binds, out)
' check/binds.json
SH
}

# dist_used LOG: what build.sh reports in the log of block 3 ("dist=cache" or "dist=build" as its last line);
# a run counts as cached only when it says so.
dist_used() {
  local last
  last=$(sed -n 's/^dist=//p' "$1" 2>/dev/null | tail -n 1) || last=
  if [[ $last == cache ]]; then echo cache; else echo build; fi
}

# project_left: what Docker still holds of the install's project; exit 1 when the daemon does not answer, because an
# empty list proves nothing then.
project_left() {
  local label="label=com.docker.compose.project=$PROJECT" containers volumes networks
  containers=$(clean_docker ps -aq --filter "$label") || return 1
  volumes=$(clean_docker volume ls -q --filter "$label") || return 1
  networks=$(clean_docker network ls -q --filter "$label") || return 1
  echo "$(wc -w <<<"$containers") containers, $(wc -w <<<"$volumes") volumes, $(wc -w <<<"$networks") networks"
}

# run_clean ROOT LOG FILE [VAR=VALUE...]: one block or snippet from the root, with nothing of this environment.
run_clean() {
  local root=$1 log=$2 file=$3
  shift 3
  (cd "$root" && timeout -k 30 "$BLOCK_TIMEOUT" env -i HOME="$root/home" PATH="$CLEAN_PATH" LANG=C.UTF-8 "$@" \
    bash --noprofile --norc -euo pipefail "$file") </dev/null >"$log" 2>&1
}

last_line() { grep -v '^[[:space:]]*$' "$1" 2>/dev/null | tail -n 1 || true; }

main() {
  local postiz_src="" postiz_ref="" factory_src="" factory_ref="" port=4057 dist_cache="" horizon=180
  local stand_subnet="" gateway_subnet=""
  local root_parent=/var/tmp readme=$REPO/README.md keep=0 mode=run
  local -a gate_args=()
  while (($#)); do
    case $1 in
      --postiz-src|--postiz-ref|--factory-src|--factory-ref|--port|--dist-cache|--horizon|--root-parent|--readme|--stand-subnet|--gateway-subnet)
        (($# >= 2)) || usage
        case $1 in
          --postiz-src) postiz_src=$2 ;; --postiz-ref) postiz_ref=$2 ;;
          --factory-src) factory_src=$2 ;; --factory-ref) factory_ref=$2 ;;
          --port) port=$2 ;; --dist-cache) dist_cache=$2 ;; --horizon) horizon=$2 ;;
          --root-parent) root_parent=$2 ;; --readme) readme=$2 ;;
          --stand-subnet) stand_subnet=$2 ;; --gateway-subnet) gateway_subnet=$2 ;;
        esac
        shift 2 ;;
      --keep) keep=1; shift ;;
      --list-blocks) mode=list; shift ;;
      --gate-paths) mode=gate; shift; gate_args=("$@"); break ;;
      -h|--help) sed -n '2,/^$/p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
      *) echo "unknown argument: $1" >&2; usage ;;
    esac
  done

  case $mode in
    list) extract_blocks "$readme"; return ;;
    gate) ((${#gate_args[@]})) || usage; gate_paths "${gate_args[@]}"; return ;;
  esac
  [[ -n $postiz_src ]] || { echo "--postiz-src is required (a git URL or a bundle of the fork)" >&2; usage; }
  [[ $horizon =~ ^[1-9][0-9]{0,3}$ ]] || { echo "--horizon takes minutes (1-9999)" >&2; usage; }
  # The blocks run from the root: a path the caller gave relative to its own cwd is made absolute here.
  postiz_src=$(abs_source "$postiz_src")
  [[ -z $factory_src ]] || factory_src=$(abs_source "$factory_src")
  dist_cache=$(abs_dir "$dist_cache")
  local started=$SECONDS reason verdict rc=0 problem code resume start

  # --- preflight: nothing is created or started before it passes ---
  if ! reason=$(extract_blocks "$readme" 2>&1); then result_fail readme "$reason"; return 1; fi
  verdict=$(shabbat_verdict "${CF_CLEAN_NOW:-now}" "$horizon" 2>&1) || rc=$?
  if ((rc == 10)); then
    read -r code resume start <<<"$verdict"
    printf 'HOLD shabbat %s window=%s resume=%s horizon=%smin\n' "$code" "$start" "$resume" "$horizon"
    return 10
  elif ((rc != 0)); then
    result_fail preflight "shabbat check failed closed: $verdict"; return 1
  fi
  problem=$(port_problem "$port")
  if [[ -n $problem ]]; then result_fail preflight "$problem"; return 1; fi
  problem=$(voice_problem "$VOICE_FIXTURE")
  if [[ -n $problem ]]; then result_fail preflight "$problem"; return 1; fi
  problem=$(host_problem)
  if [[ -n $problem ]]; then result_fail preflight "$problem"; return 1; fi
  mkdir -p -- "$root_parent"
  if (($(free_gb "$root_parent") < MIN_FREE_GB)); then
    result_fail preflight "$root_parent has $(free_gb "$root_parent") GB free, need $MIN_FREE_GB"; return 1
  fi
  local docker_root
  if ! docker_root=$(docker_root_dir); then
    result_fail preflight "docker is not reachable: $docker_root"; return 1
  fi
  if (($(free_gb "$docker_root") < MIN_FREE_GB)); then
    result_fail preflight "Docker root $docker_root has $(free_gb "$docker_root") GB free, need $MIN_FREE_GB"; return 1
  fi

  # --- the root ---
  local root
  root=$(mktemp -d "$(cd "$root_parent" && pwd -P)/cf-clean.XXXXXX")
  mkdir -m 700 "$root/home" "$root/work" "$root/state" "$root/check" "$root/check/blocks" "$root/check/logs"
  say "root $root"
  extract_blocks "$readme" "$root/check/blocks" >"$root/check/blocks.txt"
  local name
  if name=$(foreign_projects "$root/check/blocks"); then
    result_fail readme "a block names the project $name"; return 1
  fi
  if [[ -z $factory_src ]]; then
    local branch
    branch=$(git -C "$REPO" symbolic-ref -q HEAD || true)
    git -C "$REPO" bundle create "$root/check/factory.bundle" HEAD ${branch:+"$branch"} 2>"$root/check/logs/bundle.log"
    factory_src=$root/check/factory.bundle
    [[ -z $(git -C "$REPO" status --porcelain -- README.md) ]] ||
      say "README.md has uncommitted changes: the clone is HEAD, the README gate will refuse"
  fi

  local failed_step="" failed_reason="" step="" log="" number=0
  fail_at() { failed_step=$1; failed_reason=$2; }
  run_step() {  # number
    local n=$1 file=$root/check/blocks/$1.sh
    local -a inputs=()
    step=${STEPS[n - 1]}
    log=$root/check/logs/$n-$step.log
    if ((n == 1)); then
      inputs=(CF_FACTORY_SRC="$factory_src" CF_FACTORY_REF="$factory_ref" CF_POSTIZ_SRC="$postiz_src"
              CF_POSTIZ_REF="$postiz_ref" CFT_PORT="$port" CF_DIST_CACHE="$dist_cache"
              CFT_STAND_SUBNET="$stand_subnet" CFT_GATEWAY_SUBNET="$gateway_subnet")
    fi
    local t0=$SECONDS rc=0
    say "block $n $step"
    run_clean "$root" "$log" "$file" "${inputs[@]}" || rc=$?
    if ((rc == 124 || rc == 137)); then fail_at "$step" "timed out after ${BLOCK_TIMEOUT}s"; return 1; fi
    if ((rc != 0)); then fail_at "$step" "exit $rc: $(last_line "$log")"; return 1; fi
    say "block $n $step ok $((SECONDS - t0))s"
  }
  snippet() {  # step writer
    "$2" "$root/check/$1.sh"
    run_clean "$root" "$root/check/logs/$1.log" "$root/check/$1.sh" DOCKER_HOST="unix://$DOCKER_SOCK" ||
      { fail_at "$1" "$(last_line "$root/check/logs/$1.log")"; return 1; }
  }
  rc_value() {  # name: a value of cf-clean.rc (its paths), read by bash itself
    bash --noprofile --norc -c '. "$1/cf-clean.rc"; printf %s "${!2}"' _ "$root" "$1"
  }
  teardown() {
    if [[ ! -f $root/state/objects.json ]]; then
      # Stopped before the stand: at most the speech image of block 4 is there, and the teardown block removes it.
      grep -q '^stt_image=' "$root/cf-clean.rc" 2>/dev/null || { say "nothing recorded, nothing to tear down"; return 0; }
      run_step ${#STEPS[@]}
      return
    fi
    run_step ${#STEPS[@]} || return 1
    # The teardown block exits 0: the project must also be empty and the port free.
    local left
    if ! left=$(project_left); then
      failed_reason="docker does not answer after the teardown: $PROJECT is not proven empty"
      return 1
    fi
    if [[ $left != "0 containers, 0 volumes, 0 networks" ]] || [[ -n $(ss -Hltn "sport = :$port") ]]; then
      failed_reason="after the teardown $PROJECT still has $left; port $port: $(ss -Hltn "sport = :$port" | wc -l) listeners"
      return 1
    fi
    say "teardown: $PROJECT empty, port $port free"
  }
  finish_fail() {
    result_fail "$failed_step" "$failed_reason"
    if ((keep)); then
      say "--keep: the install stays up; remove it with block ${#STEPS[@]} of the README from $root"
    elif ! teardown; then
      say "teardown after the failure failed too: $failed_reason (log $log)"
    fi
    say "root kept for inspection: $root"
  }
  trap 'trap - INT TERM; fail_at interrupted "signal during ${step:-the root}"; finish_fail; exit 130' INT TERM

  local factory_dir postiz_dir
  for ((number = 1; number < ${#STEPS[@]}; number++)); do
    if ((number == GATE_BINDS_BEFORE)); then
      snippet gate-binds write_config || { finish_fail; return 1; }
      if ! reason=$(gate_binds "$root" "$root/check/binds.json" 2>&1); then
        fail_at gate-binds "$reason"; finish_fail; return 1
      fi
      say "gate-binds: $reason"
    fi
    run_step "$number" || { finish_fail; return 1; }
    if ((number == 1)) && ! grep -qx 'project=postiz-cf-clean' "$root/cf-clean.rc"; then
      fail_at inputs "cf-clean.rc does not name the project $PROJECT"; finish_fail; return 1
    fi
    if ((number == GATE_PATHS_AFTER)); then
      factory_dir=$(rc_value factory)
      postiz_dir=$(rc_value postiz)
      mkdir -p "$root/check/clone-blocks"
      if ! reason=$(extract_blocks "$factory_dir/README.md" "$root/check/clone-blocks" 2>&1) ||
         ! diff -rq "$root/check/blocks" "$root/check/clone-blocks" >/dev/null 2>&1; then
        fail_at readme "the README of the factory clone differs from $readme ($(one_line "$reason"))"
        finish_fail; return 1
      fi
      if ! reason=$(gate_paths factory="$factory_dir" postiz="$postiz_dir" 2>"$root/check/logs/gate-paths.log"); then
        fail_at gate-paths "${reason:-$(last_line "$root/check/logs/gate-paths.log")}"; finish_fail; return 1
      fi
      say "gate-paths: $reason"
    fi
  done

  snippet checks write_checks || { finish_fail; return 1; }
  if ! reason=$(check_result "$root/check"); then
    # A crash of the checker prints nothing on stdout: name it, never "no reason given".
    [[ -n $reason ]] || reason="check-result the checker crashed on the evidence in $root/check"
    fail_at "${reason%% *}" "${reason#* }"; finish_fail; return 1
  fi
  say "checks: $reason"
  local seconds=$((SECONDS - started)) curator=custom voice=ok dist=build   # check_result has proven the voice
  grep -F 'offline_curator.py' "$root/state/tenants/kolos/curator.yaml" >/dev/null 2>&1 && curator=offline
  # dist=cache only when build.sh said it reused the cache; an empty or stale cache means a full build.
  dist=$(dist_used "$root/check/logs/3-${STEPS[2]}.log")

  if ((keep)); then
    if ! reason=$(gate_home "$root/home"); then result_fail gate-home "$reason"; return 1; fi
    say "--keep: the install stays up at http://127.0.0.1:$port; remove it with block ${#STEPS[@]} from $root"
    result_pass "$curator" "$voice" "$dist" "$seconds"
    return 0
  fi
  if ! teardown; then result_fail teardown "$failed_reason"; say "root kept: $root"; return 1; fi
  if ! reason=$(gate_home "$root/home"); then result_fail gate-home "$reason"; say "root kept: $root"; return 1; fi
  case $root in
    "$(cd "$root_parent" && pwd -P)"/cf-clean.??????) rm -rf -- "$root" 2>/dev/null || say "left behind: $root" ;;
  esac
  result_pass "$curator" "$voice" "$dist" "$seconds"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
  main "$@"
fi
