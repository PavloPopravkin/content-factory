#!/usr/bin/env python3
"""Rehearse a synthetic Temporal SQL + Elasticsearch restore on the steward host."""

import contextlib
import dataclasses
import datetime
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse
import uuid


BACKUPS = pathlib.Path("/secure/backups")
MIN_FREE = 12 * 1024**3
PG_IMAGE = "postgres:16-alpine"
ES_IMAGE = "elasticsearch:7.17.27"
TEMPORAL_IMAGE = "temporalio/auto-setup:1.28.1"
DOCKER_SOCKET = "unix:///var/run/docker.sock"
LABEL = "content-factory.t02"
PG_USER = "fixture"
PG_PASSWORD = "synthetic-fixture-password"
CORE_DB = "temporal"
VIS_DB = "temporal_visibility"
NAMESPACE = "cf-t02-fixture"
INDEX = "temporal_visibility_v1_cf_t02_fixture"
REPOSITORY = "cf_fixture"
SNAPSHOT = "visibility"
WORKFLOW_TYPE = "SyntheticRestoreFixture"
ADDRESS = "127.0.0.1:7233"
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
PROCESS_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C"}


class RehearsalError(RuntimeError):
    pass


class CommandError(RehearsalError):
    pass


class Pending(RehearsalError):
    pass


def require(condition, reason):
    if not condition:
        raise RehearsalError(reason)


def command(args, timeout, *, stdin=None, stdout=None):
    try:
        result = subprocess.run(
            args, stdin=stdin if stdin is not None else subprocess.DEVNULL,
            stdout=stdout if stdout is not None else subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=timeout, check=False, env=PROCESS_ENV,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"{' '.join(args[:7])} timed out") from exc
    if result.returncode:
        # Keep server-side errors, never print the command's environment arguments.
        error = result.stderr.decode("utf-8", "replace").strip()[-1000:]
        raise CommandError(f"{' '.join(args[:7])} exited {result.returncode}: {error}")
    return result.stdout.decode("utf-8").strip() if stdout is None else None


def wait_ready(label, seconds, probe):
    deadline = time.monotonic() + seconds
    last_error = None
    while time.monotonic() < deadline:
        try:
            return probe()
        except (CommandError, Pending) as exc:
            last_error = exc
        time.sleep(2)
    raise RehearsalError(f"Timed out waiting for {label}: {last_error}")


def check_staging():
    require(sys.platform.startswith("linux"), "The rehearsal requires Linux Docker")
    require(os.getuid() != 0, "Use a non-root account with access to local Docker")
    require(BACKUPS.is_dir() and BACKUPS.resolve(strict=True) == BACKUPS,
            "The backup directory must exist and must not be a symlink")
    mount = command(["findmnt", "-nro", "SOURCE,TARGET", "-T", str(BACKUPS)], 5).split()
    require(len(mount) == 2 and mount[0] == "/dev/mapper/secure"
            and mount[1] in ("/secure", str(BACKUPS)),
            "The /dev/mapper/secure backup mount is required")
    for path in (BACKUPS, pathlib.Path("/")):
        require(shutil.disk_usage(path).free >= MIN_FREE, f"Less than 12 GiB free on {path}")


class Docker:
    def __init__(self, config):
        self.prefix = ["docker", "--config", str(config), "--host", DOCKER_SOCKET]
        self.deadline = time.monotonic() + 780

    def call(self, *args, timeout=38, cleanup=False, stdin=None, stdout=None):
        if not cleanup:
            timeout = min(timeout, self.deadline - time.monotonic())
            require(timeout > 0, "The rehearsal command budget expired")
        return command([*self.prefix, *args], timeout, stdin=stdin, stdout=stdout)

    def verify_image(self, image, covered_volumes):
        raw = self.call("image", "inspect", "--format", "{{json .Config.Volumes}}", image)
        volumes = json.loads(raw) or {}
        require(set(volumes) <= covered_volumes, f"Unmapped image volume in {image}")


@dataclasses.dataclass
class Container:
    name: str
    role: str
    network: str
    cid: str | None = None
    pid: int | None = None


