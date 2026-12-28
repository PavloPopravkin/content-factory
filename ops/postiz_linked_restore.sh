#!/usr/bin/env bash
# Restore SQL History of a backup generation together with the Visibility snapshot in one closed stack, then write the
# receipt that ops/postiz-gate/before-caddy.sh asks for. S2 only, prod Postiz is only read. The last line is the receipt.
# Usage: postiz_linked_restore.sh <backup generation directory> <Visibility receipt>
# temporal_restore_linked.py checks both paths and does the work: no network, a read-only repository, own labels.
set -euo pipefail
umask 077
export LC_ALL=C DOCKER_HOST=unix:///var/run/docker.sock
unset DOCKER_CONTEXT
[[ $# == 2 && $1 == /* && $2 == /*/receipt-*.json ]] || {
  echo 'usage: postiz_linked_restore.sh <backup generation directory> <Visibility receipt>, absolute paths' >&2
  exit 2
}
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
readonly capture=$1 witness=$2
readonly output=${witness%/*}

# The containers of prod Postiz: a restore must not replace or restart any of them.
neighbours() {
  docker inspect --type container --format '{{.Name}} {{.Id}} {{.State.Running}} {{.State.StartedAt}}' \
    postiz postiz-postgres postiz-redis temporal temporal-postgresql temporal-elasticsearch
}

launch=$(date -u +%Y%m%dT%H%M%SZ)
stem=$output/content-factory-linked-$launch
before=$(neighbours)
# What is restored, by content: the paths in the receipt could name other files later.
inputs() { sha256sum -- "$capture/temporal-temporal.dump" "$witness"; }
sums=$(inputs)
set -o noclobber
rc=0
HEAVY_WAIT=150 heavy python3 -B temporal_restore_linked.py --sql-generation "$capture" --visibility-receipt "$witness" \
  > "$stem.stdout" 2> "$stem.stderr" || rc=$?
after=$(neighbours)
[[ $after == "$before" ]] || { echo 'STOP: a container of prod Postiz changed during the restore' >&2; exit 1; }
[[ $(inputs) == "$sums" ]] || { echo 'STOP: the backup changed during the restore' >&2; exit 1; }
[[ $rc == 0 ]] || { echo "STOP: the linked restore failed, see $stem.stderr" >&2; exit "$rc"; }

python3 -B - "$stem" "$launch" "$capture" "$witness" "$sums" <<'PY'
import datetime
import hashlib
import json
from pathlib import Path
import sys
stem, start, capture, witness, sums = sys.argv[1:]
history_sha256, visibility_receipt_sha256 = (line.split()[0] for line in sums.splitlines())
result = json.loads(Path(stem + ".stdout").read_text())
counts = {key: result[key] for key in ("visibility_docs", "listed", "described")}
if any(type(count) is not int or count <= 0 for count in counts.values()):
    raise SystemExit(f"STOP: the linked restore proves nothing: {counts}")
result.update(
    status="verified_linked_temporal",
    history_generation=capture,
    history_sha256=history_sha256,
    visibility_receipt_sha256=visibility_receipt_sha256,
    visibility_receipt=witness,
    started_at=start,
    confirmed_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
    runner_sha256=hashlib.sha256(Path("temporal_restore_linked.py").read_bytes()).hexdigest(),
)
with open(stem + ".json", "x") as stream:
    json.dump(result, stream, sort_keys=True)
    stream.write("\n")
print(f"visibility={counts['visibility_docs']} list={counts['listed']} describe={counts['described']}")
print(stem + ".json")
PY
