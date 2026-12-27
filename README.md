# Content Factory

A Python 3.12 core for tenant-isolated content planning and publishing. Phase 1 includes tenant config,
SQLite storage, deterministic admission, a delivery journal, publisher adapters and a CLI.
See [ARCHITECTURE.md](ARCHITECTURE.md) and [MANIFEST.md](MANIFEST.md) for the product direction.

## Quick start

Requires Python 3.12+ on Linux or macOS. No social accounts, API keys, ffmpeg or external services are needed
for this dry demonstration. Run from the repository root on a fresh checkout:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
mkdir -p tenants
cp -R examples/tenants/demo tenants/demo
export CF_DB=.cf/demo.sqlite3
# The place whose Shabbat holds this installation. Without the file every command below is refused.
export CF_PLATFORM_PLACES=examples/platform/places.json

# Disable blackout only in this local dry-only copy so the demo works on any weekday.
python - <<'PY'
from pathlib import Path
import yaml
path = Path('tenants/demo/tenant.yaml')
config = yaml.safe_load(path.read_text())
assert all(channel['publisher'] == 'dry' for channel in config['channels'])
config['schedule']['blackout'] = []
path.write_text(yaml.safe_dump(config, sort_keys=False))
PY

cf tenant validate tenants/demo/tenant.yaml
cf db migrate
SLOT_ID=$(cf slot add --tenant demo \
  --at "$(python -c 'from datetime import datetime, timezone; print(datetime.now(timezone.utc).isoformat())')" \
  --kind post --channels demo-feed --caption 'Hello from Content Factory')
cf approver add --tenant demo --actor cli:operator
cf slot approve "$SLOT_ID" --actor cli:operator
cf tick --tenant demo
cf status --tenant demo
cf tick --tenant demo
pytest -q
```

The first tick prints a `DRY` log and `published=1`. The second prints `published=0` and `skipped=1`.
The full example in `examples/tenants/demo/` retains both weekly and sunset blackout rules.
A normal tenant must keep its blackout policy enabled. No worker or cron is installed by these commands.

## Clean install (second tenant)

This section takes an invented second tenant through the whole path on a machine without any of the author's setup:
materials into the bot, the curator, a slot, approval in the factory admin, a DRAFT in Postiz, publication to the
provider stub and its receipt. The tenant is `kolos` ([examples/tenants/kolos](examples/tenants/kolos), "Пекарня Колос":
commerce, claim catalogue, manual approval). The charity tenant `demo` (dry channel) shares the database and must stay
untouched. Everything runs in one Compose project, `postiz-cf-clean`, on `127.0.0.1:4057`. Every provider request goes
to a stub: no social account, no token, no login of anybody.

The host needs:

- Linux on amd64: the fork's wheel lock (`deploy/stand/factory/requirements.lock`) holds amd64 hashes only, so an ARM
  host stops in block 5.
- Docker Engine, rootful, on the system socket `/var/run/docker.sock`, with Compose v2 and buildx. `reset.sh` pins that
  socket: rootless Docker and a remote `DOCKER_HOST` do not reach the stand.
- git, curl, `ss` (iproute2) and `openssl`, in `/usr/local/bin`, `/usr/bin` or `/bin`.
- python3 3.12 or newer with `venv` for the factory CLI, and `/usr/bin/python3` with the system tzdata: the offline
  curator of `kolos` runs that interpreter in the jail, and a venv's python or the pip `tzdata` do not count.
- bubblewrap (`bwrap`) with unprivileged user namespaces allowed for the user who runs the blocks.
- 25 GB free disk, and network access to Docker Hub, `ghcr.io`, npm, PyPI, GitHub and Hugging Face (the speech model).

The Postiz build takes 10-15 minutes; the whole run takes about an hour on a busy host. The check script's preflight
tests each of these before it creates anything and names the one that is missing.

Run the blocks in order from one empty directory on a local disk: the factory database is SQLite in WAL mode, which
network file systems break. Block 1 writes `./cf-clean.rc`; every later block reads it first, so each block also runs in
a fresh shell. **Run each block in a shell started with `bash -euo pipefail`** (save it to a file and run
`bash -euo pipefail block.sh`, or paste it into such a shell): plain `bash` goes on after a failed `test` and a block
could end green on its last command. Keep other `CFT_*` and `CF_*` variables out of the environment: Compose prefers
them to the install's env files. Do not start within three hours of Shabbat. `cft-tick` holds the tick and the DRAFT
mirror while the window is open (the tenants' places plus the platform's [places file](#shabbat-of-the-installation)), so
a run would wait for it. [`scripts/clean-install-check.sh`](#clean-install-check-script) runs the same blocks and checks the
result.

**1. Inputs.** `CF_FACTORY_SRC` and `CF_POSTIZ_SRC` are git URLs or local bundle files
(`git bundle create postiz-cf.bundle HEAD <branch>`). A bundle without `HEAD` needs `CF_FACTORY_REF` or
`CF_POSTIZ_REF` (a branch or a tag); empty means the source's default branch. `CF_DIST_CACHE` (optional, for debugging)
is a directory of prebuilt Postiz `dist` and `.next` that the build reuses. The port must be free and must not be
4007, 4017, 4027 or 4047. A source URL with a user name, password or token in it (`https://user:pass@host/...`) is
refused: it would stay in `cf-clean.rc` and in the log of this block. Clone a private repository with a git credential
helper of your own git config, or hand over a bundle file.

