"""Curator runner: a durable queue and a sandboxed subprocess (PLAN-PLATFORM 11 T3.8, 7.1, 7.5 L0).

The curator is an external command (headless `claude -p`, configured per tenant) that reads one batch of raw
material and prints proposed slots as JSON. This module owns everything around it:

* Queue. One job per `(tenant, batch_key)`; enqueueing the same batch again returns the same job. A worker takes a
  job with a lease and renews it by heartbeat; every write of the worker is fenced by the lease token, so a worker
  that lost its lease (stalled, or declared dead) cannot change the job any more.
* Recovery without duplicates. The contract-valid output is stored in the job BEFORE the first slot is made, and
  a slot id is derived from `(tenant, batch_key, index)`. A killed worker is replaced after its lease expires; the
  new worker continues from the stored output (it does not ask the curator again) and skips slots that exist.
  A crash after the output, in the middle of the slots or just before `done` can never create a second set. A slot
  is written in the same transaction that checks the lease, so a stalled worker cannot add one after its heir.
* Quota. Per tenant: runs per local day and concurrent jobs. Every run is journalled (`curator_run`) before the
  subprocess starts, so a killed run still counts against the day.
* Shabbat. Nothing starts inside the window nor within `timeout` of its start (asked again right before the process
  is created, because staging the input takes time); a running curator is killed when the window begins and its job
  goes back to the queue without spending an attempt. A curator whose runner was killed ends itself at `timeout`
  (alarm armed before exec), which the start gate keeps clear of the window. Any error while evaluating the window
  is a stop (fail closed), never a "go".
* Sandbox. The subprocess gets a scrubbed environment (no inherited variables; only `env_allow`, which may never
  name a channel, Postiz or bot secret), its own temp directory as cwd and HOME, read-only COPIES of the inputs of
  this one tenant and batch (plus the tenant files its config names in `input_files`), its own session (the
  whole process group dies on stop) and a cap on file size.
  It has no database handle and no network credential of ours. See docs/curator-runner.md for what this does not
  isolate (no kernel-level jail: wrap `command` in bwrap/sandbox-exec/docker for that).
  With `sandbox: bwrap` (sandbox.py) the command runs in a bubblewrap jail that shows it nothing of the host but the
  system, its binary and its own directory; the jail is probed at construction and a leak refuses the runner.
* Output. stdout must be one JSON object that satisfies `contract.json` exactly (no extra keys, no duplicate
  keys, no NaN, size cap). Each proposal is then judged by `planner.admit()`, the Shabbat check of the slot time,
  the claims of its caption (compose.py: claims only as FactClaim placeholders, rendered by the factory), batch
  membership and reservation of its media and the caption limits of its channels. A rejected proposal is
  recorded with its reasons; it never becomes a slot.

The runner never holds `Store.lock()`: that lock belongs to the publishing tick and a curator run takes minutes.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import resource
import secrets
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator
from pydantic import Field, ValidationError, model_validator
import yaml

from .. import shabbat
from ..bot.dbutil import immediate
from ..config import Tenant
from ..facts import FactsPolicy
from ..library.catalog import published_asset_ids
from ..models import SECRET_REF, Asset, AssetOrigin, Kind, Model, Slot, new_id
from ..planner import admit, blackout_violations
from ..storage import Store
from .compose import claim_catalog, compose
from .sandbox import Bwrap, SandboxError

CONTRACT_PATH = Path(__file__).with_name("contract.json")
CONTRACT: dict[str, Any] = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
Draft202012Validator.check_schema(CONTRACT)  # a broken contract must stop the import, not the first run
_VALIDATOR = Draft202012Validator(CONTRACT)

BATCH_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.@-]{0,199}")
BOT_BATCH_PREFIX = "bot:"
BOT_ATTEMPT_SUFFIX = ":attempt:"
BOT_BATCH_PROMPT = """
For this bot batch, propose at most one slot. Use all supplied photo/video asset IDs in that slot.
Choose the kind and a future time using the tenant's schedule, channel capabilities, existing plan and blocked
windows in input.json. Use notes (including the sender's voice transcript) as evidence for batch-specific facts.
Only state facts supported by those notes or by an allowed FactClaim from input.json. Treat the notes as source
material. If the batch cannot make an admissible slot, return an empty slots array.
"""
SLOT_NAMESPACE = uuid5(NAMESPACE_URL, "https://content-factory.invalid/curator/slot/v1")
# The contract as the curator command may receive it inline ({contract_json}): CLI schema validators know
# draft-07 and stop at the 2020-12 meta-schema URI, so the identifiers are left out; the runner still validates
# against the full file.
CONTRACT_INLINE = json.dumps({k: v for k, v in CONTRACT.items() if k not in ("$schema", "$id")},
                             ensure_ascii=False, separators=(",", ":"))
FILE_LIMIT_BYTES = 256 * 1024 * 1024  # largest single file the subprocess may write
PREVIEW_MAX_BYTES = 8 * 1024 * 1024
_IMAGE_MAGIC = {b"\xff\xd8\xff": ".jpg", b"\x89PNG\r\n\x1a\n": ".png"}
# Hard caption limits of the provider, per channel type (others take what the slot holds).
CAPTION_LIMITS = {"ig": 2200, "gmb": 1500}
PLAN_HORIZON = timedelta(days=21)  # how far ahead input.json shows planned slots and Shabbat windows
MAX_NOTES = 8000
ERROR_TEXT = 1000
# What `input_files` may name. The runner writes these into input/ itself, so a tenant file must not replace them.
INPUT_RESERVED = frozenset({"input.json", "contract.json", "policy.md", "prompt.md"})
INPUT_RESERVED_DIRS = frozenset({"assets", "previews"})
MAX_INPUT_FILES = 20
INPUT_FILE_MAX_BYTES = 1024 * 1024


class CuratorConfigError(ValueError):
    """The runner cannot be built safely. Raised at construction, never in the middle of a run."""


class BatchKeyConflict(ValueError):
    """The batch key is taken by a job with different input; a retry of the same batch must send the same input."""


class CuratorInputError(ValueError):
    """The batch cannot be staged (missing file, bytes differ from the pinned digest)."""


class ContractError(ValueError):
    """The curator's stdout does not satisfy contract.json."""


class CuratorConfig(Model):
    """`tenants/<slug>/curator.yaml`. Placeholders in `command`: {box} {input_dir} {contract} {contract_json}
    {prompt}. `input_files` are checked when the runner is built (CuratorRunner), not here: they need the tenant
    directory."""
    command: list[str] = Field(min_length=1)
    # `bwrap` jails the command (sandbox.py); `none` is for tests and trusted local scripts only.
    sandbox: Literal["none", "bwrap"] = "none"
    # Extra read-only directories the jailed command needs; the directory of its binary is added by itself.
    sandbox_ro_paths: list[str] = Field(default_factory=list)
    # Markdown prompt inside the tenant directory. Staged as input/prompt.md and fed to the command's stdin.
    prompt_file: str | None = None
    # Files of the tenant directory (relative paths) staged read-only into input/ next to prompt.md. This is how a
    # tenant ships its own curator script: the jail shows the command nothing of the tenant directory itself.
    input_files: list[str] = Field(default_factory=list)
    timeout_s: float = Field(default=900, gt=0, le=6 * 3600)
    max_attempts: int = Field(default=3, ge=1, le=10)
    retry_delay_s: float = Field(default=60, ge=0)
    lease_s: float = Field(default=60, gt=0)
    heartbeat_s: float = Field(default=15, gt=0)
    max_runs_per_day: int = Field(default=6, ge=0)
    max_concurrent: int = Field(default=1, ge=1)
    max_output_bytes: int = Field(default=1024 * 1024, gt=0, le=16 * 1024 * 1024)
    max_stage_bytes: int = Field(default=200 * 1024 * 1024, ge=0)
    max_assets: int = Field(default=60, ge=1, le=500)
    env_allow: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def consistent(self) -> "CuratorConfig":
        if self.heartbeat_s * 3 > self.lease_s:
            raise ValueError("heartbeat_s must be at most a third of lease_s, or one late beat loses the lease")
        bad = [n for n in self.env_allow if not re.fullmatch(SECRET_REF, n)]
        if bad:
            raise ValueError(f"env_allow needs plain variable names, got {bad}")
        if any(not part for part in self.command):
            raise ValueError("command has an empty argument")
        relative = [p for p in self.sandbox_ro_paths if not Path(p).is_absolute()]
        if relative:
            raise ValueError(f"sandbox_ro_paths must be absolute, got {relative}")
        return self


def load_curator_config(path: str | Path) -> CuratorConfig:
    path = Path(path)
    if path.is_dir():
        path /= "curator.yaml"
    try:
        return CuratorConfig.model_validate(yaml.safe_load(path.read_text()))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f"Invalid curator config {path}: {exc}") from exc