class Stack:
    def __init__(self, docker, nonce, phase):
        self.docker = docker
        self.nonce = nonce
        self.phase = phase
        self.containers = []

    def labels(self, item):
        return {f"{LABEL}.run": self.nonce, f"{LABEL}.phase": self.phase,
                f"{LABEL}.role": item.role}

    def inspect(self, item, *, cleanup=False):
        fields = (".Id", ".Name", ".Config.Labels", ".HostConfig.NetworkMode",
                  ".HostConfig.PortBindings", ".State.Running", ".State.Pid")
        template = "\n".join("{{json " + field + "}}" for field in fields)
        raw = self.docker.call("container", "inspect", "--format", template, item.cid,
                               cleanup=cleanup)
        cid, name, labels, network, ports, running, pid = map(json.loads, raw.splitlines())
        require(cid == item.cid and name == f"/{item.name}"
                and all(labels.get(key) == value for key, value in self.labels(item).items()),
                f"Container identity check failed for {item.name}")
        require(network == item.network and not ports, f"Unexpected networking for {item.name}")
        require(type(pid) is int and (pid > 0 if running else pid == 0),
                f"Inconsistent container PID for {item.name}")
        if running and item.pid is not None:
            require(pid == item.pid, f"Container PID changed for {item.name}")
        return running, pid

    def start(self, role, image, memory, options, *image_args):
        if role == "pg":
            network = "none"
        else:
            require(self.inspect(self.pg)[0], "The namespace owner is stopped")
            network = f"container:{self.pg.cid}"
        item = Container(f"cf-t02-{self.nonce}-{self.phase}-{role}", role, network)
        self.containers.append(item)
        args = ["container", "create", "--pull", "never", "--name", item.name,
                "--network", network, "--memory", memory, "--memory-swap", memory,
                "--cpus", "1", "--pids-limit", "256",
                "--log-driver", "local", "--log-opt", "max-size=5m", "--log-opt", "max-file=1",
                "--log-opt", "compress=false"]
        for key, value in self.labels(item).items():
            args.extend(["--label", f"{key}={value}"])
        cid = self.docker.call(*args, *options, image, *image_args)
        require(CONTAINER_ID.fullmatch(cid), f"Invalid Docker container ID for {item.name}")
        item.cid = cid
        require(not self.inspect(item)[0], f"Unexpected running container {item.name}")
        self.docker.call("container", "start", item.cid)
        running, item.pid = self.inspect(item)
        require(running and all(item.pid != other.pid for other in self.containers if other is not item),
                f"Expected a distinct running PID for {item.name}")
        # A readiness poll below will report a container that exits after these checks.
        namespace, *devices = self.exec(
            item, "sh", "-ec", "readlink /proc/self/ns/net; cat /proc/net/dev"
        ).splitlines()
        interfaces = {line.split(":", 1)[0].strip() for line in devices if ":" in line}
        require(re.fullmatch(r"net:\[\d+\]", namespace) and interfaces == {"lo"},
                f"Expected only the loopback interface in {item.name}")
        if role == "pg":
            self.pg = item
            self.network_namespace = namespace
        else:
            require(namespace == self.network_namespace, f"Namespace mismatch for {item.name}")
        return item

    def exec(self, item, *args, timeout=15, stdin=None, stdout=None):
        options = ("--interactive",) if stdin is not None else ()
        return self.docker.call("container", "exec", *options, item.cid, *args,
                                timeout=timeout, stdin=stdin, stdout=stdout)

    def owned_matches(self, item):
        # Reconcile a create that timed out before returning its ID. Docker does
        # the name and label filtering before listing anything.
        filters = ["--filter", f"name=^/{item.name}$"]
        for key, value in self.labels(item).items():
            filters.extend(["--filter", f"label={key}={value}"])
        matches = self.docker.call("container", "ls", "--all", "--quiet", "--no-trunc",
                                   *filters, cleanup=True, timeout=8).splitlines()
        require(len(matches) <= 1 and all(CONTAINER_ID.fullmatch(cid) for cid in matches),
                f"Ambiguous Docker identity for {item.name}")
        return matches

    def cleanup(self):
        errors = []
        for item in reversed(self.containers):
            try:
                try:
                    self.remove(item)
                except CommandError:
                    self.remove(item)
            except (RehearsalError, OSError, ValueError) as exc:
                errors.append(f"{item.name} ({item.cid or 'ID unknown'}): {exc}")
        if errors:
            raise RehearsalError("Owned container cleanup incomplete: " + "; ".join(errors))

    def remove(self, item):
        if item.cid is None:
            matches = self.owned_matches(item)
            if not matches:
                time.sleep(2)
                matches = self.owned_matches(item)
            if not matches:
                return
            item.cid = matches[0]
        try:
            running, _ = self.inspect(item, cleanup=True)
        except CommandError:
            # A timed-out removal may already have completed on the daemon.
            if not self.owned_matches(item):
                return
            raise
        if running:
            self.docker.call("container", "stop", "--time", "3", item.cid, cleanup=True, timeout=12)
        self.docker.call("container", "rm", item.cid, cleanup=True, timeout=10)
        require(not self.owned_matches(item), f"Container still present: {item.name}")