<!-- clean-install:1 -->
```bash
: "${CF_FACTORY_SRC:?set CF_FACTORY_SRC to a git URL or bundle of content-factory}"
: "${CF_POSTIZ_SRC:?set CF_POSTIZ_SRC to a git URL or bundle of the postiz-cf fork}"
# Credentials in a URL would be written to cf-clean.rc and printed below: refuse before anything is written.
# Refused: a password (user:pass@) in any URL; a user name in any URL but ssh, git+ssh, ssh+git and file (git@host
# carries no secret there; in http(s), ftp and others a token often sits in it); a query or fragment in any URL but file.
for var in CF_FACTORY_SRC CF_POSTIZ_SRC; do
  src=${!var}
  if [[ $src =~ ^([A-Za-z][A-Za-z0-9+.-]*)://([^/?#]*@)? ]]; then
    scheme=${BASH_REMATCH[1],,} userinfo=${BASH_REMATCH[2]}
    case $scheme in ssh|git+ssh|ssh+git|file) user_ok=1 ;; *) user_ok=0 ;; esac
    if [[ $userinfo == *:* ]] || { [[ -n $userinfo ]] && ((!user_ok)); } ||
       { [[ $scheme != file ]] && [[ $src == *[?#]* ]]; }; then
      echo "$var holds credentials in the URL. Use a git credential helper or a bundle file instead." >&2
      exit 1
    fi
  fi
done
root=$PWD
{
  printf '# Clean install of content-factory (README, "Clean install"). Every block reads this file first.\n'
  printf '%s=%q\n' root "$root" work "$root/work" state "$root/state" \
    factory "$root/work/content-factory" postiz "$root/work/postiz-cf" venv "$root/work/venv" \
    project postiz-cf-clean CFT_PORT "${CFT_PORT:-4057}" \
    CF_FACTORY_SRC "$CF_FACTORY_SRC" CF_FACTORY_REF "${CF_FACTORY_REF:-}" \
    CF_POSTIZ_SRC "$CF_POSTIZ_SRC" CF_POSTIZ_REF "${CF_POSTIZ_REF:-}" CF_DIST_CACHE "${CF_DIST_CACHE:-}" \
    CFT_STAND_SUBNET "${CFT_STAND_SUBNET:-}" CFT_GATEWAY_SUBNET "${CFT_GATEWAY_SUBNET:-}"
  cat <<'RC'
# The factory CLI on this host (the curator runs here, next to bubblewrap), on the install's database, tenants and
# Shabbat places file.
cf() { CF_PLATFORM_PLACES="$state/platform/places.json" "$venv/bin/cf" --db "$state/factory-data/factory.sqlite3" --tenants-root "$state/tenants" "$@"; }
# The install's Compose project: the command of the fork's deploy/README.md, "Clean install overlay".
# On a host whose Docker address pools are exhausted the two subnets are set and compose.ipam.yml joins every command.
clean() {
  local ipam=()
  [ -z "$CFT_STAND_SUBNET" ] || ipam=(-f deploy/compose.ipam.yml)
  (cd "$postiz" && CFT_STAND_SUBNET="$CFT_STAND_SUBNET" CFT_GATEWAY_SUBNET="$CFT_GATEWAY_SUBNET" \
    docker compose --env-file "$state/compose.env" --env-file "$state/clean.env" -p postiz-cf-clean \
    -f deploy/compose.test.yml -f deploy/compose.demo.yml "${ipam[@]}" -f deploy/compose.clean.yml "$@")
}
# Later blocks add these below. A value inherited from the caller's shell is dropped here, before any block reads it.
unset factory_rev postiz_image stt_image stt_image_id photo_update photo_message voice_update voice_message close_update close_message voice_words slot
RC
} > cf-clean.rc
cat cf-clean.rc
```
<!-- /clean-install:1 -->

**2. Clone both, install the factory CLI for the host.** The venv serves the curator, the photo of block 8 and the
checks. Later blocks find the factory revision and the Postiz image tag in `cf-clean.rc`.

<!-- clean-install:2 -->
```bash
. ./cf-clean.rc
mkdir -p "$work"
git clone --quiet ${CF_FACTORY_REF:+--branch "$CF_FACTORY_REF"} "$CF_FACTORY_SRC" "$factory"
git clone --quiet ${CF_POSTIZ_REF:+--branch "$CF_POSTIZ_REF"} "$CF_POSTIZ_SRC" "$postiz"
python3 -m venv "$venv"
"$venv/bin/python" -m pip install --quiet --disable-pip-version-check --no-cache-dir "$factory"
# The voice note of block 8: without it the run would stop only there, after the builds.
test -s "$factory/examples/clean-install/materials/voice.ogg" ||
  { echo "voice fixture missing: examples/clean-install/materials/voice.ogg is not in the factory clone" >&2; exit 1; }
factory_rev=$(git -C "$factory" rev-parse HEAD | cut -c1-7)
postiz_image=postiz-cf-clean:$(git -C "$postiz" rev-parse HEAD | cut -c1-7)
printf '%s=%q\n' factory_rev "$factory_rev" postiz_image "$postiz_image" >> cf-clean.rc
tail -n 2 cf-clean.rc
```
<!-- /clean-install:2 -->

**3. Build Postiz for the port.** The fork's `deploy/stand/build.sh` runs `pnpm install --frozen-lockfile` and the three
builds in a pinned `node:22` container, bakes `http://127.0.0.1:$CFT_PORT/api` into the frontend, and puts the result
as a thin layer over the public `ghcr.io/gitroomhq/postiz-app:v2.26.0`. Peak disk use is about 10 GB under `work/`.

<!-- clean-install:3 -->
```bash
. ./cf-clean.rc
mkdir -p "$work/build"
(cd "$postiz" && deploy/stand/build.sh --port "$CFT_PORT" --tag "$postiz_image" --work "$work/build" \
  ${CF_DIST_CACHE:+--dist-cache "$CF_DIST_CACHE"})
test "$(docker image inspect "$postiz_image" --format '{{index .Config.Labels "cf.clean.port"}}')" = "$CFT_PORT"
```
<!-- /clean-install:3 -->

**4. Build the speech service.** `cft-stt` is whisper.cpp v1.8.2 with its model (about 600 MB, checked by SHA-256),
built from the factory's [deploy/stt](deploy/stt). The bot sends the voice note of block 8 to it. The image gets a tag
of this install alone (`postiz-cf-clean-stt:whisper-v1.8.2-<random>`), so the build never moves or reuses an image of
another project; block 13 removes that tag. A second run of the block builds the recorded tag again (fast while Docker
keeps the build cache), and only while the tag is free or still names the image this install built.

<!-- clean-install:4 -->
```bash
. ./cf-clean.rc
recorded=${stt_image:-}  # set when this block runs a second time
[ -n "$recorded" ] || stt_image=postiz-cf-clean-stt:whisper-v1.8.2-$(openssl rand -hex 4)
# `docker image ls` prints nothing for a free tag and fails when the daemon does not answer; `inspect` fails for both.
present=$(docker image ls -q "$stt_image")
if [ -n "$present" ]; then
  found=$(docker image inspect --format '{{.Id}}' "$stt_image")
  [ "$found" = "${stt_image_id:-}" ] ||
    { echo "$stt_image is $found, this install built ${stt_image_id:-nothing}: not built over" >&2; exit 1; }
fi
[ -n "$recorded" ] || printf '%s=%q\n' stt_image "$stt_image" >> cf-clean.rc
docker build -t "$stt_image" "$factory/deploy/stt"
stt_image_id=$(docker image inspect --format '{{.Id}}' "$stt_image")  # a failed inspect stops here, nothing is recorded
sed -i '/^stt_image_id=/d' cf-clean.rc
printf '%s=%q\n' stt_image_id "$stt_image_id" >> cf-clean.rc
tail -n 2 cf-clean.rc
```
<!-- /clean-install:4 -->

