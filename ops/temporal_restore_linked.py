#!/usr/bin/env python3
"""Verify a linked Temporal restore from the two Postiz component receipts."""

import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

import temporal_restore_rehearsal as rehearsal


SQL_ROOT = rehearsal.BACKUPS / "postiz"
PLAN_ROOT = rehearsal.BACKUPS / "postiz-es-plan"
REPO_ROOT = rehearsal.BACKUPS / "postiz-es-repo"
ARCHIVE = "temporal-temporal.dump"
INDEX = "temporal_visibility_v1_dev"
REPOSITORY = "postiz_visibility"
NAMESPACE = "default"
MAX_DOCS = 1000  # The Visibility measure rejects a full page of this size.
STAMP = r"[0-9]{8}T[0-9]{6}Z"
# The journals of server-root's postiz-es-rollout.py and postiz-es-snapshot.py, with the snapshot times each repeats.
JOURNALS = {"run": ("start", "end"), "snaprun": ()}
STATUSES = ("running", "completed", "failed", "canceled", "terminated", "continuedasnew", "timedout")
require = rehearsal.require


def private_dir(path, device, owner):
    info = path.lstat()
    require(path.resolve(strict=True) == path and stat.S_ISDIR(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o700 and info.st_dev == device
            and info.st_uid == owner, "invalid-private-directory")
    return info


def open_private(path, device):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    file = os.fdopen(fd, "rb")
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_dev == device
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1
                and info.st_uid == os.geteuid() and info.st_size > 0, "invalid-private-file")
    except BaseException:
        file.close()
        raise
    return file


def read_private(path, device):
    with open_private(path, device) as file:
        data = file.read(8 * 1024**2 + 1)
    require(len(data) <= 8 * 1024**2, "oversized-evidence-file")
    return data


def checksums(data):
    entries = {}
    for line in data.decode("ascii").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([a-z0-9A-Z._-]+)", line)
        require(match is not None, "invalid-checksum-line")
        digest, name = match.groups()
        require(name not in entries, "duplicate-checksum-entry")
        entries[name] = digest
    return entries


def timestamp(value):
    parsed = datetime.datetime.fromisoformat(value)
    require(parsed.utcoffset() == datetime.timedelta(0), "invalid-evidence-timezone")
    return parsed


def parse_sql(receipt, generation, digest):
    require(type(receipt["version"]) is int and receipt["version"] == 1
            and receipt["generation"] == generation and receipt["status"] == "verified_partial"
            and receipt["complete_restore"] is False
            and receipt["capture_consistency"] == "independent_capture_intervals", "invalid-sql-receipt")
    history = receipt["components"]["temporal_history"]
    capture, verification = history["capture"], history["verification"]
    require(history["scope"] == "Temporal History PostgreSQL database"
            and history["artifacts"] == [{"path": ARCHIVE, "sha256": digest}]
            and capture["status"] == "captured" and verification["status"] == "verified"
            and verification["check"] == "pg_restore_nonempty_schema", "invalid-history-component")
    start, end = (timestamp(capture[key]) for key in ("started_at", "finished_at"))
    verified_start, verified_end = (timestamp(verification[key]) for key in ("started_at", "finished_at"))
    require(start <= end <= verified_start <= verified_end, "invalid-history-interval")
    return start, end


def parse_visibility(receipt, journal, path, stamp):
    snapshot = receipt["snapshot"]
    final_path = str(path.with_name(f"final-{stamp}.json"))
    require(receipt["component"] == "temporal_visibility" and receipt["status"] == "restored"
            and receipt["full_t02"] is False and receipt["repository"]["host"] == str(REPO_ROOT)
            and receipt["repository"]["name"] == REPOSITORY, "invalid-visibility-receipt")
    kind = journal["kind"]
    require(kind in JOURNALS and receipt["journal"] == str(path.with_name(f"{kind}-{stamp}.json"))
            and journal["ts"] == stamp
            and journal["states"][-1] == "receipt" and journal["receipt"] == str(path)
            and journal["window"] == receipt["window"]
            and journal["final_measure"] == receipt["measures"]["final_measure"] == final_path,
            "visibility-journal-mismatch")
    require(snapshot["name"] == journal["snapshot"] == f"vis-{stamp.lower()}"
            and snapshot["uuid"] == journal["snapshot_uuid"]
            and re.fullmatch(r"[A-Za-z0-9_-]{22}", snapshot["uuid"])
            and snapshot["indices"] == [INDEX] and complete_shards(snapshot["shards"])
            and all(snapshot[edge] == journal[f"snapshot_{edge}"] for edge in JOURNALS[kind]),
            "invalid-snapshot-receipt")
    window_start, window_end = map(timestamp, receipt["window"])
    snapshot_start, snapshot_end = map(timestamp, (snapshot["start"], snapshot["end"]))
    require(window_start <= snapshot_start <= snapshot_end < window_end, "snapshot-outside-window")
    return snapshot, snapshot_end, window_end, Path(final_path)