@contextlib.contextmanager
def isolated_stack(docker, nonce, phase):
    stack = Stack(docker, nonce, phase)
    try:
        yield stack
    finally:
        stack.cleanup()


def environment(values):
    return [arg for key, value in values.items() for arg in ("--env", f"{key}={value}")]


def start_postgres(stack):
    stack.start("pg", PG_IMAGE, "384m", [
        "--tmpfs", "/var/lib/postgresql/data:rw,size=192m,mode=0700",
        *environment({"POSTGRES_USER": PG_USER, "POSTGRES_DB": "postgres",
                      "POSTGRES_PASSWORD": PG_PASSWORD,
                      "PGPASSWORD": PG_PASSWORD}),
    ], "-c", "listen_addresses=127.0.0.1", "-c", "shared_buffers=32MB")
    wait_ready("PostgreSQL", 70, lambda: sql(stack, "postgres", "SELECT 1"))
    require(databases(stack) == {"postgres"}, "Initial PostgreSQL instance is not fresh")


def sql(stack, database, query):
    return stack.exec(stack.pg, "psql", "-XAt", "--no-password", "--set", "ON_ERROR_STOP=1",
                      "--host", "127.0.0.1", "--username", PG_USER, "--dbname", database,
                      "--command", query, timeout=8)


def databases(stack):
    return set(sql(stack, "postgres", "SELECT datname FROM pg_database WHERE NOT datistemplate")
               .splitlines())


def start_es(stack, repository, *, readonly):
    uid = os.getuid()
    mount = f"type=bind,src={repository},dst=/snapshots"
    if readonly:
        mount += ",readonly"
    stack.es = stack.start("es", ES_IMAGE, "1g", [
        "--user", f"{uid}:0", "--ulimit", "nofile=65536:65536",
        "--tmpfs", f"/usr/share/elasticsearch/data:rw,size=192m,uid={uid},gid=0,mode=0700",
        "--mount", mount, *environment({
            "discovery.type": "single-node", "xpack.security.enabled": "false",
            "network.host": "127.0.0.1", "http.host": "127.0.0.1", "path.repo": "/snapshots",
            "ES_JAVA_OPTS": "-Xms256m -Xmx256m -XX:ActiveProcessorCount=2",
        }),
    ])

    def health():
        if es(stack, "GET", "/_cluster/health", seconds=3).get("status") not in {"green", "yellow"}:
            raise Pending("Elasticsearch has no active primary shards yet")

    wait_ready("Elasticsearch", 105, health)
    require(not es(stack, "GET", "/_aliases"), "Initial Elasticsearch instance is not empty")


def es(stack, method, path, body=None, *, seconds=10):
    args = ["curl", "--fail", "--silent", "--show-error", "--noproxy", "*", "--max-time", str(seconds),
            "--request", method, f"http://127.0.0.1:9200{path}"]
    if body is not None:
        args.extend(["--header", "Content-Type: application/json", "--data-binary", json.dumps(body)])
    return json.loads(stack.exec(stack.es, *args, timeout=seconds + 4))