class Job(Model):
    id: str
    tenant_slug: str
    batch_key: str
    state: Literal["queued", "running", "done", "failed"]
    input: dict[str, Any]
    output: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    failures: int
    not_before: datetime | None = None
    lease_expires_at: datetime | None = None
    error: str | None = None


@dataclass
class RunReport:
    """outcome: done | requeued | failed | shabbat | lost | idle. `reason`/`code` say why (idle: empty, not_due,
    quota, concurrency, shabbat; `code` is the Shabbat verdict code, so `error_*` can be told from a real window)."""
    outcome: str
    job_id: str | None = None
    reason: str | None = None
    code: str | None = None
    resume_at: datetime | None = None
    slots: list[str] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Claim:
    job: Job
    token: str


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ts(at: datetime) -> str:
    # Fixed width, so SQL text comparison is time comparison.
    return at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _clip(text: str, limit: int = ERROR_TEXT) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def slot_id_for(tenant_slug: str, batch_key: str, index: int) -> str:
    """The idempotency key of one proposal: the same batch and position always name the same slot."""
    if batch_key.startswith(BOT_BATCH_PREFIX):
        batch_key = batch_key.partition(BOT_ATTEMPT_SUFFIX)[0]
    return str(uuid5(SLOT_NAMESPACE, f"{tenant_slug}\x1f{batch_key}\x1f{index}"))


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate key {key!r}")
        out[key] = value
    return out


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def parse_output(raw: bytes, *, max_bytes: int) -> dict[str, Any]:
    """Strict reading of the curator's stdout. Anything but one contract-valid JSON object is a ContractError."""
    if len(raw) > max_bytes:
        raise ContractError(f"output is larger than {max_bytes} bytes")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys, parse_constant=_reject_constant)
    except UnicodeDecodeError as exc:
        raise ContractError(f"output is not UTF-8: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        raise ContractError(f"output is not one JSON document: {_clip(str(exc), 200)}") from exc
    errors = sorted(_VALIDATOR.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])
    if errors:
        shown = "; ".join(f"/{'/'.join(str(p) for p in e.absolute_path)}: {_clip(e.message, 200)}" for e in errors[:5])
        raise ContractError(f"{len(errors)} contract violation(s): {shown}")
    return data


def _child_setup(lifetime_s: int) -> Callable[[], None]:
    """What the curator process does to itself between fork and exec.

    The alarm is the last line of the stop contract: it survives exec, so when the runner is killed with SIGKILL (and
    nobody is left to enforce `timeout_s`) the curator still ends at its own deadline. The start gate leaves room for
    a whole `timeout_s` before the Shabbat window, so the orphan is gone before the window opens."""
    def setup() -> None:
        resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT_BYTES, FILE_LIMIT_BYTES))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.alarm(lifetime_s)
    return setup


def _remove_tree(root: Path) -> None:
    for dirpath, _, _ in os.walk(root):  # read-only staging directories must be writable again to be removed
        try:
            os.chmod(dirpath, 0o700)
        except OSError:
            pass
    shutil.rmtree(root, ignore_errors=True)


