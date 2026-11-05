"""Media QA before approval: what a picture or a reel shows and says, checked against the approved facts
(PLAN F3 T3.7, sections 7.3 and 7.1, changelog H09, inventory row MED-5).

`facts.py` checks the TEXT of a post. This module closes the other channels through which a claim reaches the
audience: words burned into a frame, words spoken in the audio, and the pictures themselves (`visualRules`).

What one run does, in order (each step is a stage in the report):

* probe   ffprobe: the file decodes and is publishable (H.264, yuv420p, SAR 1:1, size, duration)
* ocr     key frames of a video (a photo is its own frame) are read by an OCR engine, the text goes through
          `FactsPolicy.check_text`
* speech  the audio goes to a transcription provider chain (Groq whisper from env keys), the transcript goes
          through `FactsPolicy.check_text`. No provider configured = the stage is `skipped`, said out loud
* visual  every rule of `visualRules` needs a verdict from a vision pass or a person, or the file must be one of
          the exact pre-approved files for that rule (a changed file loses the approval with its sha256)

Result of a run, `QaStatus`:

* REJECTED     a definite violation: an unapproved claim in a frame or in speech, a violated visual rule,
               unreadable or unpublishable media. A person cannot release it, the material must be replaced.
* INCOMPLETE   a stage did not finish: deadline, Shabbat window, crash, tool or provider failure, facts file
               changed under the run. Retry later. A killed run leaves the `incomplete` row it began with.
* QUARANTINED  automation cannot decide and a person must look: a doubtful OCR word that would change the
               verdict, a stage `skipped` for lack of an engine or provider, a visual rule nobody reviewed.
               `QaLedger.review` lets an approver release or reject it.
* PASSED       every stage ran and found nothing.

`qa_blockers` is what `/policy/admit` calls (inventory MED-5): it lets a slot pass only for media whose LATEST
result is PASSED (or released by a person) against the facts files as they are NOW (re-read at the gate), the claims
digest and QA version, and only if the same bytes were never REJECTED under those facts. Anything else, including
"never checked", "still running" and "facts unreadable", is a blocker.

Long-job contract (inventory class LEASE, invariant I4): the run starts only if `now + max_runtime` ends before
the next Shabbat window opens, every tool is killed with its process group at the deadline, the network call to
a provider checks the window right before it is made, and the temporary frames and audio are removed with the
run. Errors in the window calculation deny (fail closed). The subprocess launcher is injected (`runner`) so the
shared deadline runner of T3.8 replaces `run_subprocess` without touching the stages.

MANIFEST: the ledger carries `tenant_slug` in every row with composite keys; the journal row for an external
call is written BEFORE the call; a lost provider answer is a failed attempt of a read-only analysis, never a
publication, so a later run repeats it as a new, journaled run.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any, BinaryIO, Literal, Protocol

import httpx
from pydantic import AwareDatetime, Field

from .. import shabbat
from ..facts import FactsPolicy, FactsReport
from ..models import Asset, Model

QA_VERSION = 1  # bump when the rules of this module change: every stored result becomes stale
STAGES = ("probe", "ocr", "speech", "visual")
Stage = Literal["probe", "ocr", "speech", "visual"]


class QaStatus(StrEnum):
    PASSED = "passed"
    RELEASED = "released"  # was quarantined, a person cleared it
    REJECTED = "rejected"
    QUARANTINED = "quarantined"
    INCOMPLETE = "incomplete"


# --- report -------------------------------------------------------------------------------------------------


class Finding(Model):
    stage: Stage
    severity: Literal["reject", "quarantine"]
    code: str
    detail: str
    match: str | None = None
    at_s: float | None = None  # seconds into the video; None for a photo and for the file as a whole


class StageResult(Model):
    name: Stage
    state: Literal["ok", "not_applicable", "skipped", "incomplete", "not_run"]
    detail: str = ""


class SeenText(Model):
    """What the OCR read or the provider heard, kept for the person who reviews a quarantine."""
    source: Literal["ocr", "speech"]
    at_s: float | None = None
    text: str
    doubtful_text: str = ""  # the same frame read down to the OCR noise floor, when that differs from `text`


class QaReport(Model):
    tenant_slug: str
    asset_sha256: str | None
    kind: str
    run_id: str
    qa_version: int = QA_VERSION
    facts_version: str
    claims_digest: str
    status: QaStatus
    stages: list[StageResult] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    texts: list[SeenText] = Field(default_factory=list)
    claims_used: list[str] = Field(default_factory=list)  # approved claims found in frames or speech
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None


class QaRecord(Model):
    """The latest run of an asset with the person's decision, if any, applied."""
    report: QaReport
    status: QaStatus
    reviewer: str | None = None
    note: str = ""
    reviewed_at: AwareDatetime | None = None


def decide(stages: Iterable[StageResult], findings: Iterable[Finding]) -> QaStatus:
    """A definite violation wins over everything: more work cannot make it acceptable."""
    stages, findings = list(stages), list(findings)
    if any(f.severity == "reject" for f in findings):
        return QaStatus.REJECTED
    if any(s.state in ("incomplete", "not_run") for s in stages):
        return QaStatus.INCOMPLETE
    if any(f.severity == "quarantine" for f in findings) or any(s.state == "skipped" for s in stages):
        return QaStatus.QUARANTINED
    return QaStatus.PASSED