def start_temporal(stack, *, restoring):
    skip = "true" if restoring else "false"
    stack.temporal = stack.start("temporal", TEMPORAL_IMAGE, "768m", environment({
        "DB": "postgres12", "POSTGRES_USER": PG_USER, "POSTGRES_PWD": PG_PASSWORD,
        "POSTGRES_SEEDS": "127.0.0.1", "DB_PORT": "5432",
        "DBNAME": CORE_DB, "VISIBILITY_DBNAME": VIS_DB,
        "BIND_ON_IP": "127.0.0.1", "TEMPORAL_ADDRESS": ADDRESS, "TEMPORAL_CLI_ADDRESS": ADDRESS,
        "ENABLE_ES": "true", "ES_SEEDS": "127.0.0.1", "ES_PORT": "9200", "ES_SCHEME": "http",
        "ES_VERSION": "v7", "ES_VIS_INDEX": INDEX, "ES_USER": "", "ES_PWD": "",
        "DEFAULT_NAMESPACE": NAMESPACE,
        "SKIP_SCHEMA_SETUP": skip, "SKIP_DEFAULT_NAMESPACE_CREATION": skip,
        "SKIP_ADD_CUSTOM_SEARCH_ATTRIBUTES": "true",
        "GOMAXPROCS": "1", "GOMEMLIMIT": "550MiB",
    }))
    wait_ready("Temporal cluster health", 140,
               lambda: temporal(stack, "operator", "cluster", "health", seconds=7))
    wait_ready("Temporal namespace", 45,
               lambda: temporal(stack, "operator", "namespace", "describe",
                                "--namespace", NAMESPACE, seconds=7))


def temporal(stack, *args, seconds=12):
    return stack.exec(stack.temporal, "temporal", *args, "--address", ADDRESS, timeout=seconds)


def field(obj, name):
    require(isinstance(obj, dict), f"Expected an object containing {name}")
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    matches = [value for label, value in obj.items()
               if re.sub(r"[^a-z0-9]", "", label.lower()) == key]
    require(len(matches) == 1, f"Expected a single {name} field")
    return matches[0]


def validate_run_id(value):
    require(isinstance(value, str) and str(uuid.UUID(value)) == value, "Invalid Temporal run ID")
    return value


def validate_fixture_id(value):
    require(isinstance(value, str) and re.fullmatch(r"cf-t02-[0-9a-f]{32}", value),
            "Invalid fixture workflow ID")
    return value


def start_workflow(stack, workflow_id, queue):
    # The start command prints WorkflowId and RunId in the execution summary.
    output = temporal(stack, "workflow", "start", "--namespace", NAMESPACE,
                      "--workflow-id", workflow_id, "--type", WORKFLOW_TYPE, "--task-queue", queue)
    ids = {}
    for key in ("WorkflowId", "RunId"):
        values = re.findall(rf"^\s*{key}\s*[:=]?\s+([^\s]+)\s*$", output,
                            flags=re.IGNORECASE | re.MULTILINE)
        require(len(values) == 1, f"Temporal start must report a single {key}")
        ids[key] = values[0]
    require(ids["WorkflowId"] == workflow_id, "Temporal start returned a different workflow ID")
    return validate_run_id(ids["RunId"])


def running_execution(info, workflow_id, run_id):
    execution = field(info, "execution")
    result = {"workflow_id": field(execution, "workflowId"), "run_id": field(execution, "runId")}
    require(result == {"workflow_id": workflow_id, "run_id": run_id},
            "Temporal execution IDs differ from the started workflow")
    require(field(info, "status") in ("Running", "RUNNING", "WORKFLOW_EXECUTION_STATUS_RUNNING", 1),
            "Temporal execution is not Running")
    return {**result, "status": "Running"}


