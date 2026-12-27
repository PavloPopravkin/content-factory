"""Curator dry run (PLAN-PLATFORM F3 T3.3) end to end without an LLM.

A fake curator binary runs in the real jail through the real runner; the library manifest, previews, judge and
audit are the real ones. The clock is fixed to a Wednesday, so no test depends on the day it runs.
"""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import subprocess
import tempfile

from PIL import Image
import pytest
import yaml

from content_factory import shabbat
from content_factory.config import load_tenant
from content_factory.curator import dry_run as dr
from content_factory.facts import load_facts
from content_factory.models import Asset

ROOT = Path(__file__).parents[1]
UTC = timezone.utc
WED = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)

FAKE_CURATOR = r'''#!/usr/bin/python3 -I
import json, sys
doc = json.load(open("input/input.json"))
assert doc["version"] == 2 and all(a["preview"] and a["file"] is None for a in doc["assets"])
for a in doc["assets"]:
    assert open("input/" + a["preview"], "rb").read(3) == b"\xff\xd8\xff"
photos = [a["id"] for a in doc["assets"] if a["kind"] == "photo"]
videos = [a["id"] for a in doc["assets"] if a["kind"] == "video"]
rules = doc["facts"]["visual_rules"]
v = lambda *ids: {i: {r: "ok" for r in rules} for i in ids}
slots = [
    {"kind": "post", "at": "2026-11-16T10:00:00-06:00", "channels": ["wwg-fb", "wwg-ig"],
     "caption": "A bright kitchen to start the week. Book: {{claim:estimate_url}}", "claims": ["estimate_url"],
     "media": photos[:2], "visual": v(*photos[:2]), "rationale": "two kitchen frames"},
    {"kind": "reel", "at": "2026-11-17T10:00:00-06:00", "channels": ["wwg-fb", "wwg-ig"],
     "caption": "Watch the shine come back. {{claim:website}}", "claims": ["website"],
     "media": videos[:1], "visual": v(*videos[:1]), "rationale": "a short clip"},
    {"kind": "post", "at": "2026-11-18T10:00:00-06:00", "channels": ["wwg-gbp"],
     "caption": "We are fully insured, call us!", "claims": [], "media": photos[2:3], "visual": v(*photos[2:3]),
     "rationale": "a typed claim: the judge must refuse it"},
]
sys.stdout.write(json.dumps({"version": 2, "slots": slots}))
'''


def _bwrap_works():
    from content_factory.curator.sandbox import Bwrap, SandboxError
    try:
        jail = Bwrap()
    except SandboxError:
        return False
    with tempfile.TemporaryDirectory() as box:
        return subprocess.run(jail.argv(["/bin/true"], Path(box)), capture_output=True).returncode == 0


needs_jail = pytest.mark.skipif(not _bwrap_works() or shutil.which("ffmpeg") is None,
                                reason="needs bubblewrap with user namespaces and ffmpeg")


@pytest.fixture
def world(tmp_path):
    """A tenant directory like tenants/wwg, the sample facts, a small library, a fake profile and curator."""
    tenant_dir = tmp_path / "tenant"
    tenant_dir.mkdir()
    for name in ("tenant.yaml", "claims.yaml", "curator.md", "curator.yaml", "policy.md"):
        shutil.copy(ROOT / "tenants/wwg" / name, tenant_dir / name)
    facts = shutil.copy(ROOT / "tests/fixtures/wwg_facts_sample.json", tmp_path / "facts.json")
    config = yaml.safe_load((tenant_dir / "tenant.yaml").read_text())
    config["facts_version"] = load_facts(facts).version
    (tenant_dir / "tenant.yaml").write_text(yaml.safe_dump(config))

    library = tmp_path / "originals"
    library.mkdir()
    entries = []
    for n in range(3):
        path = library / f"IMG_{n}.JPG"
        Image.new("RGB", (60, 80), (40 * n, 120, 200)).save(path, "JPEG")
        entries.append(("public.jpeg", path, 60, 80, n))
    if shutil.which("ffmpeg"):
        clip = library / "IMG_9.MOV"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=160x120:rate=10",
                        "-pix_fmt", "yuv420p", "-f", "mov", str(clip)], check=True, capture_output=True)
        entries.append(("com.apple.quicktime-movie", clip, 160, 120, 9))
        shot = library / "IMG_8.PNG"
        Image.new("RGB", (60, 80)).save(shot, "PNG")  # a screenshot: never selected
        entries.append(("public.png", shot, 60, 80, 8))
    manifest = [{"asset": f"GUID-{n}", "master": f"M{n}", "file": p.name, "type": t,
                 "assetDate": int((WED - timedelta(days=30, hours=n)).timestamp() * 1000), "w": w, "h": h,
                 "size": p.stat().st_size, "path": str(p)} for t, p, w, h, n in entries]
    (library / "manifest.json").write_text(json.dumps(manifest))

    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "fake-token", "expiresAt": int((WED + timedelta(hours=6)).timestamp() * 1000)}}))
    fake = tmp_path / "fakebin" / "claude"
    fake.parent.mkdir()
    fake.write_text(FAKE_CURATOR)
    fake.chmod(0o755)
    return {"tenant_dir": tenant_dir, "facts": facts, "manifest": library / "manifest.json", "profile": profile,
            "claude": fake, "out": tmp_path / "out", "work": tmp_path / "work"}