# --- deadline, window and process launching ------------------------------------------------------------------


class QaStop(Exception):
    """The run must stop now and stay unfinished."""
    code = "stop"


class DeadlineExceeded(QaStop):
    code = "deadline"


class WindowClosed(QaStop):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code = code


class ToolMissing(Exception):
    """A program or provider this stage needs is not there. Retrying will not help until someone installs it."""


class ToolFailed(Exception):
    pass


@dataclass(frozen=True)
class Completed:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


class Runner(Protocol):
    def __call__(self, argv: Sequence[str], *, timeout: float) -> Completed: ...


def run_subprocess(argv: Sequence[str], *, timeout: float) -> Completed:
    """Run a program and kill it, children included, when `timeout` seconds pass. Stand-in for the shared
    deadline runner of T3.8 (inventory I4): same call shape, so it can be swapped in as the `runner`."""
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except FileNotFoundError as exc:
        raise ToolMissing(argv[0]) from exc
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # own session: the group is this program and its children
        except ProcessLookupError:
            pass
        proc.communicate()
        raise DeadlineExceeded(f"{argv[0]} killed after {timeout:.1f} s") from None
    return Completed(proc.returncode, out, err)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Lease:
    """The right to work until `deadline`. It is granted only while the platform window is closed and stays
    closed for the whole `max_runtime` (inventory LEASE: start forbidden if now + max_runtime > W.start)."""
    clock: Callable[[], datetime]
    locations: tuple[Any, ...]
    deadline: datetime
    runner: Runner = run_subprocess

    @classmethod
    def acquire(cls, *, clock: Callable[[], datetime], locations: Iterable[Any], max_runtime: timedelta,
                runner: Runner = run_subprocess) -> "Lease":
        places = tuple(locations)
        now = clock()
        verdict = shabbat.check(now, places)  # never raises; a bad tz, location or sunset denies with error_*
        if not verdict.allowed or verdict.window is None:
            raise WindowClosed(verdict.code.value, verdict.reason)
        if now + max_runtime > verdict.window.start:
            raise WindowClosed("lease_too_long", f"{max_runtime} from {now.isoformat()} runs into the window "
                                                 f"that opens {verdict.window.start.isoformat()}")
        return cls(clock, places, now + max_runtime, runner)

    def remaining(self) -> float:
        left = (self.deadline - self.clock()).total_seconds()
        if left <= 0:
            raise DeadlineExceeded("the lease deadline passed")
        return left

    def gate(self) -> None:
        """Right before an external call: the window is checked again, not once per run."""
        verdict = shabbat.check(self.clock(), self.locations)
        if not verdict.allowed:
            raise WindowClosed(verdict.code.value, verdict.reason)

    def timeout(self, cap: float) -> float:
        return min(cap, self.remaining())

    def run(self, argv: Sequence[str], *, cap: float = 300.0) -> Completed:
        return self.runner(argv, timeout=self.timeout(cap))


# --- probe ---------------------------------------------------------------------------------------------------

_IMAGE_CODECS = frozenset({"mjpeg", "png", "webp"})
_SQUARE = frozenset({None, "", "1:1", "0:1", "N/A"})  # 0:1 and N/A mean "not set", players treat it as square


@dataclass(frozen=True)
class MediaInfo:
    kind: str
    width: int | None
    height: int | None
    duration: float | None
    codec: str | None
    pix_fmt: str | None
    sar: str | None
    has_audio: bool


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_probe(raw: bytes, kind: str) -> tuple[MediaInfo | None, list[Finding]]:
    """ffprobe JSON to `MediaInfo` plus publishability findings. No info means the file is unreadable."""

    def bad(code: str, detail: str) -> Finding:
        return Finding(stage="probe", severity="reject", code=code, detail=detail)

    try:
        data = json.loads(raw)
        streams = [s for s in data["streams"] if isinstance(s, dict)]
        fmt = data.get("format") or {}
    except (ValueError, KeyError, TypeError):
        return None, [bad("probe_unreadable", "ffprobe gave no stream list")]
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        return None, [bad("probe_no_video_stream", "the file has no picture stream")]
    width, height = _number(video.get("width")), _number(video.get("height"))
    duration = _number(video.get("duration"))
    if duration is None:
        duration = _number(fmt.get("duration"))
    info = MediaInfo(
        kind=kind, width=int(width) if width else None, height=int(height) if height else None,
        duration=duration, codec=video.get("codec_name"), pix_fmt=video.get("pix_fmt"),
        sar=video.get("sample_aspect_ratio"), has_audio=any(s.get("codec_type") == "audio" for s in streams))
    findings: list[Finding] = []
    if not info.width or not info.height or info.width <= 0 or info.height <= 0:
        findings.append(bad("probe_dimensions", "width and height are missing: Telegram would stretch it"))
    if kind == "photo":
        if info.codec not in _IMAGE_CODECS:
            findings.append(bad("probe_image_format", f"photo codec {info.codec!r}, QA reads JPEG, PNG or WebP derivatives"))
        return info, findings
    if not info.duration or info.duration <= 0:
        findings.append(bad("probe_duration", "a video without a duration"))
    if info.codec != "h264":
        findings.append(bad("probe_codec", f"video codec {info.codec!r}, expected h264"))
    if info.pix_fmt != "yuv420p":
        findings.append(bad("probe_pix_fmt", f"pixel format {info.pix_fmt!r}, expected yuv420p"))
    if info.sar not in _SQUARE:
        findings.append(bad("probe_sar", f"sample aspect ratio {info.sar!r}, expected 1:1"))
    return info, findings