def workflow_args(workflow_id, run_id):
    return ("--namespace", NAMESPACE, "--workflow-id", workflow_id, "--run-id", run_id,
            "--output", "json")


def describe(stack, workflow_id, run_id):
    output = json.loads(temporal(stack, "workflow", "describe", *workflow_args(workflow_id, run_id)))
    return running_execution(field(output, "workflowExecutionInfo"), workflow_id, run_id)


def visibility(stack, workflow_id, run_id):
    query = f"WorkflowId = '{workflow_id}'"
    output = json.loads(temporal(stack, "workflow", "list", "--namespace", NAMESPACE,
                                 "--query", query, "--output", "json"))
    rows = field(output, "executions") if isinstance(output, dict) else output
    if rows is None or rows == []:
        raise Pending("Temporal Visibility has yet to return the fixture")
    require(isinstance(rows, list) and len(rows) == 1, "Expected one Temporal Visibility result")
    return running_execution(rows[0], workflow_id, run_id)


def history(stack, workflow_id, run_id):
    output = json.loads(temporal(stack, "workflow", "show", *workflow_args(workflow_id, run_id)))
    if isinstance(output, dict) and "history" in output:
        output = output["history"]
    events = field(output, "events") if isinstance(output, dict) else output
    require(isinstance(events, list) and len(events) == 2, "Expected only two synthetic history events")
    started, scheduled = events
    require(field(started, "eventType") in ("EVENT_TYPE_WORKFLOW_EXECUTION_STARTED",
                                            "WorkflowExecutionStarted", 1),
            "History has no WorkflowExecutionStarted event")
    require(field(scheduled, "eventType") in ("EVENT_TYPE_WORKFLOW_TASK_SCHEDULED",
                                              "WorkflowTaskScheduled", 5),
            "History has no WorkflowTaskScheduled event")
    attributes = field(started, "workflowExecutionStartedEventAttributes")
    require(field(field(attributes, "workflowType"), "name") == WORKFLOW_TYPE,
            "History records a different workflow type")
    return events


def select_fixture_sql(stack, workflow_id, run_id):
    validate_fixture_id(workflow_id)
    validate_run_id(run_id)
    # Temporal versions can expose run_id as PostgreSQL bytea or uuid.
    query = ("SELECT count(*) FROM executions "
             f"WHERE workflow_id = '{workflow_id}' AND "
             f"run_id::text IN ('{run_id}', chr(92) || 'x{run_id.replace('-', '')}')")
    require(sql(stack, CORE_DB, query) == "1", "PostgreSQL has no exact fixture execution")
    require(int(sql(stack, CORE_DB, "SELECT count(*) FROM history_node WHERE octet_length(data) > 0")) > 0,
            "PostgreSQL has no persisted history nodes")


def dump_sql(stack, directory):
    names = databases(stack)
    require(CORE_DB in names and names <= {"postgres", CORE_DB, VIS_DB},
            "Unexpected source PostgreSQL database set")
    archives = {}
    for database in sorted(names - {"postgres"}):
        archive = directory / f"{database}.dump"
        with archive.open("xb") as file:
            stack.exec(stack.pg, "pg_dump", "-Fc", "--no-owner", "--no-acl", "--no-password",
                       "--lock-wait-timeout=10s", "--host", "127.0.0.1", "--username", PG_USER,
                       "--dbname", database, timeout=75, stdout=file)
        with archive.open("rb") as file:
            require(file.read(5) == b"PGDMP", f"Invalid custom-format archive for {database}")
        archives[database] = archive
    return archives


def restore_sql(stack, archives):
    for database, archive in archives.items():
        stack.exec(stack.pg, "createdb", "--no-password", "--host", "127.0.0.1",
                   "--username", PG_USER, database)
        with archive.open("rb") as file:
            stack.exec(stack.pg, "pg_restore", "--single-transaction", "--exit-on-error",
                       "--no-owner", "--no-acl", "--no-password", "--host", "127.0.0.1",
                       "--username", PG_USER, "--dbname", database, timeout=90, stdin=file)
    require(databases(stack) == {"postgres", *archives}, "Restored database set differs from source")