def complete_shards(shards):
    return (all(type(shards[k]) is int for k in ("total", "successful", "failed"))
            and rehearsal.good_shards(shards))


def status(value):
    if type(value) is int and 1 <= value <= len(STATUSES):
        return STATUSES[value - 1]
    require(isinstance(value, str), "invalid-workflow-status")
    normalized = value.upper().removeprefix("WORKFLOW_EXECUTION_STATUS_").lower().replace("_", "")
    require(normalized in STATUSES, "invalid-workflow-status")
    return normalized


def execution(workflow, run, state):
    require(isinstance(workflow, str) and workflow and "\0" not in workflow, "invalid-workflow-id")
    return workflow, rehearsal.validate_run_id(run), status(state)


def execution_set(rows):
    rows = list(rows)
    require(len({row[:2] for row in rows}) == len(rows), "duplicate-execution-pair")
    return set(rows)


def visibility_execution(workflow, run, state):
    require(isinstance(state, str), "invalid-visibility-status")
    execution(workflow, run, state)
    # Preserve the exact ES triple for the comparison across capture times.
    return workflow, run, state


def parse_measure(measure, snapshot_end, window_end):
    require(snapshot_end <= timestamp(measure["taken_at"]) <= window_end, "final-measure-outside-window")
    es_docs = measure["elasticsearch"]["docs"]
    temporal = measure["temporal"][NAMESPACE]
    count, running_rows = temporal["count"], temporal["running"]
    require(isinstance(es_docs, list) and 0 < len(es_docs) < MAX_DOCS
            and isinstance(running_rows, list) and 0 < len(running_rows)
            and type(count) is int and len(running_rows) <= count <= len(es_docs),
            "invalid-reference-counts")
    require(all(isinstance(row, list) and len(row) == 3 for row in es_docs),
            "invalid-visibility-reference-row")
    docs = execution_set(visibility_execution(*row) for row in es_docs)
    running = execution_set(execution(row["workflow_id"], row["run_id"], row["status"])
                            for row in running_rows)
    require(all(row[2] == "running" for row in running), "invalid-reference-executions")
    return docs, running, count


class PrivateCommandError(rehearsal.CommandError):
    pass


class PrivateDocker(rehearsal.Docker):
    def call(self, *args, timeout=38, cleanup=False, stdin=None, stdout=None):
        if not cleanup:
            timeout = min(timeout, self.deadline - time.monotonic())
            require(timeout > 0, "docker-budget-expired")
        if args[:2] == ("container", "create"):
            log = args.index("--log-driver")
            require(args[log:log + 8] == ("--log-driver", "local", "--log-opt", "max-size=5m",
                                          "--log-opt", "max-file=1", "--log-opt", "compress=false"),
                    "unexpected-stack-log-settings")
            args = (*args[:log], "--log-driver", "none", *args[log + 8:])
        code = "-".join(args[:2])  # Docker object and verb only.
        try:
            result = subprocess.run([*self.prefix, *args], timeout=timeout, check=False,
                                    env=rehearsal.PROCESS_ENV, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL if stdin is None else stdin,
                                    stdout=subprocess.PIPE if stdout is None else stdout)
        except subprocess.TimeoutExpired:
            raise PrivateCommandError(f"docker-{code}-timeout") from None
        except OSError:
            raise PrivateCommandError(f"docker-{code}-unavailable") from None
        if result.returncode:
            raise PrivateCommandError(f"docker-{code}-exit-{result.returncode}")
        return result.stdout.decode("utf-8").strip() if stdout is None else None