_END_BACK = 0.25  # the last frame is taken this far before the end: a seek to the very end can return no frame


def frame_times(duration: float, *, interval: float, max_frames: int) -> list[float]:
    """Midpoints of equal slices of the video, about one per `interval` and at most `max_frames`, spread over the
    whole length so a caption shown late is not skipped by a cap, plus the very first and the very last frame:
    title and end cards sit there and no midpoint reaches them. Text that stays on screen for `interval` seconds
    is in some frame as long as the cap is not reached (`MediaQa._ocr` quarantines the video when it is)."""
    count = min(max_frames, max(1, math.ceil(duration / interval)))
    middles = [round((i + 0.5) * duration / count, 3) for i in range(count)]
    return sorted({0.0, *middles, round(max(0.0, duration - _END_BACK), 3)})


# --- OCR -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OcrWord:
    text: str
    conf: float  # 0..100


class OcrEngine(Protocol):
    name: str

    def read(self, image: Path, lease: Lease) -> list[OcrWord]: ...


def parse_tesseract_tsv(text: str) -> list[OcrWord]:
    rows = csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE)
    header = next(rows, None)
    if not header or "conf" not in header or "text" not in header:
        raise ToolFailed("tesseract gave no TSV header")
    level, conf, word = header.index("level"), header.index("conf"), header.index("text")
    out: list[OcrWord] = []
    for row in rows:
        if len(row) <= word or row[level] != "5":  # level 5 = word
            continue
        value, score = row[word].strip(), _number(row[conf])
        if value and score is not None and score >= 0:
            out.append(OcrWord(value, score))
    return out


class TesseractOcr:
    name = "tesseract"

    def __init__(self, languages: str = "eng", *, psm: int = 11, binary: str = "tesseract"):
        self.languages, self.psm, self.binary = languages, psm, binary  # psm 11: sparse text, overlays and captions

    def read(self, image: Path, lease: Lease) -> list[OcrWord]:
        done = lease.run([self.binary, str(image), "stdout", "-l", self.languages, "--psm", str(self.psm), "tsv"], cap=60)
        if done.returncode != 0:
            raise ToolFailed(f"tesseract exit {done.returncode}: {done.stderr[-200:].decode('utf-8', 'replace')}")
        return parse_tesseract_tsv(done.stdout.decode("utf-8", "replace"))


def default_ocr(languages: str = "eng") -> OcrEngine | None:
    """Tesseract when it is installed, otherwise nothing: the OCR stage is then `skipped` and QA quarantines."""
    return TesseractOcr(languages) if shutil.which("tesseract") else None


# --- speech --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Transcript:
    text: str
    provider: str


class ProviderError(Exception):
    pass


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio: Path, lease: Lease) -> Transcript: ...


GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
_MAX_ANSWER = 4 * 1024 * 1024  # a transcript is text; anything bigger is not one
_GROQ_KEY = re.compile(r"^GROQ_KEY_(\d+)$")


class _DeadlineFile:
    """A file handle that stops handing out bytes when the lease ends, so an upload cannot outlive the run."""

    def __init__(self, handle: BinaryIO, lease: Lease):
        self._handle, self._lease = handle, lease

    def read(self, size: int = -1) -> bytes:
        self._lease.remaining()
        return self._handle.read(size)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._handle.seek(offset, whence)

    def tell(self) -> int:
        return self._handle.tell()


class GroqWhisper:
    """Groq whisper over HTTP. Keys are tried in order; a key that is refused (401, 403, 429) hands over to the next.
    The model id is a last-resort constant: pass the live one from the provider catalog when the caller has it."""
    name = "groq"

    def __init__(self, keys: Sequence[str], *, model: str = "whisper-large-v3"):
        self._keys = tuple(k for k in keys if k)
        if not self._keys:
            raise ValueError("GroqWhisper needs at least one key")
        self.model = model

    def __repr__(self) -> str:  # a key must never reach a log through a repr
        return f"GroqWhisper(model={self.model!r}, keys={len(self._keys)})"

    def transcribe(self, audio: Path, lease: Lease) -> Transcript:
        refused = 0
        for key in self._keys:
            lease.gate()  # an external call: the window is checked right before it
            status, body = self._post(key, audio, lease)
            if status in (401, 403, 429):  # refused before any work, so the next key is not a repeat of a done request
                refused += 1
                continue
            if status != 200:
                raise ProviderError(f"groq answered {status}")
            try:
                text = json.loads(body)["text"]
            except (ValueError, KeyError, TypeError):
                raise ProviderError("groq answered without a transcript") from None
            if not isinstance(text, str):  # null, a list or an object is a broken answer, not "nobody speaks"
                raise ProviderError("groq answered with a transcript that is not text")
            return Transcript(text, self.name)
        raise ProviderError(f"groq refused all {refused} keys")

    def _post(self, key: str, audio: Path, lease: Lease) -> tuple[int, bytes]:
        """One request that cannot outlive the lease: the upload and the answer are read in chunks and the deadline is
        checked at every chunk, so a server that drips bytes cannot keep the run alive past the window."""
        try:
            with audio.open("rb") as handle, httpx.Client(timeout=lease.timeout(20.0)) as client, client.stream(
                    "POST", GROQ_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": "content-factory-qa/1"},
                    data={"model": self.model, "response_format": "json", "temperature": "0"},
                    files={"file": (audio.name, _DeadlineFile(handle, lease), "audio/flac")}) as response:
                body = bytearray()
                for chunk in response.iter_bytes():
                    lease.remaining()
                    body += chunk
                    if len(body) > _MAX_ANSWER:
                        raise ProviderError("groq answer is too large")
                lease.remaining()
                return response.status_code, bytes(body)
        except httpx.HTTPError as exc:
            raise ProviderError(f"groq request failed: {type(exc).__name__}") from None