def argv(world, **over):
    args = {"--tenant-dir": world["tenant_dir"], "--facts": world["facts"], "--manifest": world["manifest"],
            "--week-start": "2026-11-16", "--assets": "4", "--videos": "1", "--runs": "2",
            "--oauth-profile": world["profile"], "--claude-bin": world["claude"], "--out": world["out"],
            "--work": world["work"], **over}
    return [str(x) for kv in args.items() for x in kv]


@needs_jail
def test_a_dry_run_produces_a_week_and_proves_no_claim_outside_factclaim(world, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")  # main() sets it; monkeypatch restores it afterwards
    assert dr.main(argv(world), clock=lambda: WED) == 0
    summary = json.loads((world["out"] / "summary.json").read_text())
    assert summary["all_runs_done"] and summary["admitted_claims_outside_factclaim"] == 0
    assert summary["proposed_claims_outside_factclaim"] == 2  # the typed claim, once per run, caught by the judge
    assert [r["slots"] for r in summary["runs"]] == [2, 2] and summary["sandbox"] == "bwrap"
    run = json.loads((world["out"] / "run-1.json").read_text())
    assert run["format"] == dr.FORMAT and len(run["assets"]) == 4
    assert {a["kind"] for a in run["assets"]} == {"photo", "video"} and all(a["sha256"] for a in run["assets"])
    assert not any(a["file"].endswith(".PNG") for a in run["assets"])
    plan = run["run"]["plan"]
    assert plan[0]["caption"] == "A bright kitchen to start the week. Book: https://cleaning.example.test/book/"
    assert plan[0]["claims"] == ["estimate_url"] and plan[1]["kind"] == "reel" and plan[1]["weekday"] == "Tuesday"
    assert not any(slot["approved"] for slot in plan)  # a dry run never approves
    rejected = run["run"]["rejected"]
    assert [r["index"] for r in rejected] == [2] and "fully_insured is typed as prose" in rejected[0]["reasons"][0]
    assert run["run"]["audit"]["admitted_violations"] == []
    assert "{{claim:estimate_url}}" in run["run"]["proposal"]["slots"][0]["caption"]
    assert "fake-token" not in (world["out"] / "run-1.json").read_text()


def test_the_dry_run_is_silent_in_the_window(world):
    friday = datetime(2026, 11, 13, 18, 0, tzinfo=UTC)
    assert dr.main(argv(world), clock=lambda: friday) == dr.EXIT_WINDOW
    assert not world["work"].exists() and not world["out"].exists()  # nothing was done


def test_an_error_in_the_shabbat_evaluation_is_a_stop(world):
    assert dr.main(argv(world), clock=lambda: datetime(2026, 11, 11, 12, 0)) == dr.EXIT_SHABBAT_ERROR  # naive


def test_changed_facts_stop_the_dry_run(world):
    data = json.loads(world["facts"].read_text())
    data["approvedStartingPricesUsd"]["standard"] = 180
    world["facts"].write_text(json.dumps(data))
    assert dr.main(argv(world), clock=lambda: WED) == dr.EXIT_FACTS


def test_no_jail_no_dry_run(world):
    path = world["tenant_dir"] / "curator.yaml"
    config = yaml.safe_load(path.read_text())
    config["sandbox"] = "none"
    path.write_text(yaml.safe_dump(config))
    assert dr.main(argv(world), clock=lambda: WED) == dr.EXIT_CONFIG


def test_a_token_that_would_expire_during_the_runs_is_refused(world):
    late = WED + timedelta(hours=5, minutes=30)  # the fake token dies at WED + 6 h; three runs need longer
    assert dr.main(argv(world, **{"--runs": "3"}), clock=lambda: late) == dr.EXIT_TOKEN
    (world["profile"] / ".credentials.json").write_text("{}")
    assert dr.main(argv(world), clock=lambda: WED) == dr.EXIT_TOKEN


def _window_start(world):
    tenant = load_tenant(world["tenant_dir"] / "tenant.yaml")
    return shabbat.check(WED, tenant.shabbat_locations).window.start


def test_zero_runs_is_a_configuration_error_not_a_pass(world):
    assert dr.main(argv(world, **{"--runs": "0"}), clock=lambda: WED) == dr.EXIT_CONFIG
    assert not world["out"].exists()


@needs_jail
def test_runs_that_plan_nothing_do_not_pass(world, monkeypatch):
    world["claude"].write_text('#!/usr/bin/python3 -I\nimport sys\nsys.stdout.write(\'{"version":2,"slots":[]}\')\n')
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
    assert dr.main(argv(world, **{"--runs": "1"}), clock=lambda: WED) == dr.EXIT_INCOMPLETE
    summary = json.loads((world["out"] / "summary.json").read_text())
    assert summary["all_runs_done"] and not summary["all_runs_planned"] and summary["runs"][0]["slots"] == 0


@needs_jail
def test_no_media_work_starts_when_it_could_not_end_before_the_window(world, monkeypatch):
    start = _window_start(world)
    (world["profile"] / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "fake-token", "expiresAt": int((start + timedelta(days=1)).timestamp() * 1000)}}))
    probed = []
    monkeypatch.setattr(dr, "video_duration", lambda path: probed.append(path) or 20.0)
    # Inside the lead of a single probe: the start gate (lead 0) passes, the probe must not run.
    almost = start - timedelta(minutes=dr.STEP_LEAD_MIN - 1)
    assert dr.main(argv(world), clock=lambda: almost) == dr.EXIT_WINDOW
    assert probed == [] and not (world["work"] / "previews").exists()
    # Room for a probe but not for a whole asset (hashing + three frames): no preview is started.
    roomy = start - timedelta(minutes=dr.STEP_LEAD_MIN + 1)
    assert dr.main(argv(world), clock=lambda: roomy) == dr.EXIT_WINDOW
    assert probed and not list((world["work"] / "previews").glob("*"))


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_a_video_preview_stops_between_frames_when_the_window_opens(tmp_path, monkeypatch):
    clip = tmp_path / "clip.mov"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=6:size=160x120:rate=10",
                    "-pix_fmt", "yuv420p", "-f", "mov", str(clip)], check=True, capture_output=True)
    asset = Asset(tenant_slug="wwg", source=str(clip), kind="video", duration=6.0)
    frames, real = [], subprocess.run

    def counting_run(command, *args, **kwargs):
        frames.append(command[0])
        return real(command, *args, **kwargs)

    def checkpoint():
        if len(frames) == 1:  # the window opened while the first frame was cut
            raise dr.Stop(dr.EXIT_WINDOW, "shabbat: in_window")

    monkeypatch.setattr(dr.subprocess, "run", counting_run)
    with pytest.raises(dr.Stop):
        dr.make_preview(asset, tmp_path / "p.jpg", checkpoint)
    assert frames == ["ffmpeg"] and not (tmp_path / "p.jpg").exists()  # one frame was cut, no second process started


def test_the_notes_name_the_whole_span_of_a_two_week_plan():
    one = dr._week_notes(date(2027, 1, 4), "Europe/Kyiv", ["yia-fb"])
    two = dr._week_notes(date(2027, 1, 4), "Europe/Kyiv", ["yia-fb"], 2)
    assert "Plan the week from Monday 2027-01-04 to Sunday 2027-01-10" in one and "three to five slots for" in one
    assert "Plan the 2 weeks from Monday 2027-01-04 to Sunday 2027-01-17" in two and "slots a week for" in two
