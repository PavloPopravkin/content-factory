"""Curator dry run on real library assets: a proposed week, proven free of claims outside FactClaim (F3 T3.3).

    python -m content_factory.curator.dry_run --tenant-dir tenants/wwg --facts approved-business-facts.json \\
        --manifest .../originals/manifest.json --week-start 2026-11-09 --oauth-profile ~/.claude-yia \\
        --claude-bin ~/.local/bin/claude --out examples/curator-dry-run/wwg-2026-11-09

Nothing is published and nothing outside `--work` and `--out` is written. Each run gets its own scratch database
(the library manifest imported as in T3.1, the same chosen assets in every run), the real curator command of the
tenant runs through the real runner (queue, lease, jail, contract, judge), and the result is audited again from
scratch with a freshly loaded facts policy:
* `admitted_claims_outside_factclaim`: violations of the facts policy in the captions of the slots that were made
  (what would reach the approver). The judge refuses any such slot, so this must be 0.
* `proposed_claims_outside_factclaim`: violations in what the curator wrote, before the judge: claim vocabulary,
  numbers or hand-typed claim text in its prose, in every proposal including the rejected ones. This measures the
  prompt, not the gate.

Shabbat: the dry run is media work and an LLM call, so it is silent in the window. The gate is asked at the start,
before every preview and before every run (exit 10 inside the window or past its send deadline, 20 when the
window cannot be computed: an error is a stop). The runner itself stops the curator at the boundary.

The curator's LLM credential is the access token of a Claude profile chosen by the operator (`--oauth-profile`),
passed to the jail as CLAUDE_CODE_OAUTH_TOKEN. Only the access token travels: the refresh token stays in the
profile, so nothing in the jail can rotate the operator's login. The token is never printed or written.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any
from zoneinfo import ZoneInfo

from PIL import Image, ImageOps

from .. import shabbat
from ..config import Tenant, load_tenant
from ..facts import FactsPolicy, load_facts_policy
from ..library.catalog import available_assets, ensure_digest
from ..library.import_manifest import import_manifest
from ..models import Asset
from ..storage import Store
from .compose import compose
from .runner import CuratorConfig, CuratorRunner, load_curator_config

EXIT_WINDOW, EXIT_SHABBAT_ERROR, EXIT_FACTS, EXIT_CONFIG, EXIT_TOKEN, EXIT_INCOMPLETE = 10, 20, 30, 40, 50, 60
FORMAT = "cf-curator-dry-run/1"
PREVIEW_SIDE = 1024
FRAME_HEIGHT = 480
VIDEO_DEMUXERS = {"mov", "matroska"}  # as library/derivatives.py: no playlist or concat input
TOOL_TIMEOUT_S = 120
# No subprocess is started unless it must end (by its own timeout) before the window: the same start gate the
# runner uses for the curator (PLAN-PLATFORM 7.1). A step is one ffprobe/ffmpeg call; an asset is hashing + three frames.
STEP_LEAD_MIN = math.ceil(TOOL_TIMEOUT_S / 60) + 1
ASSET_LEAD_MIN = 4 * STEP_LEAD_MIN


class Stop(Exception):
    def __init__(self, code: int, message: str):
        self.code = code
        super().__init__(message)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def gate(tenant: Tenant, clock: Callable[[], datetime] = _now, lead_min: int = 0) -> None:
    """Media work and LLM calls are silent in the window; an error in the evaluation is a stop. `lead_min` keeps
    the start that far from the window: the work it opens must end (at the latest by its timeout) before it."""
    try:
        verdict = shabbat.check(clock(), tenant.shabbat_locations, lead_min=lead_min)
    except Exception as exc:  # check() never raises; if it does, that is a stop
        raise Stop(EXIT_SHABBAT_ERROR, f"shabbat check failed: {type(exc).__name__}: {exc}") from exc
    if not verdict.allowed:
        code = EXIT_SHABBAT_ERROR if verdict.is_error else EXIT_WINDOW
        raise Stop(code, f"shabbat: {verdict.code.value}: {verdict.reason}")


# --- token ------------------------------------------------------------------------------------------------------


def access_token(profile: Path, *, needed: timedelta, clock: Callable[[], datetime] = _now) -> str:
    """The OAuth access token of a Claude profile, if it lives at least `needed` longer."""
    try:
        oauth = json.loads((profile / ".credentials.json").read_text())["claudeAiOauth"]
        token, expires = oauth["accessToken"], oauth["expiresAt"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise Stop(EXIT_TOKEN, f"no usable OAuth token in {profile}: {type(exc).__name__}") from exc
    if not isinstance(token, str) or not token or isinstance(expires, bool) or not isinstance(expires, (int, float)):
        raise Stop(EXIT_TOKEN, f"no usable OAuth token in {profile}")
    left = datetime.fromtimestamp(expires / 1000, timezone.utc) - clock()
    if left < needed:
        raise Stop(EXIT_TOKEN, f"the token of {profile} expires in {left}, the dry run needs {needed}; "
                               "refresh the profile (run claude with it once) and try again")
    return token


# --- assets -----------------------------------------------------------------------------------------------------


def _ffprobe(path: Path) -> dict[str, Any]:
    done = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=format_name,duration", "-of", "json",
                           str(path)], capture_output=True, timeout=TOOL_TIMEOUT_S, check=True)
    return json.loads(done.stdout)["format"]


def video_duration(path: Path) -> float | None:
    """Duration of a MOV/MP4/Matroska original, None for anything else (or an unreadable file)."""
    try:
        probe = _ffprobe(path)
        if not set(probe.get("format_name", "").split(",")) & VIDEO_DEMUXERS:
            return None
        return float(probe["duration"])
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def select_assets(store: Store, tenant: str, count: int, *, videos: int,
                  min_s: float = 5, max_s: float = 90, per_day: int = 3,
                  checkpoint: Callable[[], None] = lambda: None) -> list[Asset]:
    """Deterministic pick from what the library may still offer: newest first, at most `per_day` frames of one
    local day (variety), no PNG (screenshots and banners in this library), videos of a reel's length.
    `checkpoint` runs before every ffprobe and raises Stop when the Shabbat gate says so."""
    pool = [a for a in available_assets(store, tenant)
            if a.captured_at is not None and a.meta.get("manifest", {}).get("type") != "public.png"]
    pool.sort(key=lambda a: (a.captured_at, a.id), reverse=True)
    if not 0 <= videos <= count:
        raise Stop(EXIT_CONFIG, f"--videos must be between 0 and {count}")
    want = {"video": videos, "photo": count - videos}
    taken: dict[str, list[Asset]] = {"photo": [], "video": []}
    days: dict[tuple[str, date], int] = defaultdict(int)
    for asset in pool:
        if len(taken[asset.kind]) >= want[asset.kind]:
            continue
        day = (asset.kind, asset.captured_at.astimezone(timezone.utc).date())
        if days[day] >= per_day:
            continue
        if asset.kind == "video":
            checkpoint()
            seconds = video_duration(Path(asset.source))
            if seconds is None or not min_s <= seconds <= max_s:
                continue
            asset.duration = round(seconds, 3)
        days[day] += 1
        taken[asset.kind].append(asset)
    chosen = taken["photo"] + taken["video"]
    if len(chosen) != count:
        raise Stop(EXIT_INCOMPLETE, f"the library offers only {len(chosen)} suitable assets, {count} were asked")
    return chosen


def make_preview(asset: Asset, target: Path, checkpoint: Callable[[], None] = lambda: None) -> Path:
    """A JPEG the curator can look at: the photo itself, or three frames of the video side by side. No EXIF (the
    GPS of a customer's home stays out of the sandbox). `checkpoint` runs before every ffmpeg call."""
    source = Path(asset.source)
    if asset.kind == "photo":
        import pillow_heif  # registered here, as in library/derivatives.py
        pillow_heif.register_heif_opener()
        with Image.open(source) as image:
            picture = ImageOps.exif_transpose(image).convert("RGB")
        picture.thumbnail((PREVIEW_SIDE, PREVIEW_SIDE))
    else:
        if asset.duration is None:
            raise ValueError(f"video {asset.id} has no duration")
        frames = []
        with tempfile.TemporaryDirectory(prefix="cf-frames-") as temp:
            for number, share in enumerate((0.15, 0.5, 0.85)):
                out = Path(temp) / f"{number}.jpg"
                checkpoint()
                subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-ss", f"{asset.duration * share:.3f}", "-i",
                                str(source), "-frames:v", "1", "-vf", f"scale=-2:{FRAME_HEIGHT}", "-y", str(out)],
                               capture_output=True, timeout=TOOL_TIMEOUT_S, check=True)
                with Image.open(out) as frame:
                    frames.append(frame.convert("RGB"))
        picture = Image.new("RGB", (sum(f.width for f in frames) + 8 * (len(frames) - 1), FRAME_HEIGHT), "white")
        left = 0
        for frame in frames:
            picture.paste(frame, (left, 0))
            left += frame.width + 8
    target.parent.mkdir(parents=True, exist_ok=True)
    picture.save(target, "JPEG", quality=85)
    return target