def groq_from_env(environ: Mapping[str, str] | None = None) -> GroqWhisper | None:
    """`GROQ_KEY_1`, `GROQ_KEY_2`, ... in numeric order. No key, no provider: the speech stage says so."""
    environ = os.environ if environ is None else environ
    numbered = sorted((int(m[1]), v) for k, v in environ.items() if (m := _GROQ_KEY.match(k)) and v.strip())
    keys = [v.strip() for _, v in numbered]
    return GroqWhisper(keys) if keys else None


# --- visual rules --------------------------------------------------------------------------------------------

_VERDICTS = frozenset({"ok", "violated"})


def _check_review(review: Mapping[str, str] | None) -> dict[str, str]:
    out = {}
    for rule, verdict in (review or {}).items():
        if verdict not in _VERDICTS:
            raise ValueError(f"visual verdict for {rule!r} must be one of {sorted(_VERDICTS)}, got {verdict!r}")
        out[rule] = verdict
    return out


# --- ledger --------------------------------------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS qa_run (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_slug TEXT NOT NULL,
    asset_sha256 TEXT NOT NULL,
    run_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    report TEXT NOT NULL,
    UNIQUE (tenant_slug, run_id)
);
CREATE INDEX IF NOT EXISTS qa_run_by_asset ON qa_run(tenant_slug, asset_sha256, seq);
CREATE TABLE IF NOT EXISTS qa_event (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_slug TEXT NOT NULL,
    run_id TEXT NOT NULL,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    FOREIGN KEY (tenant_slug, run_id) REFERENCES qa_run(tenant_slug, run_id)
);
CREATE TABLE IF NOT EXISTS qa_review (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_slug TEXT NOT NULL,
    run_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('release','reject')),
    actor TEXT NOT NULL CHECK(length(actor) BETWEEN 1 AND 128),
    note TEXT NOT NULL,
    at TEXT NOT NULL,
    FOREIGN KEY (tenant_slug, run_id) REFERENCES qa_run(tenant_slug, run_id)
);
"""


def _stamp(at: datetime) -> str:
    return at.astimezone(timezone.utc).isoformat()


class QaLedger:
    """QA results, the journal of external calls and the decisions of reviewers.

    Own SQLite file, so this task adds no numbered migration that could collide with a parallel one; fold it into
    the store's migrations when the integration assigns the number. The authorization of a reviewer (is this actor an
    approver of the tenant) belongs to the admin layer that calls `review`, as with `Store.approve`."""

    def __init__(self, path: str | Path):
        self.db = sqlite3.connect(str(path), timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        if str(path) != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)

    def __enter__(self) -> "QaLedger":
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def begin(self, report: QaReport) -> None:
        """First row of a run, status `incomplete`. If the process dies, this row is what blocks admission."""
        if report.asset_sha256 is None:
            raise ValueError("a run is journaled against the sha256 of the bytes it checks")
        with self.db:
            self.db.execute("INSERT INTO qa_run(tenant_slug,asset_sha256,run_id,status,started_at,report) VALUES(?,?,?,?,?,?)",
                            (report.tenant_slug, report.asset_sha256, report.run_id, QaStatus.INCOMPLETE.value,
                             _stamp(report.started_at), report.model_dump_json()))

    def event(self, tenant_slug: str, run_id: str, event: str, at: datetime) -> None:
        with self.db:
            self.db.execute("INSERT INTO qa_event(tenant_slug,run_id,at,event) VALUES(?,?,?,?)",
                            (tenant_slug, run_id, _stamp(at), event))

    def events(self, tenant_slug: str, run_id: str) -> list[str]:
        return [r[0] for r in self.db.execute(
            "SELECT event FROM qa_event WHERE tenant_slug=? AND run_id=? ORDER BY seq", (tenant_slug, run_id))]

    def finish(self, report: QaReport) -> None:
        with self.db:
            done = self.db.execute("UPDATE qa_run SET status=?, finished_at=?, report=? WHERE tenant_slug=? AND run_id=?",
                                   (report.status.value, _stamp(report.finished_at or report.started_at),
                                    report.model_dump_json(), report.tenant_slug, report.run_id))
            if done.rowcount != 1:
                raise ValueError(f"run {report.run_id} was not begun for tenant {report.tenant_slug}")

    def _record(self, row: sqlite3.Row) -> QaRecord:
        report = QaReport.model_validate_json(row["report"])
        review = self.db.execute("SELECT decision, actor, note, at FROM qa_review WHERE tenant_slug=? AND run_id=? "
                                 "ORDER BY seq DESC LIMIT 1", (report.tenant_slug, report.run_id)).fetchone()
        status = report.status
        if review is not None and status == QaStatus.QUARANTINED:  # a person decides only about a quarantine
            status = QaStatus.RELEASED if review["decision"] == "release" else QaStatus.REJECTED
        return QaRecord(report=report, status=status, reviewer=review["actor"] if review else None,
                        note=review["note"] if review else "",
                        reviewed_at=datetime.fromisoformat(review["at"]) if review else None)

    def latest(self, tenant_slug: str, asset_sha256: str) -> QaRecord | None:
        row = self.db.execute("SELECT report FROM qa_run WHERE tenant_slug=? AND asset_sha256=? ORDER BY seq DESC LIMIT 1",
                              (tenant_slug, asset_sha256)).fetchone()
        return None if row is None else self._record(row)

    def rejection(self, tenant_slug: str, asset_sha256: str, *, facts_version: str, claims_digest: str,
                  qa_version: int) -> QaReport | None:
        """An exact violation found on these bytes under these facts and QA rules. It stands over every later run of
        the same bytes: a rerun with a weaker check (no OCR engine, a skipped stage) must not turn it into a quarantine
        that a person can release. It ends only with new bytes, new facts or a new QA version."""
        rows = self.db.execute("SELECT report FROM qa_run WHERE tenant_slug=? AND asset_sha256=? AND status=? ORDER BY seq DESC",
                               (tenant_slug, asset_sha256, QaStatus.REJECTED.value))
        for row in rows:
            report = QaReport.model_validate_json(row["report"])
            if (report.facts_version, report.claims_digest, report.qa_version) == (facts_version, claims_digest, qa_version):
                return report
        return None

    def review(self, tenant_slug: str, run_id: str, *, actor: str, decision: Literal["release", "reject"],
               note: str = "", at: datetime | None = None) -> QaRecord:
        """A person clears or refuses a quarantined run. Only the latest run of its asset, only while quarantined:
        a REJECTED run cannot be released (the material must be replaced) and a stale run cannot be."""
        if decision not in ("release", "reject"):
            raise ValueError("decision must be release or reject")
        if not actor.strip():
            raise ValueError("a decision needs the person who made it")
        row = self.db.execute("SELECT asset_sha256 FROM qa_run WHERE tenant_slug=? AND run_id=?",
                              (tenant_slug, run_id)).fetchone()
        if row is None:
            raise ValueError(f"no QA run {run_id} for tenant {tenant_slug}")
        record = self.latest(tenant_slug, row["asset_sha256"])
        if record is None or record.report.run_id != run_id:
            raise ValueError(f"run {run_id} is not the latest run of its asset, check the newer result")
        if record.report.status != QaStatus.QUARANTINED or record.reviewer is not None:
            raise ValueError(f"run {run_id} is {record.status.value}, only a quarantined run waits for a decision")
        report = record.report
        earlier = self.rejection(tenant_slug, row["asset_sha256"], facts_version=report.facts_version,
                                 claims_digest=report.claims_digest, qa_version=report.qa_version)
        if decision == "release" and earlier is not None:
            raise ValueError(f"run {earlier.run_id} already rejected these bytes under the same facts, replace the material")
        with self.db:
            self.db.execute("INSERT INTO qa_review(tenant_slug,run_id,decision,actor,note,at) VALUES(?,?,?,?,?,?)",
                            (tenant_slug, run_id, decision, actor, note, _stamp(at or _utcnow())))
        updated = self.latest(tenant_slug, row["asset_sha256"])
        assert updated is not None
        return updated


def qa_blockers(ledger: QaLedger, facts: FactsPolicy, tenant_slug: str, assets: Iterable[Asset]) -> list[str]:
    """Reasons a slot with these media may not be admitted. Empty = every picture or video passed QA, or was
    released by a person, against the facts files AS THEY ARE NOW, the current claims digest and QA version.

    Never checked, still running, killed half way, quarantined, rejected (now or by an earlier run of the same
    bytes) and stale all block. The files are read again here, so a long-lived `facts` object cannot vouch for a
    result after a fact was withdrawn or the file became unreadable. The bytes are bound by sha256, so the asset must
    be the derivative that is published, with its digest pinned."""
    assets = list(assets)
    if not assets:
        return []
    if facts.tenant_slug != tenant_slug:
        return [f"media qa: the facts policy is for tenant {facts.tenant_slug!r}, not {tenant_slug!r}"]
    try:
        current = facts.reload()
    except Exception as exc:  # noqa: BLE001 - facts that cannot be read are facts that cannot vouch for anything
        return [f"media qa: the facts files cannot be read now ({type(exc).__name__}), no QA result can be trusted"]
    blockers: list[str] = []
    for asset in assets:
        label = f"media qa: asset {asset.id}"
        if asset.tenant_slug != tenant_slug:
            blockers.append(f"{label} belongs to another tenant")
        elif not asset.sha256:
            blockers.append(f"{label} has no sha256, QA cannot be bound to its bytes")
        elif (record := ledger.latest(tenant_slug, asset.sha256)) is None:
            blockers.append(f"{label} has no QA result")
        elif record.status in (QaStatus.PASSED, QaStatus.RELEASED):
            report = record.report
            if (report.facts_version, report.claims_digest, report.qa_version) != (current.version, current.claims_digest, QA_VERSION):
                blockers.append(f"{label}: QA result is stale (facts, claims or QA rules changed), run it again")
            elif (earlier := ledger.rejection(tenant_slug, asset.sha256, facts_version=current.version,
                                              claims_digest=current.claims_digest, qa_version=QA_VERSION)) is not None:
                blockers.append(f"{label} was rejected by QA in run {earlier.run_id}, a later run does not lift that, "
                                f"replace the material")
        elif record.status == QaStatus.INCOMPLETE:
            why = "; ".join(f"{s.name}: {s.detail}" for s in record.report.stages if s.state in ("incomplete", "not_run")
                            ) or "the run has not finished"
            blockers.append(f"{label}: QA is unfinished ({why})")
        elif record.status == QaStatus.QUARANTINED:
            blockers.append(f"{label} is quarantined, a person has to review it")
        else:
            codes = ", ".join(sorted({f.code for f in record.report.findings if f.severity == "reject"})) or "reviewer"
            blockers.append(f"{label} was rejected by QA ({codes})")
    return blockers


# --- the run -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class QaConfig:
    max_runtime: timedelta = timedelta(minutes=30)
    frame_interval: float = 1.0       # seconds between key frames
    max_frames: int = 120             # a video longer than max_frames * frame_interval is only sampled: a person looks
    ocr_min_conf: float = 60.0        # words at or above this are the text of the frame
    ocr_noise_floor: float = 30.0     # words below this are texture and are ignored; between the two they are doubtful
    max_audio_bytes: int = 24 * 1024 * 1024  # Groq takes 25 MB; longer audio is a person's job


class FactsUnavailable(QaStop):
    """The facts check could not run: the file changed since the policy was compiled (reload it), or an internal
    error. Nothing the run found can be trusted, so it stops unfinished."""
    code = "facts_unavailable"


@dataclass
class _Run:
    asset: Asset
    sha256: str | None
    run_id: str
    facts: FactsPolicy
    started_at: datetime
    stages: dict[str, StageResult] = field(default_factory=dict)
    findings: dict[tuple, Finding] = field(default_factory=dict)
    texts: list[SeenText] = field(default_factory=list)
    claims: set[str] = field(default_factory=set)
    stopped: str | None = None

    def stage(self, name: Stage, state: str, detail: str = "") -> None:
        self.stages[name] = StageResult(name=name, state=state, detail=detail)  # type: ignore[arg-type]

    def add(self, finding: Finding) -> None:
        self.findings.setdefault((finding.stage, finding.severity, finding.code, finding.match), finding)

    def report(self, status: QaStatus | None = None, finished_at: datetime | None = None) -> QaReport:
        stages = [self.stages.get(n) or StageResult(name=n, state="not_run", detail="never started") for n in STAGES]
        findings = list(self.findings.values())
        return QaReport(
            tenant_slug=self.asset.tenant_slug, asset_sha256=self.sha256, kind=self.asset.kind, run_id=self.run_id,
            facts_version=self.facts.version, claims_digest=self.facts.claims_digest,
            status=status or decide(stages, findings), stages=stages, findings=findings, texts=self.texts,
            claims_used=sorted(self.claims), started_at=self.started_at, finished_at=finished_at)


def _sha256(path: Path, lease: Lease | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(8 * 1024 * 1024):
            digest.update(chunk)
            if lease is not None:
                lease.remaining()  # hashing a large file is part of the run, under the same deadline
    return digest.hexdigest()


class MediaQa:
    """QA of one tenant. Build it once with the tenant's facts policy and ledger, call `run` per file."""

    def __init__(self, facts: FactsPolicy, ledger: QaLedger, *, ocr: OcrEngine | None = None,
                 transcribers: Sequence[Transcriber] = (), config: QaConfig = QaConfig(),
                 approved_files: Mapping[str, Iterable[str]] | None = None):
        self.facts, self.ledger, self.ocr, self.config = facts, ledger, ocr, config
        self.transcribers = tuple(transcribers)
        # rule key -> sha256 of the exact files approved for it (e.g. the face catalog). A changed file is another sha256.
        self.approved_files = {rule: frozenset(h.lower() for h in hashes) for rule, hashes in (approved_files or {}).items()}

    def run(self, asset: Asset, path: str | Path, *, locations: Iterable[Any], clock: Callable[[], datetime] = _utcnow,
            runner: Runner = run_subprocess, visual_review: Mapping[str, str] | None = None) -> QaReport:
        """Check one file. Media and tool trouble never raise: they make the report INCOMPLETE, REJECTED or
        QUARANTINED. A caller bug (wrong tenant, file that is not the asset's bytes, bad verdict) raises ValueError.

        `asset.sha256` must be the digest of `path`, which should be the derivative that will be published.
        `locations` are the tenant's Shabbat places (`Tenant.shabbat_locations`)."""
        review = _check_review(visual_review)
        if asset.tenant_slug != self.facts.tenant_slug:
            raise ValueError(f"asset of tenant {asset.tenant_slug!r} given to the QA of {self.facts.tenant_slug!r}")
        path, started = Path(path), clock()
        run = _Run(asset, asset.sha256, str(uuid.uuid4()), self.facts, started)
        try:
            lease = Lease.acquire(clock=clock, locations=locations, max_runtime=self.config.max_runtime, runner=runner)
            self._facts_report(run, {}, "")  # a stale policy is found now, not only when a frame happens to have text
            digest = _sha256(path, lease)
        except QaStop as exc:  # nothing began, nothing is written: the window is silent, the next run starts clean
            for name in STAGES:
                run.stage(name, "not_run", f"{exc.code}: {exc}")
            return run.report(QaStatus.INCOMPLETE, clock())
        if asset.sha256 is not None and asset.sha256.lower() != digest:
            raise ValueError("the file is not the bytes of the asset: sha256 differs")
        run.sha256 = digest
        self.ledger.begin(run.report(QaStatus.INCOMPLETE))
        with tempfile.TemporaryDirectory(prefix="cf-qa-") as tmp:
            work = Path(tmp)
            info = self._step(run, lease, "probe", lambda: self._probe(run, lease, path))
            if info is None:
                for name in ("ocr", "speech"):
                    run.stage(name, "not_run", run.stopped or "the probe gave no media info")  # type: ignore[arg-type]
            else:
                self._step(run, lease, "ocr", lambda: self._ocr(run, lease, info, path, work))
                self._step(run, lease, "speech", lambda: self._speech(run, lease, info, path, work, clock))
            self._step(run, lease, "visual", lambda: self._visual(run, digest, review))
        report = run.report(finished_at=clock())
        self.ledger.finish(report)
        return report

    def _step(self, run: _Run, lease: Lease, name: Stage, stage: Callable[[], Any]) -> Any:
        if run.stopped:
            run.stage(name, "not_run", f"stopped: {run.stopped}")
            return None
        try:
            result = stage()
            lease.remaining()  # a stage that ended after the deadline is not a result of this lease: the run stays unfinished
            return result
        except QaStop as exc:
            run.stopped = exc.code
            run.stage(name, "incomplete", f"{exc.code}: {exc}")
        except ToolMissing as exc:
            run.stage(name, "skipped", f"{exc} is not installed")
        except Exception as exc:  # noqa: BLE001 - a stage that broke is an unfinished check, never a pass
            run.stage(name, "incomplete", f"{type(exc).__name__}: {exc}")
        return None

    # probe

    def _probe(self, run: _Run, lease: Lease, path: Path) -> MediaInfo | None:
        done = lease.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)], cap=30)
        if done.returncode < 0:  # killed by a signal (out of memory, a stray kill): the tool failed, the file is not judged
            raise ToolFailed(f"ffprobe was killed by signal {-done.returncode}")
        if done.returncode != 0:
            info, findings = None, [Finding(stage="probe", severity="reject", code="probe_unreadable",
                                            detail=f"ffprobe exit {done.returncode}: {done.stderr[-200:].decode('utf-8', 'replace')}")]
        else:
            info, findings = parse_probe(done.stdout, run.asset.kind)
        for finding in findings:
            run.add(finding)
        # ffprobe ran, so the stage is done. An unreadable file is a definite reject (a finding), not an unfinished check.
        run.stage("probe", "ok", "; ".join(f.code for f in findings))
        return info

    # text found by OCR or speech

    def _facts_report(self, run: _Run, cache: dict[str, FactsReport], text: str) -> FactsReport:
        if text not in cache:
            report = self.facts.check_text(text)
            if any(v.code in ("facts_changed", "internal_error") for v in report.violations):
                raise FactsUnavailable("; ".join(f"{v.code}: {v.match}" for v in report.violations))
            cache[text] = report
        return cache[text]

    def _flag(self, run: _Run, stage: Stage, report: FactsReport, at_s: float | None, *, severity: str, skip: set | None = None,
              ignore: frozenset[str] = frozenset()) -> None:
        for v in report.violations:
            key = (v.code, v.category, v.match)
            if (skip is not None and key in skip) or v.code in ignore:
                continue
            code = v.code if severity == "reject" else f"doubtful_{v.code}"
            run.add(Finding(stage=stage, severity=severity, code=code, at_s=at_s,  # type: ignore[arg-type]
                            match=v.match, detail=f"{v.code}{'/' + v.category if v.category else ''}: {v.match}"))

    # ocr

    def _frames(self, lease: Lease, info: MediaInfo, path: Path, work: Path) -> list[tuple[float | None, Path]]:
        if info.kind == "photo":
            return [(None, path)]
        frames: list[tuple[float | None, Path]] = []
        for i, at_s in enumerate(frame_times(info.duration or 0.0, interval=self.config.frame_interval,
                                             max_frames=self.config.max_frames)):
            target = work / f"frame-{i:04d}.png"
            done = lease.run(["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{at_s:.3f}", "-i", str(path),
                              "-frames:v", "1", "-y", str(target)], cap=60)
            if done.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
                raise ToolFailed(f"no frame at {at_s:.3f} s: ffmpeg exit {done.returncode}")
            frames.append((at_s, target))
        return frames

    def _ocr(self, run: _Run, lease: Lease, info: MediaInfo, path: Path, work: Path) -> None:
        if self.ocr is None:
            run.stage("ocr", "skipped", "no OCR engine: install tesseract or pass an engine")
            return
        cfg, cache, seen = self.config, {}, set()
        if info.kind == "video" and math.ceil((info.duration or 0.0) / cfg.frame_interval) > cfg.max_frames:
            # The cap thins the frames out: text that is on screen for `frame_interval` seconds can fall between two of
            # them. Automation cannot vouch for such a video, a person looks.
            run.add(Finding(stage="ocr", severity="quarantine", code="ocr_sparse_sampling",
                            detail=f"{info.duration:.0f} s is more than {cfg.max_frames} frames at one per "
                                   f"{cfg.frame_interval:g} s, so a short caption may fall between the frames read"))
        frames = self._frames(lease, info, path, work)
        for at_s, image in frames:
            digest = _sha256(image, lease)
            if digest in seen:  # the same picture again (a held title card): same words, same findings
                continue
            seen.add(digest)
            words = self.ocr.read(image, lease)
            confident = " ".join(w.text for w in words if w.conf >= cfg.ocr_min_conf)
            doubtful = " ".join(w.text for w in words if w.conf >= cfg.ocr_noise_floor)
            everything = " ".join(w.text for w in words)
            if not everything:
                continue
            if doubtful:
                run.texts.append(SeenText(source="ocr", at_s=at_s, text=confident, doubtful_text=doubtful if doubtful != confident else ""))
            sure = self._facts_report(run, cache, confident) if confident else None
            known = set()
            if sure is not None:
                run.claims.update(sure.fact_ids)
                self._flag(run, "ocr", sure, at_s, severity="reject")
                known = {(v.code, v.category, v.match) for v in sure.violations}
            if doubtful != confident:
                # Words the OCR is unsure of matter only if they would change the verdict: then a person looks.
                maybe = self._facts_report(run, cache, doubtful)
                self._flag(run, "ocr", maybe, at_s, severity="quarantine", skip=known)
                known |= {(v.code, v.category, v.match) for v in maybe.violations}
            if everything != doubtful:
                # Below the noise floor texture throws out stray digits, so numbers do not count here. A named claim or a
                # prohibited phrase that only shows up in the worst-read words is still a person's call, not a pass.
                self._flag(run, "ocr", self._facts_report(run, cache, everything), at_s, severity="quarantine", skip=known,
                           ignore=frozenset({"unknown_number"}))
        run.stage("ocr", "ok", f"{len(frames)} frames, {len(seen)} distinct, engine {self.ocr.name}")

    # speech

    def _speech(self, run: _Run, lease: Lease, info: MediaInfo, path: Path, work: Path, clock: Callable[[], datetime]) -> None:
        if info.kind != "video" or not info.has_audio:
            run.stage("speech", "not_applicable", "no audio track")
            return
        if not self.transcribers:
            run.stage("speech", "skipped", "no transcription provider: set GROQ_KEY_1 or pass a transcriber")
            return
        audio = work / "speech.flac"
        done = lease.run(["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000",
                          "-c:a", "flac", "-y", str(audio)], cap=300)
        if done.returncode != 0 or not audio.is_file():
            raise ToolFailed(f"audio extraction failed: ffmpeg exit {done.returncode}")
        if audio.stat().st_size > self.config.max_audio_bytes:
            run.stage("speech", "skipped", f"audio is {audio.stat().st_size} bytes, over the {self.config.max_audio_bytes} limit")
            return
        failures: list[str] = []
        transcript: Transcript | None = None
        for provider in self.transcribers:
            self.ledger.event(run.asset.tenant_slug, run.run_id, f"speech:{provider.name}:request", clock())  # journal first
            try:
                transcript = provider.transcribe(audio, lease)
            except QaStop:
                self.ledger.event(run.asset.tenant_slug, run.run_id, f"speech:{provider.name}:stopped", clock())
                raise
            except Exception as exc:  # noqa: BLE001 - one provider down hands over to the next
                self.ledger.event(run.asset.tenant_slug, run.run_id, f"speech:{provider.name}:failed", clock())
                failures.append(f"{provider.name}: {type(exc).__name__}: {exc}")
                continue
            self.ledger.event(run.asset.tenant_slug, run.run_id, f"speech:{provider.name}:done", clock())
            break
        if transcript is None:
            raise ToolFailed("every transcription provider failed: " + "; ".join(failures))
        text = transcript.text.strip()
        if text:
            run.texts.append(SeenText(source="speech", text=text))
            heard = self._facts_report(run, {}, text)
            run.claims.update(heard.fact_ids)
            self._flag(run, "speech", heard, None, severity="reject")
        run.stage("speech", "ok", f"provider {transcript.provider}, {len(text.split())} words")

    # visual rules

    def _visual(self, run: _Run, digest: str, review: dict[str, str]) -> None:
        rules = self.facts.facts.data.get("visualRules")
        if not rules:
            run.stage("visual", "not_applicable", "the facts file has no visualRules")
            return
        if not isinstance(rules, dict):
            raise FactsUnavailable("visualRules in the facts file is not an object")
        waiting, cleared = [], []
        for rule in sorted(rules):
            verdict = review.get(rule)
            if verdict == "violated":  # a reviewer's "violated" outranks a file approval
                run.add(Finding(stage="visual", severity="reject", code="visual_rule_violated", match=rule, detail=str(rules[rule])))
            elif verdict == "ok":
                cleared.append(f"{rule}: verdict ok")
            elif digest in self.approved_files.get(rule, ()):
                cleared.append(f"{rule}: approved file")
            else:
                waiting.append(rule)
                run.add(Finding(stage="visual", severity="quarantine", code="visual_rule_unreviewed", match=rule, detail=str(rules[rule])))
        # The report says on what each rule passed: a verdict supplied by the caller, or the exact approved file.
        run.stage("visual", "ok", f"{len(rules)} rules" + (f", unreviewed: {', '.join(waiting)}" if waiting else "")
                  + (f", cleared by {'; '.join(cleared)}" if cleared else ""))