**5. Images, then a fresh stand of the project.** The fork's `deploy/stand/pull-images.sh --apply` first pulls the
base and service images that the stand needs (`reset.sh` and block 7 start with `--pull never` and stop on an image
that is not local). It is the only step of blocks 5 to 13 that reaches an image registry (Docker Hub, `ghcr.io`). Then `deploy/stand/reset.sh` builds
the factory image from the clone's `HEAD` (wheels from PyPI by the hash lock) and the fake provider image, writes a new
CA and `compose.env` into the state directory, starts the plain stand of `postiz-cf-clean`, smokes it, and records the
Docker IDs of everything it started in `state/objects.json`. It refuses a project that already exists and the ports of
other projects. Where nothing answers on `127.0.0.1:4007`, the production snapshot is skipped.

<!-- clean-install:5 -->
```bash
. ./cf-clean.rc
# The only step from here on that reaches an image registry: everything after it runs with --pull never.
(cd "$postiz" && deploy/stand/pull-images.sh --apply)
(cd "$postiz" && CFT_STAND_SUBNET="$CFT_STAND_SUBNET" CFT_GATEWAY_SUBNET="$CFT_GATEWAY_SUBNET" \
  deploy/stand/reset.sh "$state" --project "$project" --port "$CFT_PORT" \
  --postiz-image "$postiz_image" --factory-src "$factory" --apply)
test -s "$state/objects.json"
```
<!-- /clean-install:5 -->

**6. The Shabbat places file, tenants and the install's env file.** `state/platform/places.json` names the places whose
Shabbat holds the whole install; the factory does not start without it, on the host or in a container (the overlay mounts
the directory). The tenants come from the factory's committed `HEAD`, the revision of its image. `clean.env` holds the synthetic keys of this install and a new SSO secret shared by Postiz and the factory admin.

<!-- clean-install:6 -->
```bash
. ./cf-clean.rc
install -d -m 0755 "$state/platform"
install -m 0644 "$factory/examples/platform/places.json" "$state/platform/places.json"
install -d -m 0700 "$state/tenants" "$state/factory-data"
git -C "$factory" archive HEAD examples/tenants/kolos examples/tenants/demo | tar -x -C "$state/tenants" --strip-components=2
cf tenant validate "$state/tenants/kolos/tenant.yaml"
cf tenant validate "$state/tenants/demo/tenant.yaml"
(
  cd "$postiz"
  umask 077
  python3 - "$state" "$factory_rev" "$stt_image" > "$state/clean.env" <<'PY'
import json
import os
from pathlib import Path
import secrets
import sys

state, rev, stt_image = str(Path(sys.argv[1]).resolve()), sys.argv[2], sys.argv[3]
identity = json.loads(Path("deploy/stand/fixtures/identity.json").read_text())
# The overlay binds $CFT_CLEAN_STATE/factory-data; compose.demo.yml still requires CFT_DEMO_DATA, the overlay replaces it.
print(f"CFT_CLEAN_STATE={state}")
print(f"CF_TENANTS_ROOT={state}/tenants")
print(f"CFT_DEMO_DATA={state}/factory-data")
print(f"CFT_DEMO_FACTORY_REV={rev}")
print(f"CFT_STT_IMAGE={stt_image}")
print(f"CFT_DEMO_UID={os.getuid()}")
print(f"CFT_DEMO_GID={os.getgid()}")
print(f"CFT_DEMO_ORG_API_KEY={identity['org_api_key']}")
print(f"CFT_DEMO_BOT_TOKEN=7001:{secrets.token_urlsafe(24)}")
print(f"CFT_DEMO_WEBHOOK_SECRET={secrets.token_urlsafe(32)}")
# FACTORY_JWT_SECRET of Postiz and CF_ADMIN_JWT_SECRET of the factory: new for every install.
print(f"CFT_CLEAN_SSO_SECRET={secrets.token_hex(32)}")
PY
)
```
<!-- /clean-install:6 -->

**7. The install: overlay up, checks, bot bound to `kolos`.** The fork's `deploy/compose.clean.yml` turns the stand
into the install: `cft-factory` serves the admin under `/cf`
and the policy API, `cft-tick` runs `cf tick` and the DRAFT mirror every 10 s outside Shabbat, `cft-bot` and the chat
simulator (`/sim`) take the materials. The person of the simulator (Telegram user 111) is the approver of `kolos`, and
the Postiz web user is an organization admin linked to that member.

<!-- clean-install:7 -->
```bash
. ./cf-clean.rc
clean config -q
# A fork without CFT_STT_IMAGE would run the shared tag of another project: refuse before anything starts.
clean config --images | grep -Fx -e "$stt_image" >/dev/null ||
  { echo "the rendered compose does not run $stt_image (does the fork's compose.demo.yml read CFT_STT_IMAGE?)" >&2; exit 1; }
# The up recreates stand containers and adds the overlay's, and it may do so before it fails: record the project's
# IDs again whatever the up said, so that block 13 can remove what is there, then let the block fail on the up.
up=0
clean up -d --no-build --pull never --wait --wait-timeout 300 || up=$?
(cd "$postiz" && deploy/stand/reset.sh --record "$state" --apply)
if [ "$up" != 0 ]; then
  echo "clean up failed with exit $up; the project is recorded, block 13 removes it" >&2
  exit "$up"
fi
test "$(curl -fsS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$CFT_PORT/api/")" = 200
test "$(curl -fsS -o /dev/null -w '%{http_code}' "http://127.0.0.1:$CFT_PORT/sim")" = 200
curl -sS -o /dev/null -D - "http://127.0.0.1:$CFT_PORT/cf/plan" | grep -i "frame-ancestors 'self'" >/dev/null
test "$(clean port cft-gateway 8080)" = "127.0.0.1:$CFT_PORT"
test "$(docker network inspect postiz-cf-clean_stand --format '{{.Internal}}')" = true
clean logs cft-seed | grep -F 'Web fixture user (ADMIN)' >/dev/null
clean exec -T cft-bot python -m content_factory.cli bot bind 7001 --tenant kolos \
  --token-ref CFT_DEMO_BOT_TOKEN --secret-token-ref CFT_DEMO_WEBHOOK_SECRET
clean restart cft-bot
bot=$(clean ps -q cft-bot)
for _ in $(seq 1 60); do
  [ "$(docker inspect --format '{{.State.Health.Status}}' "$bot")" = healthy ] && break
  sleep 2
done
test "$(docker inspect --format '{{.State.Health.Status}}' "$bot")" = healthy
clean logs --tail 5 cft-tick
```
<!-- /clean-install:7 -->