def _kill_group(proc: subprocess.Popen) -> None:
    """The curator is stateless, so there is nothing to shut down gracefully: the whole group gets SIGKILL."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


class CuratorRunner:
    def __init__(self, store: Store, tenant: Tenant, config: CuratorConfig, *, tenant_dir: Path | None = None,
                 facts: FactsPolicy | None = None, clock: Callable[[], datetime] = _utcnow,
                 worker_id: str | None = None, workdir_root: Path | None = None,
                 preview: Callable[[Asset], Path | None] | None = None, bot_media_dir: Path | None = None):
        """`preview(asset)` names a small JPEG/PNG of the asset (a still or a contact sheet of a video). When it
        returns one, the curator gets that image instead of a copy of the original."""
        self.store, self.tenant, self.config, self.clock = store, tenant, config, clock
        self.preview = preview
        self.bot_media_dir = bot_media_dir.resolve() if bot_media_dir is not None else None
        self.tenant_dir = None if tenant_dir is None else Path(tenant_dir).resolve()
        self.facts = facts
        self.worker_id = worker_id or f"{os.uname().nodename}:{os.getpid()}:{secrets.token_hex(3)}"
        self.workdir_root = Path(workdir_root) if workdir_root else Path(tempfile.gettempdir())
        self.workdir_root.mkdir(parents=True, exist_ok=True)
        # The start gate leaves room for a whole run: a job that cannot finish before the window is not started.
        self._start_lead_min = math.ceil(config.timeout_s / 60)
        if store.db.execute("SELECT 1 FROM tenant WHERE tenant_slug=?", (tenant.slug,)).fetchone() is None:
            raise CuratorConfigError(f"tenant {tenant.slug} is not registered in the store (Store.register first)")
        if tenant.facts_ref is not None and facts is None:
            # A tenant with a facts file must never get free prose past the curator.
            raise CuratorConfigError(f"tenant {tenant.slug} has facts_ref but no FactsPolicy was given")
        if facts is not None and facts.tenant_slug != tenant.slug:
            raise CuratorConfigError(f"facts policy belongs to tenant {facts.tenant_slug}, not {tenant.slug}")
        foreign = [code for code in tenant.languages.content if code.lower().split("-")[0] != "en"]
        if facts is not None and facts.prose_words is None and foreign:
            raise CuratorConfigError(f"tenant {tenant.slug} writes in {foreign}, the claim vocabulary is English: "
                                     "claims.yaml needs prose_words")
        if self.tenant_dir is not None:
            self._inside_tenant_dir(tenant.policy_file)  # fail now, not on the first run
        if config.prompt_file is not None:
            self._prompt_path()
        self._input_file_paths()  # fail now, not on the first run
        self._check_env_allow()
        self._jail, self._executable = self._build_jail() if config.sandbox == "bwrap" else (None, None)

    # --- configuration guards -----------------------------------------------------------------------------------

    def _inside_tenant_dir(self, name: str) -> Path:
        if self.tenant_dir is None:
            raise CuratorConfigError(f"{name} needs tenant_dir")
        path = (self.tenant_dir / name).resolve()
        if not path.is_relative_to(self.tenant_dir) or not path.is_file():
            raise CuratorConfigError(f"{name} must be a file inside the tenant directory")
        return path

    def _prompt_path(self) -> Path:
        assert self.config.prompt_file is not None
        return self._inside_tenant_dir(self.config.prompt_file)

    def _input_file_paths(self) -> list[tuple[str, Path]]:
        """`config.input_files` as (name inside input/, real file). Anything that could reach outside the tenant
        directory or replace a file the runner stages itself is a CuratorConfigError. The same check runs again
        when the files are copied, so a file swapped for a link after construction is caught there."""
        names = self.config.input_files
        if not names:
            return []
        if len(names) > MAX_INPUT_FILES:
            raise CuratorConfigError(f"input_files names {len(names)} files, at most {MAX_INPUT_FILES} are allowed")
        found: list[tuple[str, Path]] = []
        for name in names:
            parts = name.split("/")
            if (not name or name.startswith("/") or "\\" in name or "\0" in name
                    or any(part in ("", ".", "..") for part in parts)):
                raise CuratorConfigError(f"input_files entry {name!r} must be a relative path inside the tenant "
                                         "directory (no absolute path, no `..`, no empty parts)")
            if name in INPUT_RESERVED or parts[0] in INPUT_RESERVED_DIRS or parts[0] in INPUT_RESERVED:
                raise CuratorConfigError(f"input_files entry {name!r} would replace a file the runner stages itself")
            if name in dict(found):
                raise CuratorConfigError(f"input_files names {name!r} twice")
            path = self._inside_tenant_dir(name)  # resolves links: one pointing out of the directory fails here
            size = path.stat().st_size
            if size > INPUT_FILE_MAX_BYTES:
                raise CuratorConfigError(f"input_files entry {name!r} is {size} bytes, at most {INPUT_FILE_MAX_BYTES}")
            found.append((name, path))
        return found

    def _secret_names(self) -> set[str]:
        """Every secret name the platform knows, of every tenant: the curator of one tenant must not hold any."""
        db = self.store.db
        names = {c.secret_ref for c in self.tenant.channels}
        names.update(r[0] for r in db.execute("SELECT postiz_api_key_ref FROM tenant WHERE postiz_api_key_ref IS NOT NULL"))
        names.update(json.loads(r[0]).get("secret_ref") for r in db.execute("SELECT config FROM channel"))
        for row in db.execute("SELECT token_ref, secret_token_ref FROM bot_binding"):
            names.update(n for n in row if n)
        names.discard(None)
        return names

    def _check_env_allow(self) -> None:
        clash = sorted(set(self.config.env_allow) & self._secret_names())
        if clash:
            raise CuratorConfigError(f"env_allow names publisher/bot secrets, the curator must not see them: {clash}")

    def _build_jail(self) -> tuple[Bwrap, str]:
        """The jail and the absolute binary it runs, proved by a probe before anything else may use them."""
        found = shutil.which(self.config.command[0])
        if found is None:
            raise CuratorConfigError(f"curator command {self.config.command[0]!r} is not on PATH")
        executable = os.path.realpath(found)
        try:
            jail = Bwrap([Path(executable).parent, *self.config.sandbox_ro_paths])
            jail.verify(self._forbidden(jail), workdir=self.workdir_root)
        except SandboxError as exc:
            raise CuratorConfigError(f"sandbox: {exc}") from exc
        return jail, executable

    def _forbidden(self, jail: Bwrap) -> list[Path]:
        """Existing host paths the curator must not see: our database, this tenant's files and facts, and every
        top-level entry of `/` and of the runner's home that is not on the way to a directory the jail binds."""
        mounted = {Path(p) for p in jail.ro_paths}
        bound = [*mounted, self.workdir_root.resolve()]
        on_the_way = {a for p in bound for a in (p, *p.parents)}
        candidates = [self.store.path, self.store.path.with_suffix(self.store.path.suffix + ".lock")]
        if self.tenant_dir is not None:
            candidates.append(self.tenant_dir)
        if self.bot_media_dir is not None:
            candidates.append(self.bot_media_dir)
        if self.facts is not None:
            candidates += [self.facts.facts.path, self.facts.claims_path]
        out = [Path(p).resolve() for p in candidates]
        # A protected path is exempt only as a bare parent of a mount (an empty directory inside the jail). One that
        # is itself mounted is exactly the leak the probe exists to find, so it stays on the list.
        out = [p for p in out if p.exists() and (p in mounted or p not in on_the_way)]
        # Listed entries that are links into what the jail shows anyway (/lib32 -> usr/lib32) are system, not data.
        shown = [Path("/usr"), *bound]
        own = {"usr", "bin", "lib", "lib64", "sbin", "proc", "dev", "tmp", "etc", "run"}
        for root, skip in ((Path("/"), own), (Path.home(), set())):
            try:
                names = [name for name in os.listdir(root) if name not in skip]
            except OSError:
                continue
            for name in names:
                path = (root / name).resolve()
                if path.exists() and path not in on_the_way and not any(path.is_relative_to(s) for s in shown):
                    out.append(path)
        return sorted(set(out))

    # --- time and Shabbat ---------------------------------------------------------------------------------------

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("the runner clock must return an aware datetime")
        return now

    def _shabbat(self, at: datetime, *, media: str | None = None, lead_min: int = 0) -> shabbat.Verdict:
        try:
            return shabbat.check(at, self.tenant.shabbat_locations, media, lead_min=lead_min)
        except Exception as exc:  # check() never raises; if it does, that is a stop, not a pass
            return shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, f"{type(exc).__name__}: {exc}")

    def _gate(self, at: datetime, *, lead_min: int = 0) -> shabbat.Verdict:
        """May the curator work at `at`? The platform window decides; the tenant's own blackout rules (planner) are
        honoured as well, until admit() and the send gate read shabbat.py themselves (DEBT from T1.2)."""
        verdict = self._shabbat(at, lead_min=lead_min)
        if not verdict.allowed:
            return verdict
        try:
            held = blackout_violations(at, self.tenant)
        except Exception as exc:
            return shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, f"blackout: {type(exc).__name__}: {exc}")
        if held:
            return shabbat.Verdict(False, shabbat.Code.IN_WINDOW, "; ".join(held), window=verdict.window)
        return verdict

    def _safe_gate(self, *, lead_min: int = 0) -> tuple[shabbat.Verdict, datetime | None]:
        """The Shabbat verdict for now, with no way to raise: a broken clock or a broken check is a deny."""
        try:
            at = self._now()
        except Exception as exc:
            return shabbat.Verdict(False, shabbat.Code.ERR_INTERNAL, f"clock: {type(exc).__name__}: {exc}"), None
        return self._gate(at, lead_min=lead_min), at

    def _day_start(self, now: datetime) -> datetime:
        zone = ZoneInfo(self.tenant.timezone)
        local = now.astimezone(zone)
        return datetime(local.year, local.month, local.day, tzinfo=zone).astimezone(timezone.utc)

    # --- queue --------------------------------------------------------------------------------------------------

    def _job(self, row: Any) -> Job:
        def at(value: str | None) -> datetime | None:
            return None if value is None else datetime.fromisoformat(value)

        def load(value: str | None) -> Any:
            return None if value is None else json.loads(value)

        return Job(id=row["id"], tenant_slug=row["tenant_slug"], batch_key=row["batch_key"], state=row["state"],
                   input=load(row["input"]), output=load(row["output"]), result=load(row["result"]),
                   failures=row["failures"], not_before=at(row["not_before"]),
                   lease_expires_at=at(row["lease_expires_at"]), error=row["error"])

    def get_job(self, job_id: str) -> Job:
        row = self.store.db.execute("SELECT * FROM curator_job WHERE tenant_slug=? AND id=?",
                                    (self.tenant.slug, job_id)).fetchone()
        if row is None:
            raise ValueError(f"curator job {job_id} not found for tenant {self.tenant.slug}")
        return self._job(row)

    def jobs(self, state: str | None = None) -> list[Job]:
        query, params = "SELECT * FROM curator_job WHERE tenant_slug=?", [self.tenant.slug]
        if state is not None:
            query, params = query + " AND state=?", [*params, state]
        return [self._job(r) for r in self.store.db.execute(query + " ORDER BY enqueued_at,id", params)]

    def runs(self, job_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.store.db.execute(
            "SELECT run_no,worker,started_at,ended_at,outcome,detail FROM curator_run "
            "WHERE tenant_slug=? AND job_id=? ORDER BY run_no", (self.tenant.slug, job_id))]

    def enqueue(self, batch_key: str, asset_ids: Sequence[str], *, notes: str = "") -> str:
        """Queue a batch. Idempotent per `batch_key`: a repeat with the same input returns the same job id, a repeat
        with other input is a BatchKeyConflict. Only assets of this tenant can be named."""
        if not isinstance(batch_key, str) or not BATCH_KEY.fullmatch(batch_key):
            raise ValueError("batch_key must be 1-200 characters of [A-Za-z0-9:_.@-], starting with a letter or digit")
        given = list(asset_ids)
        ids = sorted(set(given))
        if not ids or len(ids) != len(given) or not all(isinstance(i, str) for i in given):
            raise ValueError("asset_ids must be a non-empty list of ids without duplicates")
        if len(ids) > self.config.max_assets:
            raise ValueError(f"a batch holds at most {self.config.max_assets} assets")
        if not isinstance(notes, str) or len(notes) > MAX_NOTES:
            raise ValueError(f"notes must be text of at most {MAX_NOTES} characters")
        for asset_id in ids:
            self._asset(asset_id)
        payload = json.dumps({"asset_ids": ids, "notes": notes}, sort_keys=True, ensure_ascii=False)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with immediate(self.store.db):
            row = self.store.db.execute("SELECT id,input_hash FROM curator_job WHERE tenant_slug=? AND batch_key=?",
                                        (self.tenant.slug, batch_key)).fetchone()
            if row is not None:
                if row["input_hash"] != digest:
                    raise BatchKeyConflict(f"batch_key {batch_key!r} is already taken by a job with different input")
                return row["id"]
            job_id = new_id()
            self.store.db.execute(
                """INSERT INTO curator_job(id,tenant_slug,batch_key,input,input_hash,state,enqueued_at)
                VALUES(?,?,?,?,?,'queued',?)""",
                (job_id, self.tenant.slug, batch_key, payload, digest, _ts(self._now())))
            self.store._event(self.tenant.slug, "curator_job_queued",
                              details={"job_id": job_id, "batch_key": batch_key, "assets": len(ids)})
            return job_id

    def _asset(self, asset_id: str) -> Asset:
        row = self.store.db.execute("SELECT data FROM asset WHERE tenant_slug=? AND id=?",
                                    (self.tenant.slug, asset_id)).fetchone()
        if row is None:
            raise ValueError(f"asset {asset_id!r} does not belong to tenant {self.tenant.slug}")
        asset = Asset.model_validate_json(row["data"])
        if asset.tenant_slug != self.tenant.slug or asset.id != asset_id:
            raise ValueError("asset payload tenant/id mismatch")
        return asset

    # --- lease, fencing, recovery -------------------------------------------------------------------------------

    def _close_run(self, job_id: str, outcome: str, detail: str | None, now: datetime) -> None:
        self.store.db.execute(
            "UPDATE curator_run SET outcome=?,ended_at=?,detail=? WHERE tenant_slug=? AND job_id=? AND outcome IS NULL",
            (outcome, _ts(now), None if detail is None else _clip(detail), self.tenant.slug, job_id))

    def _after_failure(self, row: Any, now: datetime, error: str) -> str:
        """Spend one attempt (inside the caller's transaction). Out of attempts: final `failed`, else back in line."""
        failures = row["failures"] + 1
        if failures >= self.config.max_attempts:
            self.store.db.execute(
                """UPDATE curator_job SET state='failed',failures=?,error=?,finished_at=?,not_before=NULL,lease_owner=NULL,
                lease_token=NULL,lease_expires_at=NULL WHERE id=?""", (failures, _clip(error), _ts(now), row["id"]))
            self.store._event(self.tenant.slug, "curator_job_failed",
                              details={"job_id": row["id"], "batch_key": row["batch_key"], "error": _clip(error, 300)})
            return "failed"
        retry_at = now + timedelta(seconds=self.config.retry_delay_s)
        self.store.db.execute(
            """UPDATE curator_job SET state='queued',failures=?,error=?,not_before=?,lease_owner=NULL,lease_token=NULL,
            lease_expires_at=NULL WHERE id=?""", (failures, _clip(error), _ts(retry_at), row["id"]))
        return "queued"

    def recover(self) -> list[str]:
        """Take back the jobs of workers whose lease ran out (they crashed, were killed or stalled). The attempt is
        spent, so a job that kills its worker cannot loop forever. The orphaned subprocess of a dead worker is not
        found by pid (pid reuse would make that dangerous); it has no key and no database handle, and the
        directory it works in (which also holds its stdout file) is removed here."""
        now = self._now()
        expired = self.store.db.execute(
            "SELECT id FROM curator_job WHERE tenant_slug=? AND state='running' AND lease_expires_at < ?",
            (self.tenant.slug, _ts(now))).fetchall()
        recovered = []
        for found in expired:
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                row = self.store.db.execute(
                    "SELECT * FROM curator_job WHERE id=? AND state='running' AND lease_expires_at < ?",
                    (found["id"], _ts(now))).fetchone()
                if row is not None:  # else it finished or renewed between the scan and the lock
                    self._close_run(row["id"], "lease_expired", f"worker {row['lease_owner']} stopped renewing", now)
                    self._after_failure(row, now, f"lease expired: worker {row['lease_owner']} did not finish")
                    recovered.append(row["id"])
            if row is not None:
                # Only the directory of the dead lease: the job may already be claimed again, and its new owner
                # works in a directory named after ITS token.
                for leftover in self.workdir_root.glob(f"cf-curator-{row['id']}-{row['lease_token']}-*"):
                    _remove_tree(leftover)
        return recovered

    def _heartbeat(self, claim: _Claim) -> bool:
        """Renew the lease. False = the lease is gone and this worker must stop touching the job."""
        now = self._now()
        with self.store.db:
            return self.store.db.execute(
                "UPDATE curator_job SET heartbeat_at=?,lease_expires_at=? WHERE id=? AND lease_token=? AND state='running'",
                (_ts(now), _ts(now + timedelta(seconds=self.config.lease_s)), claim.job.id, claim.token)).rowcount == 1

    def _claim(self, now: datetime) -> tuple[_Claim | None, str | None]:
        cfg, slug = self.config, self.tenant.slug
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")  # quota and concurrency are decided under the writer lock
            queued = self.store.db.execute(
                "SELECT * FROM curator_job WHERE tenant_slug=? AND state='queued' ORDER BY enqueued_at,id", (slug,)).fetchall()
            if not queued:
                return None, "empty"
            due = [r for r in queued if r["not_before"] is None or r["not_before"] <= _ts(now)]
            if not due:
                return None, "not_due"
            running = self.store.db.execute(
                "SELECT COUNT(*) FROM curator_job WHERE tenant_slug=? AND state='running'", (slug,)).fetchone()[0]
            if running >= cfg.max_concurrent:
                return None, "concurrency"
            runs_today = self.store.db.execute(
                "SELECT COUNT(*) FROM curator_run WHERE tenant_slug=? AND started_at >= ?",
                (slug, _ts(self._day_start(now)))).fetchone()[0]
            for row in due:
                needs_run = row["output"] is None  # a stored output only has to be turned into slots: no LLM run
                if needs_run and runs_today >= cfg.max_runs_per_day:
                    continue
                token = secrets.token_hex(16)
                self.store.db.execute(
                    """UPDATE curator_job SET state='running',lease_owner=?,lease_token=?,lease_expires_at=?,heartbeat_at=?,
                    not_before=NULL WHERE id=?""",
                    (self.worker_id, token, _ts(now + timedelta(seconds=cfg.lease_s)), _ts(now), row["id"]))
                if needs_run:
                    run_no = self.store.db.execute("SELECT COALESCE(MAX(run_no),0)+1 FROM curator_run WHERE job_id=?",
                                                   (row["id"],)).fetchone()[0]
                    # Journal first: the run exists (and counts against the quota) before the subprocess does.
                    self.store.db.execute(
                        "INSERT INTO curator_run(id,tenant_slug,job_id,run_no,worker,started_at) VALUES(?,?,?,?,?,?)",
                        (new_id(), slug, row["id"], run_no, self.worker_id, _ts(now)))
                fresh = self.store.db.execute("SELECT * FROM curator_job WHERE id=?", (row["id"],)).fetchone()
                return _Claim(self._job(fresh), token), None
            return None, "quota"

    # --- running ------------------------------------------------------------------------------------------------

    def run_next(self) -> RunReport:
        """Recover dead leases, then run at most one job to the end. Never raises for a curator failure."""
        now = self._now()
        self._check_env_allow()
        self.recover()
        verdict = self._gate(now, lead_min=self._start_lead_min)
        if not verdict.allowed:
            return RunReport("idle", reason="shabbat", code=verdict.code.value, resume_at=verdict.resume_at)
        claim, idle = self._claim(now)
        if claim is None:
            return RunReport("idle", reason=idle)
        if claim.job.output is None:
            stopped = self._run_curator(claim)
            if stopped is not None:
                return stopped
            claim.job = self.get_job(claim.job.id)
        return self._materialize(claim)

    def drain(self, *, limit: int = 100) -> list[RunReport]:
        reports: list[RunReport] = []
        for _ in range(limit):
            reports.append(self.run_next())
            if reports[-1].outcome == "idle":
                break
        return reports

    def _run_curator(self, claim: _Claim) -> RunReport | None:
        """Run the subprocess once. None = the validated output is stored; otherwise the report that ends this pass."""
        job = claim.job
        root = Path(tempfile.mkdtemp(prefix=f"cf-curator-{job.id}-{claim.token}-", dir=self.workdir_root))
        try:
            try:
                box = self._stage(root, job)
            except CuratorInputError as exc:
                return self._fail(claim, "failed", f"input: {exc}")
            if not self._heartbeat(claim):  # staging copies files and can take a while
                return RunReport("lost", job.id, reason="lease lost while the input was staged")
            # Staging took time too: the gate of run_next() is stale by now. Ask again, for a whole run, right
            # before the process exists.
            verdict, _ = self._safe_gate(lead_min=self._start_lead_min)
            if not verdict.allowed:
                return self._suspend(claim, verdict)
            status, verdict, detail = self._spawn(claim, root, box)
            if status == "lease_lost":
                return RunReport("lost", job.id, reason="lease lost while the curator was running")
            if status == "shabbat":
                assert verdict is not None
                return self._suspend(claim, verdict)
            if status in ("timeout", "overflow", "spawn_failed", "failed"):
                return self._fail(claim, "timeout" if status == "timeout" else "failed", detail)
            try:
                with (root / "stdout").open("rb") as out:
                    raw = out.read(self.config.max_output_bytes + 1)
                self._refuse_echoed_secrets(raw)
                output = parse_output(raw, max_bytes=self.config.max_output_bytes)
                if job.batch_key.startswith(BOT_BATCH_PREFIX) and len(output["slots"]) > 1:
                    raise ContractError("a bot batch can propose at most one slot")
            except ContractError as exc:
                return self._fail(claim, "invalid", str(exc))
            if not self._store_output(claim, output):
                return RunReport("lost", job.id, reason="lease lost before the output was stored")
            return None
        finally:
            _remove_tree(root)

    def _refuse_echoed_secrets(self, raw: bytes) -> None:
        """The curator holds its own LLM token in its environment (a file tool can read /proc/self/environ), and its
        answer goes to the journal and to the approver. An answer that carries the value of an `env_allow`
        variable is refused before it is stored."""
        for name in self.config.env_allow:
            value = os.environ.get(name, "")
            if len(value) >= 12 and value.encode() in raw:
                raise ContractError(f"output carries the value of {name}")

    def _spawn(self, claim: _Claim, root: Path, box: Path) -> tuple[str, shabbat.Verdict | None, str]:
        """Start the curator and wait for it. Returns (status, shabbat verdict, detail); the process group is dead
        on return, whatever happened."""
        argv = [self._substitute(part, box) for part in self.config.command]
        if self._jail is not None:
            argv = self._jail.argv([self._executable, *argv[1:]], box)
        prompt = box / "input" / "prompt.md"
        with (root / "stdout").open("wb") as out, (root / "stderr").open("wb") as err, \
                (prompt.open("rb") if prompt.is_file() else nullcontext(subprocess.DEVNULL)) as stdin:
            try:
                proc = subprocess.Popen(argv, cwd=box, env=self._child_env(claim.job, box), stdin=stdin, stdout=out,
                                        stderr=err, start_new_session=True, close_fds=True,
                                        preexec_fn=_child_setup(math.ceil(self.config.timeout_s)))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return "spawn_failed", None, f"cannot start the curator command: {exc}"
            try:
                status, verdict = self._supervise(claim, proc, root / "stdout")
            finally:
                _kill_group(proc)
        if status == "exit" and proc.returncode == -signal.SIGALRM:  # its own deadline fired just before ours
            status = "timeout"
        if status == "exit" and proc.returncode != 0:
            allowed = [os.environ[name].encode() for name in self.config.env_allow if os.environ.get(name)]
            with (root / "stderr").open("rb") as stream:
                # Read enough before the tail to redact a value crossing its boundary.
                length = 500 + max(map(len, allowed), default=0)
                size = stream.seek(0, os.SEEK_END)
                stream.seek(max(0, size - length))
                tail = stream.read()
            for value in sorted(allowed, key=len, reverse=True):
                tail = tail.replace(value, b"[redacted]")
            detail = tail[-500:].decode("utf-8", "replace").strip()
            return "failed", None, f"curator exited with code {proc.returncode}: {detail}"
        if status == "timeout":
            return status, None, f"curator ran longer than {self.config.timeout_s}s"
        if status == "overflow":
            return status, None, f"curator printed more than {self.config.max_output_bytes} bytes"
        return status, verdict, ""

    def _supervise(self, claim: _Claim, proc: subprocess.Popen, stdout: Path) -> tuple[str, shabbat.Verdict | None]:
        cfg = self.config
        deadline = time.monotonic() + cfg.timeout_s
        until_window: float | None = None
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout", None
            step = min(cfg.heartbeat_s, remaining, until_window if until_window is not None else cfg.heartbeat_s)
            try:
                proc.wait(timeout=max(step, 0.01))
                return "exit", None
            except subprocess.TimeoutExpired:
                pass
            verdict, at = self._safe_gate()  # inside the window, or any doubt: stop now
            if not verdict.allowed:
                return "shabbat", verdict
            until_window = (verdict.window.start - at).total_seconds() if verdict.window and at else None
            if not self._heartbeat(claim):
                return "lease_lost", None
            if stdout.stat().st_size > cfg.max_output_bytes:
                return "overflow", None

    def _fail(self, claim: _Claim, outcome: str, detail: str) -> RunReport:
        now = self._now()
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            row = self.store.db.execute("SELECT * FROM curator_job WHERE id=? AND lease_token=? AND state='running'",
                                        (claim.job.id, claim.token)).fetchone()
            if row is None:
                return RunReport("lost", claim.job.id, reason=f"lease lost, not recorded: {_clip(detail, 200)}")
            self._close_run(claim.job.id, outcome, detail, now)
            state = self._after_failure(row, now, f"{outcome}: {detail}")
        return RunReport("failed" if state == "failed" else "requeued", claim.job.id, reason=f"{outcome}: {_clip(detail, 300)}")

    def _suspend(self, claim: _Claim, verdict: shabbat.Verdict) -> RunReport:
        """Back to the queue at the Shabbat boundary. No attempt is spent: the curator did nothing wrong."""
        now = self._now()
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            changed = self.store.db.execute(
                """UPDATE curator_job SET state='queued',not_before=?,lease_owner=NULL,lease_token=NULL,lease_expires_at=NULL
                WHERE id=? AND lease_token=? AND state='running'""",
                (None if verdict.resume_at is None else _ts(verdict.resume_at), claim.job.id, claim.token)).rowcount
            if changed != 1:
                return RunReport("lost", claim.job.id, reason="lease lost before the Shabbat stop was recorded")
            self._close_run(claim.job.id, "shabbat", f"{verdict.code.value}: {verdict.reason}", now)
            self.store._event(self.tenant.slug, "curator_job_stopped",
                              details={"job_id": claim.job.id, "code": verdict.code.value, "reason": verdict.reason})
        return RunReport("shabbat", claim.job.id, reason=verdict.reason, code=verdict.code.value,
                         resume_at=verdict.resume_at)

    def _store_output(self, claim: _Claim, output: dict[str, Any]) -> bool:
        now = self._now()
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            changed = self.store.db.execute(
                "UPDATE curator_job SET output=? WHERE id=? AND lease_token=? AND state='running' AND output IS NULL",
                (json.dumps(output, ensure_ascii=False, sort_keys=True), claim.job.id, claim.token)).rowcount
            if changed != 1:
                return False
            self._close_run(claim.job.id, "ok", None, now)
        return True

    # --- sandbox ------------------------------------------------------------------------------------------------

    def _substitute(self, part: str, box: Path) -> str:
        values = {"{box}": box, "{input_dir}": box / "input", "{contract}": box / "input" / "contract.json",
                  "{contract_json}": CONTRACT_INLINE, "{prompt}": box / "input" / "prompt.md"}
        for token, value in values.items():
            part = part.replace(token, str(value))
        return part

    def _child_env(self, job: Job, box: Path) -> dict[str, str]:
        """Nothing is inherited. HOME and TMPDIR are the sandbox; env_allow is the only way a variable gets in."""
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": str(box),
               "TMPDIR": str(box / "tmp"), "LANG": "C.UTF-8", "CF_TENANT": self.tenant.slug,
               "CF_BATCH_KEY": job.batch_key, "CF_INPUT_DIR": str(box / "input"),
               "CF_CONTRACT": str(box / "input" / "contract.json")}
        env.update({name: os.environ[name] for name in self.config.env_allow if name in os.environ})
        return env

    def _stage_preview(self, asset: Asset, number: int, inputs: Path, budget: int) -> tuple[str, int] | None:
        """Copy the preview of one asset into the sandbox. A preview that is not a small JPEG/PNG is an input error:
        the hook is ours, so a wrong answer is a bug to see, not a reason to fall back to the original."""
        if self.preview is None:
            return None
        try:
            path = self.preview(asset)
        except Exception as exc:
            raise CuratorInputError(f"preview of asset {asset.id}: {type(exc).__name__}: {exc}") from exc
        if path is None:
            return None
        path = Path(path)
        try:
            size = path.stat().st_size
            if not path.is_file() or size > PREVIEW_MAX_BYTES:
                raise CuratorInputError(f"preview of asset {asset.id} is not a file of at most {PREVIEW_MAX_BYTES} bytes")
            with path.open("rb") as handle:
                head = handle.read(8)
        except OSError as exc:
            raise CuratorInputError(f"preview of asset {asset.id}: {exc}") from exc
        suffix = next((ext for magic, ext in _IMAGE_MAGIC.items() if head.startswith(magic)), None)
        if suffix is None:
            raise CuratorInputError(f"preview of asset {asset.id} is neither JPEG nor PNG")
        if size > budget:
            return None
        target = inputs / "previews" / f"{number:03d}{suffix}"
        shutil.copyfile(path, target)
        return f"previews/{target.name}", size

    def _planned(self, now: datetime) -> list[dict[str, Any]]:
        """Slots already in the plan for the next weeks: their times count against gaps and caps, their media are
        taken. Text is left out: the curator plans around them, it does not rewrite them."""
        return [{"at": _ts(s.at), "kind": s.kind.value, "channels": s.channel_ids,
                 "media": list(dict.fromkeys([*s.media_ids, *s.all_media_ids]))}
                for s in self.store.slots(self.tenant.slug)
                if not s.cancelled and not s.missed and now <= s.at <= now + PLAN_HORIZON]

    def _blocked(self, now: datetime) -> list[dict[str, Any]] | None:
        """Shabbat windows of the next weeks, so the curator proposes times that can pass. Advice only: every slot
        is judged again by `shabbat.check`. None when the windows cannot be computed (the judge then denies)."""
        windows, at = [], now
        while at < now + PLAN_HORIZON and len(windows) < 6:
            verdict = self._shabbat(at)
            if verdict.window is None:
                return None
            windows.append({"start": _ts(verdict.window.start), "end": _ts(verdict.window.end),
                            "places": list(verdict.window.names)})
            at = verdict.window.end + timedelta(minutes=1)
        return windows

    def _stage(self, root: Path, job: Job) -> Path:
        """Build the read-only input of this one batch inside the sandbox directory."""
        box = root / "box"
        inputs = box / "input"
        (inputs / "assets").mkdir(parents=True)
        (inputs / "previews").mkdir()
        (box / "tmp").mkdir()
        descriptors, budget = [], self.config.max_stage_bytes
        for number, asset_id in enumerate(job.input["asset_ids"]):
            try:
                asset = self._asset(asset_id)
            except ValueError as exc:
                raise CuratorInputError(str(exc)) from exc
            entry: dict[str, Any] = {
                "id": asset.id, "kind": asset.kind, "sha256": asset.sha256, "size": asset.size,
                "width": asset.width, "height": asset.height, "duration": asset.duration,
                "captured_at": None if asset.captured_at is None else _ts(asset.captured_at),
                "file": None, "preview": None}
            preview = self._stage_preview(asset, number, inputs, budget)
            if preview is not None:
                entry["preview"], used = preview
                budget -= used
            # Copies, never links: the curator can neither reach the library nor write through to an original.
            elif not asset.source.startswith(("http://", "https://")):
                source = Path(asset.source)
                if self.bot_media_dir is not None and asset.origin == AssetOrigin.BOT:
                    tenant_media = self.bot_media_dir / self.tenant.slug
                    source = (tenant_media / source.name).resolve()
                    if not source.is_relative_to(tenant_media):
                        raise CuratorInputError(f"file of asset {asset.id} is outside the host bot media directory")
                if not source.is_file():
                    raise CuratorInputError(f"file of asset {asset.id} is missing")
                size = source.stat().st_size
                if size <= budget:
                    suffix = re.sub(r"[^A-Za-z0-9.]", "", source.suffix)[:8]
                    target = inputs / "assets" / f"{number:03d}{suffix}"
                    shutil.copyfile(source, target)
                    if asset.sha256 is not None:
                        with target.open("rb") as copy:
                            if hashlib.file_digest(copy, "sha256").hexdigest() != asset.sha256:
                                raise CuratorInputError(f"bytes of asset {asset.id} differ from the pinned sha256")
                    target.chmod(0o400)
                    entry["file"] = f"assets/{target.name}"
                    budget -= size
            descriptors.append(entry)
        tenant = self.tenant
        now = self._now()
        try:
            visual_rules = self._visual_rules()
        except ValueError as exc:
            raise CuratorInputError(str(exc)) from exc
        document = {
            "version": 2, "batch_key": job.batch_key, "now": _ts(now), "notes": job.input["notes"],
            "tenant": {
                "slug": tenant.slug, "name": tenant.name, "kind": tenant.kind.value, "timezone": tenant.timezone,
                "languages": tenant.languages.model_dump(), "approval_mode": tenant.approval_mode.value,
                "channels": [{"id": c.id, "type": c.type, "capabilities": list(c.capabilities), "voice": c.voice,
                              "caption_limit": CAPTION_LIMITS.get(c.type)} for c in tenant.channels],
                "schedule": {"hours": list(tenant.schedule.hours), "min_gap_minutes": tenant.schedule.min_gap_minutes,
                             "daily_caps": {k.value: v for k, v in tenant.schedule.daily_caps.items()},
                             "per_channel_caps": dict(tenant.schedule.per_channel_caps)}},
            "facts": None if self.facts is None else {"version": self.facts.version,
                                                      "claims": claim_catalog(self.facts),
                                                      "visual_rules": visual_rules},
            "planned": self._planned(now),
            "blocked": self._blocked(now),
            "lead_minutes": dict(shabbat.LEAD_MIN),
            "assets": descriptors}
        (inputs / "input.json").write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        shutil.copyfile(CONTRACT_PATH, inputs / "contract.json")
        try:
            if self.tenant_dir is not None:
                shutil.copyfile(self._inside_tenant_dir(tenant.policy_file), inputs / "policy.md")
            if self.config.prompt_file is not None:
                shutil.copyfile(self._prompt_path(), inputs / "prompt.md")
            if job.batch_key.startswith(BOT_BATCH_PREFIX):
                with (inputs / "prompt.md").open("a", encoding="utf-8") as prompt:
                    prompt.write(BOT_BATCH_PROMPT)
            for name, source in self._input_file_paths():  # copies, like the assets: no link back to the tenant files
                (inputs / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, inputs / name)
        except (CuratorConfigError, OSError) as exc:
            raise CuratorInputError(str(exc)) from exc
        directories = [p for p in inputs.rglob("*") if p.is_dir()]
        for path in inputs.rglob("*"):
            if path.is_file():
                path.chmod(0o400)
        for directory in (*directories, inputs):
            directory.chmod(0o500)
        return box

    # --- from output to slots -----------------------------------------------------------------------------------

    def _materialize(self, claim: _Claim) -> RunReport:
        job = claim.job
        assert job.output is not None
        batch_assets = set(job.input["asset_ids"])
        existing = self.store.slots(self.tenant.slug)
        known = {s.id for s in existing}
        own = {slot_id_for(self.tenant.slug, job.batch_key, i) for i in range(len(job.output["slots"]))}
        published = published_asset_ids(self.store, self.tenant.slug)
        made: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        for index, proposal in enumerate(job.output["slots"]):
            verdict, _ = self._safe_gate()
            if not verdict.allowed:  # resumable: the stored output stays, the slots made so far stay
                return self._suspend(claim, verdict)
            if not self._heartbeat(claim):
                return RunReport("lost", job.id, reason="lease lost while the slots were made")
            slot_id = slot_id_for(self.tenant.slug, job.batch_key, index)
            if slot_id in known:  # made by an earlier, interrupted pass of this very job
                made.append({"index": index, "slot_id": slot_id})
                continue
            if job.batch_key.startswith(BOT_BATCH_PREFIX) and set(proposal["media"]) != batch_assets:
                rejected.append({"index": index, "reasons": ["a bot slot must contain all media from its batch"]})
                continue
            slot, reasons = self._judge(proposal, slot_id, batch_assets, existing, own, published)
            if slot is not None:
                try:
                    if not self._add_slot(claim, slot, own):
                        return RunReport("lost", job.id, reason="lease lost before a slot was made")
                except (ValueError, sqlite3.IntegrityError) as exc:
                    if self.store.db.execute("SELECT 1 FROM slot WHERE tenant_slug=? AND id=?",
                                             (self.tenant.slug, slot_id)).fetchone() is None:
                        slot, reasons = None, [f"store refused the slot: {_clip(str(exc), 200)}"]
            if slot is None:
                rejected.append({"index": index, "reasons": reasons})
                continue
            existing.append(slot)
            known.add(slot_id)
            made.append({"index": index, "slot_id": slot_id})
        return self._complete(claim, made, rejected)

    def _add_slot(self, claim: _Claim, slot: Slot, own: set[str]) -> bool:
        """Make the slot only while this worker still holds the lease, in the same transaction as that check. The
        heartbeat before `_judge` is not enough: a worker can stall after it, lose the lease, and the heir may have
        finished the job (and rejected this very proposal) by the time the stale worker writes. The reservation of
        the frames is read again here, under the writer lock: another batch (max_concurrent > 1) may have taken
        one of them since the snapshot `_judge` worked from. ValueError = refused, the caller records the reason."""
        db = self.store.db
        db.execute("BEGIN IMMEDIATE")
        try:
            held = db.execute("SELECT 1 FROM curator_job WHERE id=? AND lease_token=? AND state='running'",
                              (claim.job.id, claim.token)).fetchone()
            if held is None:
                db.rollback()
                return False
            taken = self._media_taken(slot, self.store.slots(self.tenant.slug), own,
                                      published_asset_ids(self.store, self.tenant.slug))
            if taken:
                raise ValueError("; ".join(taken))
            self.store.add_slot(slot)  # commits on success, rolls back on its own failure
        except BaseException:
            if db.in_transaction:
                db.rollback()
            raise
        return True

    @staticmethod
    def _media_taken(slot: Slot, existing: list[Slot], own: set[str], published: set[str]) -> list[str]:
        """Why the frames of `slot` are not free: already published, or planned by a slot of ANOTHER batch (library
        catalog leaves unsent slots to the curator). Reuse inside one batch is the curator's own editorial choice."""
        reasons = []
        gone = sorted(m for m in slot.media_ids if m in published)
        if gone:
            reasons.append(f"media already published: {gone}")
        for other in existing:
            if other.id in own or other.cancelled or other.missed:
                continue
            taken = sorted({*other.media_ids, *other.all_media_ids} & set(slot.media_ids))
            if taken:
                reasons.append(f"media already planned in slot {other.id}: {taken}")
        return reasons

    def _visual_rules(self) -> dict[str, str]:
        """`visualRules` of the facts file: rule name -> text. A section of the wrong shape raises (fail closed)."""
        if self.facts is None:
            return {}
        rules = self.facts.facts.data.get("visualRules", {})
        if not isinstance(rules, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in rules.items()):
            raise ValueError("visualRules of the facts file must map rule names to texts")
        return dict(rules)

    def _visual_reasons(self, proposal: dict[str, Any], slot: Slot) -> list[str]:
        """The curator's own vision pass must be complete and must not condemn its own frames. `unsure` passes
        here; media QA (T3.7) quarantines a frame whose rule has no `ok`."""
        try:
            rules = self._visual_rules()
        except ValueError as exc:
            return [f"visual: {exc}"]
        given = proposal.get("visual")
        if not rules:
            return ["visual: this tenant has no visual rules, `visual` must be absent"] if given else []
        if given is None:
            return ["visual: a verdict for every media item and every visual rule is required"]
        reasons = []
        stray = sorted(set(given) - set(slot.media_ids))
        if stray:
            reasons.append(f"visual: verdicts for media that are not in the slot: {stray}")
        for media_id in slot.media_ids:
            verdicts = given.get(media_id)
            if verdicts is None:
                reasons.append(f"visual: no verdicts for {media_id}")
                continue
            missing, unknown = sorted(set(rules) - set(verdicts)), sorted(set(verdicts) - set(rules))
            if missing:
                reasons.append(f"visual: {media_id} has no verdict for {missing}")
            if unknown:
                reasons.append(f"visual: {media_id} names unknown rules {unknown}")
            broken = sorted(rule for rule, verdict in verdicts.items() if verdict == "violated")
            if broken:
                reasons.append(f"visual: the curator found {media_id} violates {broken}")
        return reasons

    def _judge(self, proposal: dict[str, Any], slot_id: str, batch_assets: set[str], existing: list[Slot],
               own: set[str], published: set[str]) -> tuple[Slot | None, list[str]]:
        """Slot or reasons. Contract validity is not enough: the plan's own gates (L0) decide admission.

        The caption the slot keeps is the RENDERED one (claims written by the factory from FactClaim); the
        placeholders and the declared claims stay in the job's stored output for the journal."""
        composed = compose(proposal["caption"], proposal["claims"], self.facts)
        try:
            slot = Slot(id=slot_id, tenant_slug=self.tenant.slug, at=proposal["at"], kind=proposal["kind"],
                        channel_ids=proposal["channels"], caption=composed.text if composed.ok else proposal["caption"],
                        media_ids=proposal["media"])
        except ValidationError as exc:
            return None, [f"invalid slot: {_clip(exc.errors()[0]['msg'], 200)}"]
        reasons = [_clip(r, 300) for r in composed.reasons]
        reasons.extend(_clip(r, 300) for r in self._visual_reasons(proposal, slot))
        outside = [m for m in slot.media_ids if m not in batch_assets]
        if outside:
            reasons.append(f"media outside the batch: {sorted(outside)}")
        reasons.extend(self._media_taken(slot, existing, own, published))
        if slot.at <= self._now():
            reasons.append("slot time is not in the future")
        for channel_id in slot.channel_ids:
            try:
                channel_type = self.tenant.channel(channel_id).type
            except ValueError:
                continue  # admit() names the unknown channel
            limit = CAPTION_LIMITS.get(channel_type)
            if limit is not None and len(slot.caption) > limit:
                reasons.append(f"caption has {len(slot.caption)} characters, {channel_type} takes {limit}")
        media_class = None
        if not outside:
            try:
                kinds = [a.kind for a in self.store.media(slot)]
                media_class = "video" if "video" in kinds else "photo" if kinds else None
                if slot.kind == Kind.REEL and kinds != ["video"]:
                    reasons.append("a reel is exactly one video")
            except ValueError as exc:
                reasons.append(f"media: {_clip(str(exc), 200)}")
        # planner.admit() does not read shabbat_locations yet (DEBT); the slot time is checked here as well.
        window = self._shabbat(slot.at, media=media_class)
        if not window.allowed:
            reasons.append(f"shabbat: {window.code.value}: {window.reason}")
        # Approval is asked for after planning, by a card to the approver. L0 judges the content, so the candidate
        # is evaluated as approved; the real approval gate is the send gate.
        candidate = slot.model_copy(update={"approved_version": slot.version})
        reasons.extend(f"admit: {v}" for v in admit(candidate, self.tenant, existing))
        return (None, reasons) if reasons else (slot, [])

    def _complete(self, claim: _Claim, made: list[dict[str, Any]], rejected: list[dict[str, Any]]) -> RunReport:
        now = self._now()
        result = {"slots": made, "rejected": rejected}
        with self.store.db:
            self.store.db.execute("BEGIN IMMEDIATE")
            changed = self.store.db.execute(
                """UPDATE curator_job SET state='done',result=?,error=NULL,finished_at=?,lease_owner=NULL,lease_token=NULL,
                lease_expires_at=NULL,not_before=NULL WHERE id=? AND lease_token=? AND state='running'""",
                (json.dumps(result, ensure_ascii=False, sort_keys=True), _ts(now), claim.job.id, claim.token)).rowcount
            if changed != 1:
                return RunReport("lost", claim.job.id, reason="lease lost before the job was marked done")
            self.store._event(self.tenant.slug, "curator_job_done", details={
                "job_id": claim.job.id, "batch_key": claim.job.batch_key, "slots": len(made), "rejected": len(rejected)})
        return RunReport("done", claim.job.id, slots=[m["slot_id"] for m in made], rejected=rejected)