def good_shards(shards):
    return shards["total"] > 0 and shards["failed"] == 0 and shards["successful"] == shards["total"]


def register_repository(stack, *, readonly):
    path = f"/_snapshot/{REPOSITORY}"
    settings = {"location": "/snapshots", "readonly": readonly}
    require(es(stack, "PUT", path, {"type": "fs", "settings": settings})["acknowledged"] is True,
            "Elasticsearch did not acknowledge the snapshot repository")
    configuration = es(stack, "GET", path)[REPOSITORY]
    require(configuration["type"] == "fs" and configuration["settings"]["location"] == "/snapshots"
            and str(configuration["settings"].get("readonly", False)).lower() == str(readonly).lower(),
            "Snapshot repository configuration differs")


def create_snapshot(stack):
    register_repository(stack, readonly=False)
    response = es(stack, "PUT", f"/_snapshot/{REPOSITORY}/{SNAPSHOT}?wait_for_completion=true", {
        "indices": INDEX, "include_global_state": False, "ignore_unavailable": False,
        "partial": False,
    }, seconds=60)["snapshot"]
    require(response["snapshot"] == SNAPSHOT and response["state"] == "SUCCESS"
            and response["indices"] == [INDEX] and good_shards(response["shards"])
            and isinstance(response["uuid"], str) and response["uuid"],
            "Elasticsearch snapshot was not a complete fixture-only snapshot")
    return response["uuid"]


def restore_snapshot(stack, expected_uuid):
    register_repository(stack, readonly=True)
    path = f"/_snapshot/{REPOSITORY}/{SNAPSHOT}"
    snapshots = es(stack, "GET", path)["snapshots"]
    require(len(snapshots) == 1 and snapshots[0]["uuid"] == expected_uuid
            and snapshots[0]["state"] == "SUCCESS" and snapshots[0]["indices"] == [INDEX]
            and good_shards(snapshots[0]["shards"]),
            "Read-only repository does not contain the successful source snapshot")
    restored = es(stack, "POST", f"{path}/_restore?wait_for_completion=true", {
        "indices": INDEX, "include_global_state": False, "ignore_unavailable": False,
        "partial": False,
    }, seconds=60)["snapshot"]
    require(restored["snapshot"] == SNAPSHOT and restored["indices"] == [INDEX]
            and good_shards(restored["shards"]), "Elasticsearch did not restore all fixture shards")


@dataclasses.dataclass(frozen=True)
class Document:
    index_uuid: str
    doc_id: str
    source: dict
    revision: tuple

    def content(self):
        return self.doc_id, self.source


def fixture_document(stack, workflow_id, run_id):
    index = urllib.parse.quote(INDEX, safe="")
    settings = es(stack, "GET", f"/{index}/_settings")[INDEX]["settings"]["index"]
    require(settings["uuid"], "Elasticsearch did not return the fixture index UUID")
    refresh = es(stack, "POST", f"/{index}/_refresh")["_shards"]
    require(refresh["successful"] > 0 and refresh["failed"] == 0,
            "Elasticsearch could not refresh the fixture index")
    response = es(stack, "POST", f"/{index}/_search", {
        "size": 2, "track_total_hits": True, "seq_no_primary_term": True, "version": True,
        "query": {"bool": {"filter": [{"term": {"WorkflowId": workflow_id}}, {"term": {"RunId": run_id}}]}},
    })
    require(response["timed_out"] is False and good_shards(response["_shards"]),
            "Elasticsearch fixture search did not complete")
    hits = response["hits"]
    require(hits["total"] == {"value": 1, "relation": "eq"} and len(hits["hits"]) == 1,
            "Expected one Elasticsearch fixture document")
    hit = hits["hits"][0]
    source = hit["_source"]
    require(hit["_index"] == INDEX and source["WorkflowId"] == workflow_id
            and source["RunId"] == run_id and source["ExecutionStatus"] in ("Running", 1),
            "Elasticsearch document does not record the Running fixture")
    return Document(settings["uuid"], hit["_id"], source,
                    (hit["_seq_no"], hit["_primary_term"], hit["_version"]))