**8. Materials into the bot.** A synthetic photo (drawn here, no camera, no stock) with a caption, a synthetic voice
note ([examples/clean-install/materials](examples/clean-install/materials/README.md)), then "готово", which closes the
batch. The simulator turns each request into a real Telegram update for the bot. The block keeps the ID of each update in
`cf-clean.rc`: a second run sends nothing again and goes on waiting for the same updates. A send whose answer was lost
stays there as `unconfirmed`: the bot may already have that update, so the next run sends nothing and stops; remove the
install with block 13 and start a new one. The block waits for the bot's success reply after this "готово"
(`batch_finished` in `src/content_factory/bot/texts.py`, in any of its languages) and fails with the bot's answers when
only other replies, an error text included, came within the limit. Then it waits for the transcript of `cft-stt`: at
least two of the three key words of the note, whatever the case and the punctuation. Both limits are estimates from the
bot's constants with half as much again on top: about five minutes for the reply, about fifteen for the transcript.

<!-- clean-install:8 -->
```bash
. ./cf-clean.rc
mkdir -p materials
"$venv/bin/python" - materials/kolos-bread.jpg <<'PY'
import sys

from PIL import Image, ImageDraw, ImageOps

image = ImageOps.colorize(Image.linear_gradient("L").resize((1080, 1350)), black="#f6e7c8", white="#b9772f")
draw = ImageDraw.Draw(image)
draw.ellipse((190, 480, 890, 900), fill="#c98a3d", outline="#7a4a1c", width=12)
for x in (330, 470, 610, 750):
    draw.arc((x - 60, 560, x + 60, 820), 250, 290, fill="#f3d9a4", width=14)
image.save(sys.argv[1], "JPEG", quality=88)
PY
send() {  # NAME_update CURL-ARGS...: one update to the bot, sent once; records its ID and its message's (NAME_message)
  local name=$1 answer ids
  shift
  if [ "${!name:-}" = unconfirmed ]; then
    echo "$name is unconfirmed: the bot may already have this update, nothing is sent again; start a new install" >&2
    exit 1
  fi
  if [ -n "${!name:-}" ]; then echo "$name=${!name}: sent before"; return; fi
  echo "$name=unconfirmed" >> cf-clean.rc  # before the send: a lost answer must not lead to a second one
  answer=$(curl -fsS "$@" "http://127.0.0.1:$CFT_PORT/sim/inject")
  ids=$("$venv/bin/python" -c 'import json, sys
update = json.loads(sys.argv[1])["update"]
print(int(update["update_id"]), int(update["message"]["message_id"]))' "$answer")
  sed -i "s/^$name=unconfirmed\$/$name=${ids% *}\n${name%_update}_message=${ids#* }/" cf-clean.rc
  . ./cf-clean.rc
  echo "$name=${!name}"
}
send photo_update --form-string 'text=Свіжий житній хліб з печі' -F 'photo=@materials/kolos-bread.jpg;type=image/jpeg'
send voice_update -F "voice=@$factory/examples/clean-install/materials/voice.ogg;type=audio/ogg"
send close_update -H 'Content-Type: application/json' -d '{"text":"готово"}'
"$venv/bin/python" - "http://127.0.0.1:$CFT_PORT/sim/log?wait=0" "$close_message" <<'PY'
import json
import sys
import time
import urllib.request

from content_factory.bot.texts import TEXTS
from content_factory.bot.voice import VOICE_RUNTIME

# The reply that closes a batch ("Сбор материалов завершён. Готовлю пост."): the same phrase of every language.
success = {phrases["batch_finished"] for phrases in TEXTS.values()}
# The bot may transcribe the voice note before it answers: one transcription (90 s) and 90 s for everything else, x 1.5.
limit = int(1.5 * (VOICE_RUNTIME.total_seconds() + 90))
close = int(sys.argv[2])  # the log numbers the messages of both sides in one sequence: later answers have a higher ID
deadline = time.monotonic() + limit
while True:
    with urllib.request.urlopen(sys.argv[1], timeout=30) as reply:
        messages = json.load(reply)["messages"]
    answers = [m.get("text", "") for m in messages if m.get("side") == "bot" and m["id"] > close]
    finished = any(answer in success for answer in answers)
    if finished or time.monotonic() > deadline:
        for message in messages:
            print(f"{message.get('side')}: {message.get('text', '')[:120]}")
        if not finished:
            sys.exit(f"the bot did not answer 'готово' with the batch-finished reply within {limit} s (answers: {answers})")
        break
    time.sleep(2)
PY
voice_words="bread bakery morning"  # of the text in examples/clean-install/materials/README.md
printf '%s=%q\n' voice_words "$voice_words" >> cf-clean.rc
"$venv/bin/python" - "$state/factory-data/factory.sqlite3" "$voice_update" "$voice_words" <<'PY'
import re
import sqlite3
import sys
import time

from content_factory.bot.app import BotSettings
from content_factory.bot.ingress import RETRY_AFTER_S, VOICE_MAX_ATTEMPTS, VOICE_RETRY_STEP
from content_factory.bot.voice import VOICE_RUNTIME

db, update, words = sys.argv[1], int(sys.argv[2]), sys.argv[3].split()
# An estimate, not a bound: one failed download and its pause (60 s), every transcription up to its limit (3 x 90 s),
# the growing pauses between them (60 + 120 s), the wait for the bot's next round before each of these (4 x 2 s), and
# 60 s for the HTTP calls around them. Half as much again on top covers what the sum leaves out.
limit = int(1.5 * (RETRY_AFTER_S + VOICE_MAX_ATTEMPTS * VOICE_RUNTIME.total_seconds()
                   + sum(n * VOICE_RETRY_STEP.total_seconds() for n in range(1, VOICE_MAX_ATTEMPTS))
                   + (VOICE_MAX_ATTEMPTS + 1) * BotSettings.pump_interval + 60))
deadline = time.monotonic() + limit
while True:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        voice = con.execute("""SELECT u.media_error, u.asset_id, json_extract(a.data, '$.transcript'), u.voice_attempts
                               FROM ingress_update u LEFT JOIN asset a ON a.id=u.asset_id AND a.tenant_slug=u.tenant_slug
                               WHERE u.tenant_slug='kolos' AND u.kind='voice' AND u.bot_id='7001' AND u.update_id=?""",
                            (update,)).fetchone()
    finally:
        con.close()
    if voice and voice[0]:
        sys.exit(f"the voice note was not transcribed: {voice[0]}")
    if voice and voice[1]:
        transcript = voice[2] or ""
        heard = set(re.findall(r"\w+", transcript.casefold()))
        if len(heard.intersection(words)) < 2:
            sys.exit(f"the transcript has fewer than two of the words {words}: {transcript!r}")
        print(f"voice transcript: {transcript}")
        break
    if time.monotonic() > deadline:
        sys.exit(f"no transcript of the voice note within {limit} s "
                 + (f"({voice[3]} attempts)" if voice else f"(the bot stored no voice note of kolos in update {update})"))
    time.sleep(2)
PY
```
<!-- /clean-install:8 -->