def start_es(stack, repository):
    stack.es = stack.start("es", rehearsal.ES_IMAGE, "1g", [
        "--user", "1000:0", "--ulimit", "nofile=65536:65536",
        "--tmpfs", "/usr/share/elasticsearch/data:rw,size=192m,uid=1000,gid=0,mode=0700",
        "--mount", f"type=bind,src={REPO_ROOT},dst=/snapshots,readonly,bind-propagation=rprivate,bind-recursive=readonly",
        *rehearsal.environment({
            "discovery.type": "single-node", "xpack.security.enabled": "false",
            "network.host": "127.0.0.1", "http.host": "127.0.0.1", "path.repo": "/snapshots",
            "ES_JAVA_OPTS": "-Xms256m -Xmx256m -XX:ActiveProcessorCount=2",
        }),
    ])
    identity = stack.exec(stack.es, "stat", "-c", "%d %i %a %u", "/snapshots").split()
    require(identity == [str(repository.st_dev), str(repository.st_ino), "700", "1000"],
            "repository-mount-identity-mismatch")

    def ready():
        health = rehearsal.es(stack, "GET", "/_cluster/health", seconds=3)
        if health.get("status") != "green":
            raise rehearsal.Pending("elasticsearch-not-green")

    rehearsal.wait_ready("Elasticsearch", 105, ready)
    require(rehearsal.es(stack, "GET", "/")["version"]["number"] == "7.17.27",
            "unexpected-elasticsearch-version")
    require(not rehearsal.es(stack, "GET", "/_aliases"), "elasticsearch-not-empty")


def restore_visibility(stack, snapshot):
    es = rehearsal.es
    repo_path = f"/_snapshot/{REPOSITORY}"
    settings = {"location": "/snapshots", "readonly": True}
    require(es(stack, "PUT", repo_path, {"type": "fs", "settings": settings})["acknowledged"] is True,
            "repository-registration-failed")
    wired = es(stack, "GET", repo_path)[REPOSITORY]
    require(wired["type"] == "fs" and wired["settings"]["location"] == "/snapshots"
            and str(wired["settings"]["readonly"]).lower() == "true", "repository-not-readonly")
    path = f"{repo_path}/{snapshot['name']}"
    candidates = es(stack, "GET", path)["snapshots"]
    require(len(candidates) == 1, "snapshot-not-unique")
    actual = candidates[0]
    require(actual["snapshot"] == snapshot["name"] and actual["uuid"] == snapshot["uuid"]
            and actual["state"] == "SUCCESS" and actual["indices"] == snapshot["indices"]
            and not actual.get("failures") and complete_shards(actual["shards"])
            and actual["shards"] == snapshot["shards"], "snapshot-verification-failed")
    restored = es(stack, "POST", f"{path}/_restore?wait_for_completion=true", {
        "indices": INDEX, "include_global_state": False, "ignore_unavailable": False, "partial": False,
        "include_aliases": False,
    }, seconds=120)["snapshot"]
    require(restored["snapshot"] == snapshot["name"] and restored["indices"] == [INDEX]
            and complete_shards(restored["shards"]), "snapshot-restore-incomplete")

    result = es(stack, "POST", f"/{INDEX}/_search", {
        "size": MAX_DOCS, "track_total_hits": True, "_source": ["WorkflowId", "RunId", "ExecutionStatus"],
        "query": {"match_all": {}},
    })
    hits = result["hits"]["hits"]
    require(result["timed_out"] is False and complete_shards(result["_shards"])
            and result["hits"]["total"] == {"value": len(hits), "relation": "eq"}
            and len(hits) < MAX_DOCS, "restored-visibility-search-incomplete")
    sources = [hit["_source"] for hit in hits]
    require(all(hit["_index"] == INDEX for hit in hits), "unexpected-restored-index")
    return execution_set(visibility_execution(row["WorkflowId"], row["RunId"], row["ExecutionStatus"])
                         for row in sources)