def rehearse(docker, directory):
    repository = directory / "repository"
    repository.mkdir(mode=0o700)
    nonce = uuid.uuid4().hex
    workflow_id = f"cf-t02-{nonce}"
    queue = f"cf-t02-no-worker-{nonce}"

    with isolated_stack(docker, nonce, "source") as source:
        start_postgres(source)
        start_es(source, repository, readonly=False)
        start_temporal(source, restoring=False)
        run_id = wait_ready("Temporal workflow namespace", 45, lambda: start_workflow(source, workflow_id, queue))
        source_visibility = wait_ready("source Visibility", 70,
                                       lambda: visibility(source, workflow_id, run_id))
        source_core = describe(source, workflow_id, run_id)
        source_history = history(source, workflow_id, run_id)
        select_fixture_sql(source, workflow_id, run_id)
        source_doc = fixture_document(source, workflow_id, run_id)
        archives = dump_sql(source, directory)
        snapshot_uuid = create_snapshot(source)
        require(fixture_document(source, workflow_id, run_id) == source_doc
                and history(source, workflow_id, run_id) == source_history,
                "The source fixture changed during backup")

    with isolated_stack(docker, nonce, "restore") as restored:
        start_postgres(restored)
        start_es(restored, repository, readonly=True)
        require(source.pg.cid != restored.pg.cid, "Restore must use a fresh namespace owner")
        restore_sql(restored, archives)
        select_fixture_sql(restored, workflow_id, run_id)
        restore_snapshot(restored, snapshot_uuid)
        restored_doc = fixture_document(restored, workflow_id, run_id)
        require(restored_doc.content() == source_doc.content(), "Restored Elasticsearch document differs")
        start_temporal(restored, restoring=True)
        restored_core = describe(restored, workflow_id, run_id)
        restored_visibility = wait_ready("restored Visibility", 55,
                                         lambda: visibility(restored, workflow_id, run_id))
        require(restored_core == source_core and restored_visibility == source_visibility,
                "Temporal Core or Visibility differs from source")
        require(history(restored, workflow_id, run_id) == source_history,
                "Restored Temporal history differs from source")
        select_fixture_sql(restored, workflow_id, run_id)
        require(fixture_document(restored, workflow_id, run_id) == restored_doc,
                "Temporal startup changed the restored Elasticsearch index or document revision")

    return {
        "checked_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "synthetic": True,
        "namespace": NAMESPACE,
        "temporal_core": {"source": source_core, "restore": restored_core, "history_matched": True},
        "temporal_visibility": {"source": source_visibility, "restore": restored_visibility},
        "postgres_restore": {"databases": sorted(archives), "fixture_execution_and_history": True},
        "source_snapshot": {"repository": REPOSITORY, "name": SNAPSHOT, "uuid": snapshot_uuid,
                            "index": INDEX, "state": "SUCCESS", "restore_verified": True},
        "network": "isolated loopback-only namespace per stack",
        "external_network": False,
        "application_worker": False,
        "existing_services_changed": False,
    }


def on_signal(signum, _frame):
    # Allow bounded context-manager cleanup to finish after the first signal.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise RehearsalError(f"Interrupted by signal {signum}")


def main():
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    try:
        check_staging()
        os.umask(0o077)
        with tempfile.TemporaryDirectory(prefix=".cf-t02-temporal-", dir=BACKUPS) as temp:
            directory = pathlib.Path(temp)
            config = directory / "docker-config"
            config.mkdir(mode=0o700)
            docker = Docker(config)
            docker.verify_image(PG_IMAGE, {"/var/lib/postgresql/data"})
            docker.verify_image(ES_IMAGE, {"/usr/share/elasticsearch/data"})
            docker.verify_image(TEMPORAL_IMAGE, set())
            receipt = rehearse(docker, directory)
        print(json.dumps(receipt, sort_keys=True))
    except (RehearsalError, OSError, ValueError, KeyError) as exc:
        print(f"Temporal synthetic restore rehearsal failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