**9. The curator.** It runs on this host, not in a container: bubblewrap inside a container needs privileges. `kolos`
uses its offline curator ([curator.yaml](examples/tenants/kolos/curator.yaml)): no login, no key, no network, the same
runner, jail and contract v2 as a model curator. To use a model, replace `command` and `env_allow` in
`state/tenants/kolos/curator.yaml` (see `tenants/wwg/curator.yaml`) and drop `input_files`. `drain` takes the closed
batch, runs the curator once and writes the slot; the loop waits until the bot has stored the photo.

<!-- clean-install:9 -->
```bash
. ./cf-clean.rc
command -v bwrap >/dev/null || { echo "bubblewrap (bwrap) is required on the host" >&2; exit 1; }
slot=
for _ in $(seq 1 24); do
  cf curator drain --tenant kolos --facts "$state/tenants/kolos/facts.json" \
    --bot-media-dir "$state/factory-data/bot-media"
  slot=$(cf status --tenant kolos | awk 'NR == 1 {print $1}')
  [ -n "$slot" ] && break
  sleep 5
done
test -n "$slot"
printf '%s=%q\n' slot "$slot" >> cf-clean.rc
cf status --tenant kolos
```
<!-- /clean-install:9 -->

**10. Approval in the admin.** The offline curator plans the first free working day after today (it skips Friday and
Saturday), so its slot would publish days after this run. The operator first moves the slot five minutes ahead: a new
version, approval cleared, the DRAFT follows on the next mirror pass. Then the approver signs in to Postiz as the
fixture web user, opens "Factory" and approves the card; `scripts/approve_via_admin.py` makes exactly the browser's
requests. The audit row says `via=admin`.

<!-- clean-install:10 -->
```bash
. ./cf-clean.rc
# The same call an edit of the slot makes: new version, approval cleared. The time must be in the future.
cf slot move "$slot" --tenant kolos --at "$(date -u -d '+5 minutes' '+%Y-%m-%dT%H:%M:00+00:00')"
(
  cd "$postiz"
  umask 077
  python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["web_password"])' \
    deploy/stand/fixtures/identity.json > "$state/web-password"
)
email=$(cd "$postiz" && python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["web_email"])' \
  deploy/stand/fixtures/identity.json)
"$venv/bin/python" "$factory/scripts/approve_via_admin.py" --base "http://127.0.0.1:$CFT_PORT" --email "$email" \
  --password-file "$state/web-password" --slot "$slot" --tenant kolos
```
<!-- /clean-install:10 -->

**11. The DRAFT and the publication.** `cft-tick` mirrors the slot into Postiz as a DRAFT (the factory keeps its Postiz
ID in `postiz_draft`). At the slot's time it promotes the DRAFT; the Postiz worker asks the factory policy API, sends
the post to the provider stub and reports the release; the next tick reads it back. The block waits up to ten minutes
past the slot's time and ends green only when the delivery is `published` and the slot also has its `postiz_draft` row
with a Postiz post ID: a publication that did not pass through the DRAFT fails the block.

<!-- clean-install:11 -->
```bash
. ./cf-clean.rc
"$venv/bin/python" - "$state/factory-data/factory.sqlite3" "$slot" <<'PY'
import sqlite3
import sys
import time
from datetime import datetime, timezone

db, slot = sys.argv[1:3]


def row(sql):
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        return con.execute(sql, (slot,)).fetchone()
    finally:
        con.close()


DRAFT = "SELECT post_id FROM postiz_draft WHERE tenant_slug='kolos' AND slot_id=? AND post_id IS NOT NULL AND post_id != ''"
at = datetime.fromisoformat(row("SELECT at FROM slot WHERE tenant_slug='kolos' AND id=?")[0])
deadline = time.monotonic() + max(0, (at - datetime.now(timezone.utc)).total_seconds()) + 600
draft = None
while True:
    if draft is None:
        found = row(DRAFT)
        if found:
            draft = found[0]
            print(f"DRAFT in Postiz: {draft}", flush=True)
    delivery = row("SELECT state, error FROM delivery WHERE tenant_slug='kolos' AND slot_id=? ORDER BY created_at DESC")
    if delivery and delivery[0] == "published":
        if draft is None:  # the row may have appeared between the two reads above
            found = row(DRAFT)
            draft = found[0] if found else None
        if draft is None:
            sys.exit("delivery published, but the slot has no postiz_draft row with a Postiz post ID: "
                     "the post did not go through the Postiz DRAFT")
        print(f"published at {datetime.now(timezone.utc).isoformat(timespec='seconds')} (DRAFT {draft})")
        break
    if delivery and delivery[0] in ("failed", "unknown", "missed"):
        sys.exit(f"delivery {delivery[0]}: {delivery[1]}")
    if time.monotonic() > deadline:
        sys.exit(f"no publication 10 minutes after {at.isoformat()} (DRAFT {draft}, delivery {delivery})")
    time.sleep(5)
PY
```
<!-- /clean-install:11 -->