def start_temporal(stack, index):
    stack.temporal = stack.start("temporal", rehearsal.TEMPORAL_IMAGE, "768m", rehearsal.environment({
        "DB": "postgres12", "POSTGRES_USER": rehearsal.PG_USER, "POSTGRES_PWD": rehearsal.PG_PASSWORD,
        "POSTGRES_SEEDS": "127.0.0.1", "DB_PORT": "5432", "DBNAME": rehearsal.CORE_DB,
        "BIND_ON_IP": "127.0.0.1", "TEMPORAL_ADDRESS": rehearsal.ADDRESS,
        "TEMPORAL_CLI_ADDRESS": rehearsal.ADDRESS, "ENABLE_ES": "true", "ES_SEEDS": "127.0.0.1",
        "ES_PORT": "9200", "ES_SCHEME": "http", "ES_VERSION": "v7", "ES_VIS_INDEX": index,
        "DEFAULT_NAMESPACE": NAMESPACE, "SKIP_SCHEMA_SETUP": "true", "SKIP_DEFAULT_NAMESPACE_CREATION": "true",
        "SKIP_ADD_CUSTOM_SEARCH_ATTRIBUTES": "true", "GOMAXPROCS": "1", "GOMEMLIMIT": "550MiB",
    }))

    def health():
        if rehearsal.temporal(stack, "operator", "cluster", "health", seconds=7) != "SERVING":
            raise rehearsal.Pending("temporal-not-serving")

    rehearsal.wait_ready("Temporal health", 140, health)


def temporal_json(stack, *args):
    return json.loads(rehearsal.temporal(stack, *args, f"--namespace={NAMESPACE}", "--output=json"))


def cli_execution(info):
    run = rehearsal.field(info, "execution")
    require(info.get("namespace", NAMESPACE) == NAMESPACE, "workflow-namespace-mismatch")
    return execution(rehearsal.field(run, "workflowId"), rehearsal.field(run, "runId"),
                     rehearsal.field(info, "status"))


def verify_temporal(stack, docs, running, count):
    namespace = rehearsal.wait_ready("Temporal namespace", 45,
                                     lambda: temporal_json(stack, "operator", "namespace", "describe"))
    require(rehearsal.field(rehearsal.field(namespace, "namespaceInfo"), "name") == NAMESPACE,
            "restored-namespace-mismatch")
    rows = temporal_json(stack, "workflow", "list", f"--limit={count + 1}")
    rows = rehearsal.field(rows, "executions") if isinstance(rows, dict) else rows
    require(isinstance(rows, list), "invalid-temporal-list")
    listed = execution_set(cli_execution(row) for row in rows)
    listed_running = {row for row in listed if row[2] == "running"}
    require(len(rows) == len(listed) == count and listed <= docs and listed_running == running,
            f"temporal-list-mismatch expected={count} actual={len(rows)} foreign={len(listed - docs)} "
            f"running_missing={len(running - listed_running)} running_extra={len(listed_running - running)}")
    matched = failed = 0
    for workflow, run, state in sorted(running):
        try:
            response = temporal_json(stack, "workflow", "describe", f"--workflow-id={workflow}", f"--run-id={run}")
            info = rehearsal.field(response, "workflowExecutionInfo")
            require(response.get("namespace", NAMESPACE) == NAMESPACE, "workflow-namespace-mismatch")
            matched += cli_execution(info) == (workflow, run, state)
        except (rehearsal.RehearsalError, ValueError, TypeError, KeyError):
            failed += 1
    require(matched == len(running), f"temporal-describe-mismatch expected={len(running)} "
                                    f"matched={matched} errors={failed}")
    return len(listed), matched


def restore_linked(docker, archive, repo_info, snapshot, docs, running, count):
    with rehearsal.isolated_stack(docker, uuid.uuid4().hex, "linked") as stack:
        rehearsal.start_postgres(stack)
        # Reopen the already-verified inode read-only in the rehearsal restore helper.
        rehearsal.restore_sql(stack, {rehearsal.CORE_DB: Path(f"/proc/self/fd/{archive.fileno()}")})
        start_es(stack, repo_info)
        restored = restore_visibility(stack, snapshot)
        require(restored == docs, f"snapshot-final-drift restored={len(restored)} final={len(docs)} "
                                  f"missing={len(docs - restored)} extra={len(restored - docs)}")
        normalized_docs = {execution(*row) for row in docs}
        require(running <= normalized_docs, f"unstable-final-measure docs={len(docs)} running={len(running)} "
                                            f"missing_running={len(running - normalized_docs)}")
        start_temporal(stack, snapshot["indices"][0])
        listed, described = verify_temporal(stack, normalized_docs, running, count)
    return {"visibility_docs": len(restored), "listed": listed, "described": described, "full_t02": False}