# --- audit ------------------------------------------------------------------------------------------------------


def audit(facts: FactsPolicy | None, proposals: list[dict[str, Any]], captions: dict[str, str]) -> dict[str, Any]:
    """Count claims outside FactClaim again, with a policy loaded from the files now (not the runner's object)."""
    fresh = None if facts is None else facts.reload()
    admitted, admitted_uses = [], {}
    for slot_id, caption in captions.items():
        if fresh is None:
            continue
        report = fresh.check_text(caption)  # every claim span is matched against an approved rendering
        admitted += [{"slot_id": slot_id, "code": v.code, "category": v.category, "match": v.match}
                     for v in report.violations]
        active = fresh.catalog()
        admitted_uses[slot_id] = [{"fact_id": u.fact_id, "text": u.text, "active": u.fact_id in active}
                                  for u in report.claims]
    proposed = []
    for index, proposal in enumerate(proposals):
        composed = compose(proposal["caption"], proposal["claims"], fresh)
        outside = [r for r in composed.reasons
                   if r.startswith("facts:") or "typed as prose" in r or "only ASCII letters" in r]
        proposed += [{"index": index, "reason": r} for r in outside]
    return {
        "facts_version": None if fresh is None else fresh.version,
        "admitted_claims_outside_factclaim": len(admitted) + sum(not u["active"] for v in admitted_uses.values()
                                                                 for u in v),
        "proposed_claims_outside_factclaim": len(proposed),
        "admitted_violations": admitted,
        "admitted_claim_uses": admitted_uses,
        "proposed_violations": proposed,
    }