**12. The receipt.** The stub's `/receipts` lists every message it accepted; `cf status` shows the delivery with its
external IDs (`release_id` is the stub's message ID); the audit row of the approval says `via=admin`. `demo` has no
Postiz channel and must have no DRAFT and no Postiz post. The block prints all of it and fails unless the stub holds
exactly one receipt with a message ID, the slot's current version was approved `via=admin`, and `demo` has 0 Postiz
rows.

<!-- clean-install:12 -->
```bash
. ./cf-clean.rc
# The fake keeps receipts in memory: the overlay recreated cft-fake after the smoke of reset.sh, so the list holds
# this run's publication alone.
receipts=$(clean exec -T cft-bot python - <<'PY'
import json
import ssl
import urllib.request

context = ssl.create_default_context(cafile="/run/cft-tls/ca.pem")
with urllib.request.urlopen("https://cft-fake/receipts", context=context, timeout=10) as reply:
    print(json.dumps(json.load(reply), ensure_ascii=False))
PY
)
printf '%s\n' "$receipts"
cf status --tenant kolos
RECEIPTS=$receipts "$venv/bin/python" - "$state/factory-data/factory.sqlite3" "$slot" <<'PY'
import json
import os
import re
import sqlite3
import sys

db, slot = sys.argv[1:3]
sent = json.loads(os.environ["RECEIPTS"]).get("receipts") or []
if len(sent) != 1 or not re.fullmatch(r"[0-9]+", str(sent[0].get("message_id", ""))):  # a Telegram message ID
    sys.exit(f"expected exactly one receipt with a message_id in the stub, found {len(sent)}: {sent}")
if sent[0].get("method") != "sendPhoto":  # the post of kolos carries a photo
    sys.exit(f"the receipt was made by {sent[0].get('method')!r}, expected 'sendPhoto'")
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
# The receipt is the one of this slot: its delivery's release_id is the stub's message ID.
releases = [json.loads(ids or "{}").get("release_id") for (ids,) in con.execute(
    "SELECT external_ids FROM delivery WHERE tenant_slug='kolos' AND slot_id=?", (slot,))]
if [str(r) for r in releases] != [str(sent[0]["message_id"])]:
    sys.exit(f"the slot's delivery release_id {releases} is not the receipt's message_id {sent[0]['message_id']}")
current = con.execute("SELECT version, approved_version FROM slot WHERE tenant_slug='kolos' AND id=?", (slot,)).fetchone()
approvals = con.execute("""SELECT at, json_extract(details, '$.via'), json_extract(details, '$.version'),
                                  json_extract(details, '$.actor')
                           FROM event_log WHERE tenant_slug='kolos' AND slot_id=? AND event='slot_approved'
                           ORDER BY at""", (slot,)).fetchall()
for at, via, version, actor in approvals:
    print("approved", at, slot, f"version={version}", f"via={via}", actor)
if current is None or current[0] != current[1] or not any(via == "admin" and str(version) == str(current[0])
                                                         for _, via, version, _ in approvals):
    sys.exit(f"no approval via=admin of the current version of slot {slot} (version, approved_version: {current})")
demo = con.execute("""SELECT (SELECT count(*) FROM postiz_draft WHERE tenant_slug='demo')
                           + (SELECT count(*) FROM postiz_post WHERE tenant_slug='demo')""").fetchone()[0]
print(f"demo Postiz rows: {demo}")
if demo != 0:
    sys.exit(f"tenant demo has {demo} Postiz rows, expected 0")
print(f"receipt message {sent[0]['message_id']}, approved via=admin at version {current[0]}, demo untouched")
PY
```
<!-- /clean-install:12 -->

**13. Teardown.** `reset.sh --teardown` removes exactly the containers, volumes and networks recorded in
`state/objects.json`, by ID, and refuses (changing nothing) when the install differs from the record. Then the speech
image of block 4 goes: its own tag, and only while that tag still names the image this install built. The other images
and the install directory stay; remove the directory yourself.

<!-- clean-install:13 -->
```bash
. ./cf-clean.rc
# Removes exactly the IDs recorded in block 7, never by label or name; a dry run first prints what it will remove.
if [ -f "$state/objects.json" ]; then
  (cd "$postiz" && deploy/stand/reset.sh --teardown "$state")
  (cd "$postiz" && deploy/stand/reset.sh --teardown "$state" --apply)
else
  echo "no $state/objects.json: the install stopped before its containers were recorded"
fi
# By tag, never by ID and never with --force: the same image under another project's tag stays.
if [ -n "${stt_image:-}" ]; then
  present=$(docker image ls -q "$stt_image")  # empty: no such image; a daemon that does not answer fails the block
  if [ -n "$present" ]; then
    found=$(docker image inspect --format '{{.Id}}' "$stt_image")
    [ "$found" = "${stt_image_id:-}" ] ||
      { echo "$stt_image is now $found, this install built ${stt_image_id:-nothing}: left alone" >&2; exit 1; }
    docker image rm "$stt_image"
  fi
fi
```
<!-- /clean-install:13 -->

### Clean install check script

`scripts/clean-install-check.sh --postiz-src <bundle or URL>` repeats the blocks above on a fresh root and checks the
result. Nothing of the caller's environment reaches the install:

- Preflight, before anything starts: the Shabbat window through `content_factory.shabbat`, with the places file that
  block 6 installs (a host without its own file passes), for the whole run horizon (default 180 minutes, `--horizon`): window open or near prints `HOLD` and exits 10; then the port (not 4007, 4017,
  4027 or 4047, and free); then the voice fixture (OGG Opus, under 100 KB); then the host, one line naming the first requirement it lacks (Linux amd64; git, curl,
  `ss`, `openssl`; rootful Docker on `/var/run/docker.sock` with Compose v2 and buildx; python3 3.12 or newer with
  `venv`; `/usr/bin/python3` with the system tzdata; bubblewrap that starts a jail); then 25 GB free next to the root
  and in the Docker root.
- The root is `mktemp -d` under `/var/tmp` (`--root-parent`) with `home/`, `work/` and `state/`. Each block runs from the
  root under `env -i HOME=$root/home PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 bash --noprofile --norc -euo
  pipefail`; only block 1 also gets the inputs. The factory source defaults to a bundle of this checkout's `HEAD`.
  A relative `--postiz-src`, `--factory-src` or `--dist-cache` is read against the directory you run the script from.
  The blocks see an empty home: a private source goes in as a bundle file, not as a URL with credentials.
- Gates: the README of the factory clone has the same blocks; no author path in either clone (the home directory of
  any user counts, Linux or macOS style, not only the caller's; the list and its exceptions are in
  `scripts/clean-install-allow.txt`);
  before block 7 every bind of `docker compose config` lies under the root (only the bind list is kept, never the
  config, which holds the install's secrets); at the end no credential file in `home/`.
- Checks: exactly one receipt in the stub, with a message ID; the delivery of the slot is `published` and `cf status`
  shows, under the slot's own line, a `release_id` equal to the receipt's message ID (a missing ID never matches);
  the approval audit says `via=admin` for the slot's current version; `demo` has no Postiz row; the voice
  note that block 8 sent (found by its update ID) has a transcript with its key words, the slot was made by the curator
  job of that note's batch, and the transcript is in the notes of that job.
- Without `--keep` it then runs block 13 and removes only its own root; with `--keep` the install stays up, for a
  recording. It never names another Compose project.

It prints one line, `PASS curator=offline voice=ok dist=build t=<seconds>s` (exit 0) or `FAIL <step> <reason>`
(exit 1). Voice is part of every run: a missing fixture fails the preflight, a missing transcript fails step `bot`, a
transcript that did not reach the curator fails `check-voice`. `dist=cache` appears only when `build.sh` reported that it reused the dist cache; an empty or stale cache
gives `dist=build`. The logs of every block are in `<root>/check/logs`; a failed run keeps the root.

## CLI

Global options precede the command. `--db` / `CF_DB` defaults to `.cf/content_factory.sqlite3`;
`--tenants-root` / `CF_TENANTS_ROOT` defaults to `tenants`. `cf --help`, `cf COMMAND --help` and `cf --version` work on
any machine; the commands themselves need the places file below.

### Shabbat of the installation

A new installation names the places whose Shabbat holds everything it does, on top of each tenant's own places:

```sh
sudo install -D -m 0644 examples/platform/places.json /etc/content-factory/platform/places.json
```

Edit the copy: `{"schema": 1, "places": [{"name", "lat", "lon", "tz"}]}`, at least one place, unique names, no other
fields. `CF_PLATFORM_PLACES` names another path. The file is read on every check, so a replaced file counts at once and
needs no restart; put the new file next to the old one and rename it over. A container mounts the directory, not the
file. While the file is missing or broken, `cf`, the policy API, the bot and the admin do not start, and a process that
already runs denies every action with `error_no_baseline`. There is no switch that turns this off. `cf health` still
runs: it shows the names and the sha256 of the list, or the fault and exit code 1. Rules: [docs/shabbat.md](docs/shabbat.md).

### Commands

```sh
cf tenant validate tenants/demo/tenant.yaml
cf db migrate
cf slot add --tenant demo --at '2026-10-26T10:00:00+02:00' --kind post \
  --channels demo-feed --caption 'A caption' --media ./photo.jpg --media ./second.jpg
cf approver add --tenant demo --actor tg:12345
cf approver list --tenant demo
cf slot approve SLOT_ID --tenant demo --actor tg:12345
cf slot move SLOT_ID --tenant demo --at '2026-10-27T10:00:00+02:00'
cf slot cancel SLOT_ID --tenant demo
cf tick --tenant demo
cf status --tenant demo
```

`--channels` accepts comma-separated channel IDs. Repeat `--media` for local paths or HTTP(S) URLs.
Times must contain a UTC offset. Cancel stops unsent channels and retains published objects and their ledger.
Approval/cancel infer the tenant from the globally unique slot ID if `--tenant` is omitted. Approval needs an
`--actor` that was registered with `cf approver add` for that tenant; the CLI records it with `via=cli`. This local
operator CLI is not an authentication service: whoever can write the database can register an approver.

## Configuration and admission

`tenants/<slug>/tenant.yaml` uses `schema_version: 1`; unknown fields, invalid timezones, malformed hours,
missing/escaping policy files, duplicate channels and incompatible publishers fail validation.
Languages use lists for `content` and `contributors` and a string for `ops`.
Secrets are environment variable references such as `secret_ref: FOUNDATION_TELEGRAM_TOKEN`, never tokens in YAML.
The `dry` publisher accepts the same config shape but does not read its secret reference.

Platform tenancy fields are required (see `examples/tenants/demo/tenant.yaml`): `kind` (`ministry`, `charity` or
`commerce`), a non-empty `shabbat_locations` list (`name`, `lat`, `lon`, `tz`; an empty list stops startup, Shabbat is
not optional; the platform adds the places of [the installation](#shabbat-of-the-installation) itself), and an explicit `active_publisher` per channel (`factory`, `legacy_yourhelp` or `legacy_autopost`).
`active_publisher` only seeds a channel at first registration; afterwards the database is authoritative and the factory
sends nothing on a channel it does not own. A `commerce` tenant also needs `approval.mode: manual` and
`facts_ref`/`facts_version`. `schedule.per_channel_caps` limits posts per channel and local day.
Members, bot bindings, ingress updates and Postiz attempts live in migration 003; bot and ingress tables are
bot-scoped rather than tenant-scoped, and tenancy is attached through `bot_binding_tenant`.

`admit(slot, tenant, existing)` is pure and returns `[]` or human-readable violations. Working hours and weekly
blackout are start-inclusive/end-exclusive in the tenant's IANA timezone. Hours can cross midnight;
`["00:00", "24:00"]` means all day. Daily caps count slots per kind, once across their channels.
Minimum gaps apply between all publication kinds and use elapsed UTC time across DST changes.
Multiple images/videos in a `post` require the channel's `carousel` capability.
Manual approval, or a kind-specific approval requirement, binds to the exact slot version.
`Store.revise()` increments the version and clears approval; slots with an existing delivery cannot be revised.
Approval stores the actor, the channel it came through (`bot|admin|grant|cli`) and a one-time nonce in the
append-only `approval` table, and pins a hash v2 of the final publish payload: per channel the text, the full channel
configuration (integration id, settings), the digests of the ordered media, the kind and the publish time to the minute.
The format and the card/nonce flow are in [docs/approval.md](docs/approval.md). Only an approver of the tenant can
approve; a commerce tenant never accepts `via=grant`. Local files store their SHA-256 and size at ingest/approval and
are checked again before upload. Before each request, content, target or approval-record changes reset approval.
URL media pins the URL and metadata, **not the bytes behind the URL**; use immutable URLs for approved derivatives.
Remote media is not downloaded for integrity checks.
`schedule.max_lateness_minutes` defaults to 180. Older slots with unsent channels become `missed`, appear in
`cf status`, and require a new slot; existing accepted/published objects remain in the delivery journal.
Python's `tzdata` dependency supplies IANA timezones even when the host has no timezone database.

Sunset blackout uses the offline [NOAA solar equations](https://gml.noaa.gov/grad/solcalc/solareqns.PDF),
from Friday sunset minus `margin_before_min` to Saturday sunset plus `margin_after_min`.
These are approximate astronomical sunsets with standard refraction, not a religious calendar service.
At polar coordinates without a sunset, admission fails closed. Tests cover Kyiv, Charlotte, UTC date rollover,
and the spring/autumn DST changes in Kyiv and New York.

The Markdown policy is required and available for future curator work. Phase 1 does not interpret prose as
executable rules or check consent/content facts; deterministic rules come from the validated YAML.

## Storage and delivery semantics

Plain SQL in `migrations/NNN_*.sql` is applied in order with checksums and a transaction per migration.
Migrations ship inside the wheel. SQLite uses WAL, foreign keys and a database-wide POSIX file lock for ticks
and pending migrations. An already migrated database needs no file lock for CLI reads or mutations, so cancel
works while a tick is in an HTTP call. CLI writes use short SQLite transactions. Every table has
`tenant_slug NOT NULL`; all domain links use composite tenant FKs.
`schema_migrations` is global metadata with reserved scope `__schema__`.
Migration 002 retains the delivery/part/event ledger and clears legacy approvals that had no content hash.
Migration 004 clears every approval made under hash v1 (the payload changed) and adds `approver`, `approval_nonce`
and `approval`; slots must be approved again after upgrading.

A committed `submitting` delivery with a unique key is written **before** the adapter's first HTTP request.
The `(tenant, slot, channel)` fence also prevents a later version from silently republishing the same slot.
Every returned message/story/media ID is checkpointed as a part as soon as it is known, including IDs from
an incomplete multi-request publication. Event records and checkpoints commit atomically.

- `accepted` means the provider accepted asynchronous work, not that a social object is live.
- `published` is terminal and is never resent.
- A timeout, connection loss, malformed response or ambiguous server error becomes `unknown`.
- An interrupted `submitting` fence becomes `unknown` on the next tick.
- `failed`, `unknown`, `accepted` and `published` deliveries are never automatically submitted again.
- An explicit rate-limit rejection without public parts becomes `deferred` with a persisted `next_attempt_at`.
  A due retry retains the unique fence, increments attempts, rechecks all policy and restages private uploads.
  If earlier steps already produced public parts, the delivery stays `unknown` and is never replayed.
- A refusal by our own gate (Shabbat, approval, limits) after the fence also becomes `deferred`, due at the next tick,
  when the delivery has no external ID and no part. With either of them it becomes `unknown`.
- Tick reconciles `accepted`/`unknown` through read-only adapter hooks when it can identify the external job.
  Telegram lost responses and Meta responses without final IDs need manual verification. No ID is invented.
  A failed reconciliation read records an event and preserves the delivery state and original error.

Admission runs at actual send time, against attempted publication history, before **each HTTP request**.
Attempted/uncertain/failed slots conservatively consume caps and gaps; queued slots do not deadlock one another.
Read-only reconciliation also respects blackout. If blackout or cancellation interrupts a sequence, known parts
remain in the journal and the delivery stays uncertain. A remote job already accepted may finish independently;
the factory cannot recall it by applying a later blackout.

A verified failed publication can be replaced by a new slot after operator review. There is deliberately no
blind retry or manual resolution CLI in phase 1. Inspect `cf status` and the journal before replacing a slot.

## Publisher adapters

All requests use synchronous `httpx`, explicit 30-second timeouts, no transport retries, and no redirect following
in the scheduler. Errors are typed exceptions. Provider errors omit request bodies, credentials and token-bearing
URLs. Inject an `httpx.Client`, gate and checkpoint callback for tests or embedding; use tick for journaled sends.

| Adapter | Implemented | Configuration / limits |
| --- | --- | --- |
| `dry` | Log and record a deterministic fake published part | No credentials or network |
| `telegram` | Text, photo, video, mixed albums, deletion of each message | `tg_channel`; bot token in `secret_ref`; `external_id` is chat ID |
| `meta` | FB text/photos/carousel, feed video, three-phase Reels and video Stories, photo Stories; IG image/carousel/Reel/Story with bounded status polling; reconcile and delete | `fb_page` or FB-linked `ig`; Page token in `secret_ref`; `CF_META_GRAPH_VERSION` defaults to `v25.0` |
| `postiz` | File/URL upload, create a DRAFT and promote it with `PUT status` for one integration (date unchanged), read state and release IDs; see `docs/postiz.md` | `CF_POSTIZ_URL=https://your-host`; org key in `secret_ref`; `external_id` is integration ID |

Telegram albums require 2-10 items; one item uses `sendPhoto`/`sendVideo`. Captions over 1024 characters are
sent first as separate plain-text messages (split at 4096). Every message ID is recorded. Video dimensions and
duration use stored metadata or local `ffprobe` when available. Remote media is not probed over the network.

Meta video upload sessions and IG containers are checkpointed before proceeding. IG defaults to five polls at
60-second intervals; exhaustion stops with `unknown`. FB video upload/finish returns `accepted`; reconciliation
requires explicit publication status, rather than treating a merely processed video as published. IG Reel/Story
uses one media item per slot; FB supports multiple stories and records each part. Meta URL-based photo/IG uploads
need externally accessible publishing derivatives. This package does not expose local originals publicly.

Postiz uses `/api/public/v1` and `Authorization: <key>` without `Bearer`, as in the
[Public API contract](https://docs.postiz.com/public-api/posts/create). `PUBLISHED` requires a `releaseId`;
`ERROR` maps to failed; unrecognized states remain unknown. FB Reels require the direct Meta adapter.
The scheduler persists a token bucket shared by Postiz URL and org key, including key aliases. Set
`CF_POSTIZ_API_LIMIT` to the server's `API_LIMIT` (fallback `API_LIMIT`, default 30 requests/hour).
The bucket permits one initial request, then refills at that hourly rate; it defers rather than sleeping.
Only `POST /posts` consumes this budget. Provider `Retry-After` also postpones the whole org bucket.
Optional non-secret `channel.settings` passes provider DTO fields through to Postiz. For example, YouTube needs
`title` and `type`; TikTok needs its provider settings including `content_posting_method: DIRECT_POST`.
Postiz's DELETE API removes the internal schedule, not a published social object, so `delete(part)` explicitly
raises `UnsupportedOperation` in that adapter.

## Verification and scope

```sh
python -m pip install -e '.[dev]'
pytest -q
```

The suite mocks HTTP with respx and rejects unregistered requests. It covers policy boundaries, tenant FKs,
migrations/rollback, versioned approval, durable partial sends, timeout recovery, lock exclusion, adapters and CLI.
**No real social API publication has been tested.** App permissions, provider-specific media requirements and
production smoke tests remain deployment work. This is a deterministic core, not a production service yet.

AI curator, ingress bot, admin UI, OAuth onboarding, media rendering, private object storage, webhook processing,
notifications, automatic retries and operator reconciliation UI are outside phase 1. No fake implementation of
these features is exposed. See [DEBT.md](DEBT.md) for follow-up work.

## License

MIT. Postiz is a separate AGPL-3.0 project used through its public API, not modified or bundled.