def run(args):
    rehearsal.check_staging()
    device = rehearsal.BACKUPS.stat().st_dev
    owner = os.geteuid()
    for root in (SQL_ROOT, PLAN_ROOT):
        private_dir(root, device, owner)
    generation, receipt_path = Path(args.sql_generation), Path(args.visibility_receipt)
    stamp = re.fullmatch(rf"receipt-({STAMP})\.json", receipt_path.name)
    require(str(generation) == args.sql_generation and str(receipt_path) == args.visibility_receipt
            and generation.parent == SQL_ROOT and re.fullmatch(STAMP, generation.name)
            and receipt_path.parent == PLAN_ROOT and stamp is not None, "invalid-evidence-path")
    private_dir(generation, device, owner)
    stamp = stamp[1]
    receipt = json.loads(read_private(receipt_path, device))
    kind = "snaprun" if Path(receipt["journal"]).name.startswith("snaprun-") else "run"
    journal = json.loads(read_private(PLAN_ROOT / f"{kind}-{stamp}.json", device))
    snapshot, snapshot_end, window_end, final_path = parse_visibility(receipt, journal, receipt_path, stamp)
    docs, running, count = parse_measure(json.loads(read_private(final_path, device)), snapshot_end, window_end)
    repo_info = private_dir(REPO_ROOT, device, 1000)
    require(receipt["repository"]["device"] == repo_info.st_dev
            and receipt["repository"]["dir_inode"] == repo_info.st_ino, "repository-identity-mismatch")

    sums = checksums(read_private(generation / "SHA256SUMS", device))
    sql_receipt = read_private(generation / "receipt.json", device)
    require(hashlib.sha256(sql_receipt).hexdigest() == sums["receipt.json"], "sql-receipt-checksum-mismatch")
    capture_start, capture_end = parse_sql(json.loads(sql_receipt), generation.name, sums[ARCHIVE])
    require(snapshot_end < capture_start <= capture_end <= window_end, "history-capture-outside-window")
    with open_private(generation / ARCHIVE, device) as archive:
        require(archive.read(5) == b"PGDMP", "invalid-history-archive")
        archive.seek(0)
        require(hashlib.file_digest(archive, "sha256").hexdigest() == sums[ARCHIVE], "history-checksum-mismatch")
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix=".cf-t02-linked-", dir=rehearsal.BACKUPS) as temp:
            config = Path(temp) / "docker-config"
            config.mkdir(mode=0o700)
            docker = PrivateDocker(config)
            require(docker.call("info", "--format", "{{.SwapLimit}}") == "true",
                    "docker-swap-limits-unavailable")
            docker.verify_image(rehearsal.PG_IMAGE, {"/var/lib/postgresql/data"})
            docker.verify_image(rehearsal.ES_IMAGE, {"/usr/share/elasticsearch/data"})
            docker.verify_image(rehearsal.TEMPORAL_IMAGE, set())
            return restore_linked(docker, archive, repo_info, snapshot, docs, running, count)


class PrivateParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "Supply --sql-generation and --visibility-receipt.\n")


def main():
    parser = PrivateParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--sql-generation", required=True)
    parser.add_argument("--visibility-receipt", required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGINT, rehearsal.on_signal)
    signal.signal(signal.SIGTERM, rehearsal.on_signal)
    try:
        print(json.dumps(run(args), sort_keys=True))
    except PrivateCommandError as exc:
        print(f"linked-restore-failed {exc}", file=sys.stderr)
        return 1
    except rehearsal.CommandError:
        # check_staging uses the original command runner. Never print its stderr.
        print("linked-restore-failed command-error", file=sys.stderr)
        return 1
    except rehearsal.RehearsalError as exc:
        print(f"linked-restore-failed {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError):
        print("linked-restore-failed invalid-evidence-or-response", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