# --- one run ----------------------------------------------------------------------------------------------------


@dataclass
class Setup:
    tenant: Tenant
    tenant_dir: Path
    config: CuratorConfig
    facts: FactsPolicy | None
    assets: list[Asset]
    previews: dict[str, Path]
    notes: str
    work: Path


def _copy_store(base: Path, target: Path) -> Store:
    target.unlink(missing_ok=True)
    source, copy = sqlite3.connect(base), sqlite3.connect(target)
    try:
        source.backup(copy)
    finally:
        source.close()
        copy.close()
    store = Store(target)
    store.migrate()
    return store


def run_once(setup: Setup, number: int, base_db: Path, batch_key: str, *,
             clock: Callable[[], datetime] = _now, sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    tenant = setup.tenant
    gate(tenant, clock)
    store = _copy_store(base_db, setup.work / f"run{number}.sqlite3")
    try:
        runner = CuratorRunner(store, tenant, setup.config, tenant_dir=setup.tenant_dir, facts=setup.facts,
                               preview=lambda a: setup.previews.get(a.id), workdir_root=setup.work / "sandbox",
                               worker_id=f"dry-run-{number}", clock=clock)
        job_id = runner.enqueue(batch_key, [a.id for a in setup.assets], notes=setup.notes)
        started = clock()
        reports = []
        for _ in range(setup.config.max_attempts + 3):
            report = runner.run_next()
            reports.append({"outcome": report.outcome, "reason": report.reason, "code": report.code})
            if report.outcome in ("done", "failed", "shabbat") or (report.outcome == "idle"
                                                                   and report.reason != "not_due"):
                break
            if report.outcome == "idle":  # a failed attempt waits retry_delay_s before the next one
                sleep(setup.config.retry_delay_s + 1)
        job = runner.get_job(job_id)
        files = {a.id: Path(a.source).name for a in setup.assets}
        zone = ZoneInfo(tenant.timezone)
        plan, captions = [], {}
        for made in (job.result or {}).get("slots", []):
            slot = store.get_slot(tenant.slug, made["slot_id"])
            local = slot.at.astimezone(zone)
            captions[slot.id] = slot.caption
            claims = [] if setup.facts is None else setup.facts.check_text(slot.caption).fact_ids
            plan.append({"index": made["index"], "slot_id": slot.id, "at_utc": slot.at.astimezone(timezone.utc).isoformat(),
                         "at_local": local.isoformat(), "weekday": local.strftime("%A"), "kind": slot.kind.value,
                         "channels": slot.channel_ids, "caption": slot.caption, "claims": claims,
                         "media": [{"id": m, "file": files.get(m)} for m in slot.media_ids],
                         "approved": slot.approved_version is not None})
        proposals = (job.output or {}).get("slots", [])
        return {
            "number": number, "batch_key": batch_key, "started_at": started.isoformat(), "ended_at": clock().isoformat(),
            "job": {"id": job.id, "state": job.state, "failures": job.failures, "error": job.error},
            "reports": reports, "runs": runner.runs(job_id),
            "proposal": job.output, "plan": plan, "rejected": (job.result or {}).get("rejected", []),
            "audit": audit(setup.facts, proposals, captions),
        }
    finally:
        store.db.close()


# --- command line -----------------------------------------------------------------------------------------------


def _week_notes(start: date, zone: str, channels: list[str], weeks: int = 1) -> str:
    end = start + timedelta(days=7 * weeks - 1)
    span = "the week" if weeks == 1 else f"the {weeks} weeks"
    return (f"Dry run of the curator (T3.3), not a real batch: nothing will be published. Plan {span} from Monday "
            f"{start.isoformat()} to Sunday {end.isoformat()} ({zone}) from the assets of this batch: three to five "
            f"slots {'' if weeks == 1 else 'a week '}for the channels {', '.join(channels)}.")


def _model(config: CuratorConfig) -> str | None:
    command = config.command
    return command[command.index("--model") + 1] if "--model" in command[:-1] else None


def main(argv: list[str] | None = None, *, clock: Callable[[], datetime] = _now) -> int:
    """`clock` is a test hook; the command line has no time override, the real clock decides."""
    parser = argparse.ArgumentParser(prog="python -m content_factory.curator.dry_run", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tenant-dir", type=Path, required=True)
    parser.add_argument("--facts", type=Path, help="approved facts file (commerce tenants)")
    parser.add_argument("--manifest", type=Path, required=True, help="library manifest (T3.1 format)")
    parser.add_argument("--week-start", type=date.fromisoformat, required=True, help="the Monday of the week")
    parser.add_argument("--weeks", type=int, choices=(1, 2), default=1, help="how many weeks one run plans")
    parser.add_argument("--assets", type=int, default=20)
    parser.add_argument("--videos", type=int, help="how many of the assets are videos (default: two in five)")
    parser.add_argument("--per-day", type=int, default=3, help="frames of one local day at most")
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--oauth-profile", type=Path, required=True, help="Claude profile directory of the curator")
    parser.add_argument("--claude-bin", type=Path, default=Path.home() / ".local/bin/claude")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--work", type=Path)
    args = parser.parse_args(argv)
    try:
        return _main(args, clock)
    except Stop as stop:
        print(f"dry run stopped: {stop}", file=sys.stderr)
        return stop.code


def _main(args: argparse.Namespace, clock: Callable[[], datetime]) -> int:
    tenant_dir = args.tenant_dir.resolve()
    tenant = load_tenant(tenant_dir / "tenant.yaml")
    if args.week_start.weekday() != 0:
        raise Stop(EXIT_CONFIG, "--week-start must be a Monday")
    if args.runs < 1:
        raise Stop(EXIT_CONFIG, "--runs must be at least 1")
    gate(tenant, clock)
    facts = None
    if tenant.facts_ref is not None:
        if args.facts is None:
            raise Stop(EXIT_FACTS, f"tenant {tenant.slug} has facts_ref {tenant.facts_ref}: pass --facts")
        facts = load_facts_policy(tenant_dir / "claims.yaml", args.facts, tenant_slug=tenant.slug)
        if facts.version != tenant.facts_version:
            raise Stop(EXIT_FACTS, f"the facts file is {facts.version}, tenant.yaml pins {tenant.facts_version}: "
                                   "the owner approved another version")
    config = load_curator_config(tenant_dir)
    if config.sandbox != "bwrap":
        raise Stop(EXIT_CONFIG, "the dry run runs a real curator only in its jail (sandbox: bwrap)")
    claude = Path(os.path.realpath(args.claude_bin.expanduser()))
    if not claude.is_file() or not os.access(claude, os.X_OK):
        raise Stop(EXIT_CONFIG, f"curator binary {claude} is not executable")
    config = config.model_copy(update={"command": [str(claude), *config.command[1:]]})
    needed = timedelta(seconds=config.timeout_s * config.max_attempts * args.runs) + timedelta(minutes=10)
    os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = access_token(args.oauth_profile.expanduser(), needed=needed, clock=clock)

    work = (args.work or Path(tempfile.mkdtemp(prefix=f"cf-dryrun-{tenant.slug}-"))).resolve()
    work.mkdir(parents=True, exist_ok=True)
    base_db = work / "base.sqlite3"
    base_db.unlink(missing_ok=True)
    with Store(base_db) as base:
        base.migrate()
        base.register(tenant)
        imported = import_manifest(base, tenant.slug, args.manifest)
        videos = round(args.assets * 0.4) if args.videos is None else args.videos
        chosen = select_assets(base, tenant.slug, args.assets, videos=videos, per_day=args.per_day,
                               checkpoint=lambda: gate(tenant, clock, STEP_LEAD_MIN))
        previews: dict[str, Path] = {}
        for asset in chosen:
            gate(tenant, clock, ASSET_LEAD_MIN)
            if asset.duration is not None:
                base.update_asset(asset)
            pinned = ensure_digest(base, tenant.slug, asset.id)
            asset.sha256 = pinned.sha256
            previews[asset.id] = make_preview(asset, work / "previews" / f"{asset.id}.jpg",
                                              lambda: gate(tenant, clock, STEP_LEAD_MIN))
        assets = [base.get_asset(tenant.slug, a.id) for a in chosen]
    setup = Setup(tenant, tenant_dir, config, facts, assets, previews,
                  _week_notes(args.week_start, tenant.timezone, [c.id for c in tenant.channels], args.weeks), work)

    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    header = {
        "format": FORMAT, "tenant": tenant.slug, "kind": tenant.kind.value,
        "week": {"start": args.week_start.isoformat(), "end": (args.week_start + timedelta(days=7 * args.weeks - 1)).isoformat(),
                 "timezone": tenant.timezone},
        "contract": "v2", "model": _model(config), "sandbox": config.sandbox,
        "facts_version": None if facts is None else facts.version,
        "claims_digest": None if facts is None else facts.claims_digest,
        "library": {"manifest": str(args.manifest), "imported": imported.added, "problems": len(imported.problems)},
        "notes": setup.notes,
        "assets": [{"id": a.id, "kind": a.kind, "file": Path(a.source).name,
                    "captured_at": None if a.captured_at is None else a.captured_at.isoformat(),
                    "sha256": a.sha256, "width": a.width, "height": a.height, "duration": a.duration} for a in assets],
    }
    results = []
    for number in range(1, args.runs + 1):
        batch_key = f"dryrun:{args.week_start.isoformat()}:run{number}"
        result = run_once(setup, number, base_db, batch_key, clock=clock)
        results.append(result)
        (out / f"run-{number}.json").write_text(json.dumps({**header, "run": result}, ensure_ascii=False, indent=2) + "\n",
                                                encoding="utf-8")
        print(f"run {number}: job {result['job']['state']}, {len(result['plan'])} slots, {len(result['rejected'])} "
              f"rejected, outside FactClaim: admitted {result['audit']['admitted_claims_outside_factclaim']}, "
              f"proposed {result['audit']['proposed_claims_outside_factclaim']}")
    summary = {
        **{k: header[k] for k in ("format", "tenant", "kind", "week", "contract", "model", "sandbox", "facts_version",
                                  "claims_digest")},
        "assets": len(assets),
        "runs": [{"number": r["number"], "job": r["job"]["state"], "slots": len(r["plan"]), "rejected": len(r["rejected"]),
                  "admitted_claims_outside_factclaim": r["audit"]["admitted_claims_outside_factclaim"],
                  "proposed_claims_outside_factclaim": r["audit"]["proposed_claims_outside_factclaim"],
                  "claims_used": sorted({c for s in r["plan"] for c in s["claims"]})} for r in results],
    }
    summary["all_runs_done"] = bool(results) and all(r["job"]["state"] == "done" for r in results)
    # A run that finished with no slot (empty answer, every proposal rejected) proves nothing about the gate.
    summary["all_runs_planned"] = summary["all_runs_done"] and all(r["plan"] for r in results)
    summary["admitted_claims_outside_factclaim"] = sum(r["audit"]["admitted_claims_outside_factclaim"] for r in results)
    summary["proposed_claims_outside_factclaim"] = sum(r["audit"]["proposed_claims_outside_factclaim"] for r in results)
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("all_runs_done", "all_runs_planned", "admitted_claims_outside_factclaim",
                                              "proposed_claims_outside_factclaim")}))
    if not summary["all_runs_planned"]:
        return EXIT_INCOMPLETE
    return 0 if summary["admitted_claims_outside_factclaim"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
