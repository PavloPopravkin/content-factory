"""Curator runner (PLAN-PLATFORM T3.8): queue, lease, recovery without duplicate slots, quota, Shabbat stop, sandbox.

The curator is a real subprocess (a small Python script), not a mock: killing, timeouts, the environment and the
file system are what these tests are about. Time is a fake clock set to a Wednesday, so no test depends on the date
it runs on.
"""
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from content_factory import shabbat
from content_factory.config import load_tenant
from content_factory.curator import runner as cr
from content_factory.curator.runner import (BatchKeyConflict, ContractError, CuratorConfig, CuratorConfigError,
                                            CuratorRunner, load_curator_config, parse_output, slot_id_for)
from content_factory.facts import load_facts_policy
from content_factory.models import Asset, BotBinding, ChannelContent, Kind, Result, Slot, new_id
from content_factory.storage import Store

ROOT = Path(__file__).parents[1]
UTC = timezone.utc
WED = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)  # a Wednesday, far from any Shabbat window
DEMO_DIR = ROOT / "examples/tenants/demo"


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class RealSpeed:
    """Starts at `start` and then runs at the speed of the wall clock."""
    def __init__(self, start: datetime):
        self.start, self.t0 = start, time.monotonic()

    def __call__(self) -> datetime:
        return self.start + timedelta(seconds=time.monotonic() - self.t0)


class Crash(BaseException):
    """Stands for a process that dies on the spot: nothing in the runner may catch it."""


@pytest.fixture
def clock():
    return Clock(WED)


@pytest.fixture
def work(tmp_path):
    return tmp_path / "work"


@pytest.fixture
def photos(store, tenant, tmp_path):
    assets = []
    (tmp_path / "lib").mkdir()
    for n in range(4):
        file = tmp_path / "lib" / f"p{n}.jpg"
        file.write_bytes(f"photo-{n}".encode() * 40)
        asset = Asset(tenant_slug=tenant.slug, source=str(file), kind="photo")
        store.add_asset(asset)
        assets.append(asset)
    return assets


@pytest.fixture
def other_store(store):
    with Store(store.path) as second:
        yield second


def cfg(command, **over):
    base = dict(command=command, timeout_s=20, heartbeat_s=0.05, lease_s=1, retry_delay_s=0, max_attempts=3,
                max_runs_per_day=10)
    base.update(over)
    return CuratorConfig(**base)


@pytest.fixture
def make(store, tenant, clock, work):
    def build(command, *, st=None, tn=None, tenant_dir=DEMO_DIR, facts=None, clk=None, **over):
        return CuratorRunner(st or store, tn or tenant, cfg(command, **over), clock=clk or clock, workdir_root=work,
                             tenant_dir=tenant_dir, facts=facts)
    return build


def script(tmp_path, body, name="curator.py"):
    """A curator command. It counts its own starts in tmp_path/calls."""
    path = tmp_path / name
    path.write_text("import json, os, subprocess, sys, time\n"
                    f"open({str(tmp_path / 'calls')!r}, 'a').write('x')\n" + body)
    return [sys.executable, str(path)]


def emit(tmp_path, payload, pre=""):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return script(tmp_path, pre + f"sys.stdout.write({text!r})\n")


def calls(tmp_path):
    path = tmp_path / "calls"
    return len(path.read_text()) if path.exists() else 0


def proposal(assets, hour=14, day=12, **over):
    return {"kind": "post", "at": f"2026-11-{day:02d}T{hour:02d}:00:00Z", "channels": ["demo-feed"],
            "caption": "Hello from the team", "claims": [], "media": [assets[0].id], "rationale": "test", **over}


def out(*slots):
    return {"version": 2, "slots": list(slots)}


def three(photos):
    return out(proposal(photos, 13), proposal(photos, 14), proposal(photos, 15))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # a zombie that nobody reaped is dead for our purpose
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def wait_until(predicate, seconds=15):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def gone(*pids):
    return wait_until(lambda: not any(alive(p) for p in pids), 3)


def slots_of(store, tenant):
    return store.slots(tenant.slug)


def friday_window(tenant):
    """The real window of the demo tenant (union with the platform baseline) around Friday 2026-11-13."""
    verdict = shabbat.check(datetime(2026, 11, 13, 18, 0, tzinfo=UTC), tenant.shabbat_locations)
    assert verdict.code == shabbat.Code.IN_WINDOW, verdict
    return verdict.window


# --- contract: strict reading of stdout ---------------------------------------------------------------------------


def test_contract_file_is_a_valid_schema_and_the_sample_passes(photos):
    data = parse_output(json.dumps(three(photos)).encode(), max_bytes=10_000)
    assert len(data["slots"]) == 3 and parse_output(b'{"version":2,"slots":[]}', max_bytes=100) == out()


def _slot(**over):
    return {"kind": "post", "at": "2026-11-12T14:00:00Z", "channels": ["demo-feed"], "caption": "x", "claims": [],
            "media": ["a"], "rationale": "r", **over}


@pytest.mark.parametrize("raw", [
    b"", b"   ", b"here is the plan: {}", b"```json\n{\"version\":2,\"slots\":[]}\n```", b"[]", b"null", b'"text"',
    b'{"version":2,"slots":[]} trailing', b'{"version":2,"slots":[]}{"version":2,"slots":[]}',
    b'{"version":2,"slots":[],"slots":[]}',                       # duplicate key: which one wins is undefined
    b'{"version":2,"slots":[{"kind":"post","kind":"reel"}]}',
    b'{"version":2,"slots":[],"extra":1}', b'{"slots":[]}', b'{"version":2}', b'{"version":1,"slots":[]}',  # v1 is gone
    b'{"version":true,"slots":[]}', b'{"version":NaN,"slots":[]}',
    b'{"version":2,"slots":[],"n":Infinity}', b"\xff\xfe", b'\xef\xbb\xbf{"version":2,"slots":[]}',
    b"[" * 100_000, json.dumps(out(*[_slot()] * 21)).encode(),
    json.dumps(out(_slot(extra=1))).encode(),
    json.dumps(out({k: v for k, v in _slot().items() if k != "caption"})).encode(),
    json.dumps(out(_slot(kind="carousel"))).encode(), json.dumps(out(_slot(kind=None))).encode(),
    json.dumps(out(_slot(at="2026-11-12T14:00:00"))).encode(),     # no offset
    json.dumps(out(_slot(at="tomorrow"))).encode(), json.dumps(out(_slot(at=1789000000))).encode(),
    json.dumps(out(_slot(channels=[]))).encode(), json.dumps(out(_slot(channels=["a", "a"]))).encode(),
    json.dumps(out(_slot(channels=["a b"]))).encode(), json.dumps(out(_slot(channels="demo-feed"))).encode(),
    json.dumps(out(_slot(caption="x" * 2201))).encode(), json.dumps(out(_slot(caption=5))).encode(),
    json.dumps(out(_slot(media=["a", "a"]))).encode(), json.dumps(out(_slot(media="a"))).encode(),
    json.dumps(out(_slot(media=[""]))).encode(), json.dumps(out(_slot(rationale="r" * 501))).encode(),
    # contract v2
    json.dumps(out({k: v for k, v in _slot().items() if k != "claims"})).encode(),
    json.dumps(out({k: v for k, v in _slot().items() if k != "rationale"})).encode(),
    json.dumps(out(_slot(rationale=""))).encode(), json.dumps(out(_slot(media=[]))).encode(),
    json.dumps(out(_slot(kind="reel", media=["a", "b"]))).encode(),
    json.dumps(out(_slot(kind="story", media=["a", "b"]))).encode(),
    json.dumps(out(_slot(claims=["price_standard", "price_standard"]))).encode(),
    json.dumps(out(_slot(claims=["Price"]))).encode(), json.dumps(out(_slot(claims="rating"))).encode(),
    json.dumps(out(_slot(claims=[f"c{n}" for n in range(13)]))).encode(),
])
def test_anything_but_one_contract_valid_object_is_rejected(raw):
    with pytest.raises(ContractError):
        parse_output(raw, max_bytes=1_000_000)


def test_output_size_cap():
    with pytest.raises(ContractError, match="larger"):
        parse_output(b'{"version":2,"slots":[]}' + b" " * 100, max_bytes=50)


# --- happy path ---------------------------------------------------------------------------------------------------


def test_a_batch_becomes_slots_with_derived_ids_and_a_journal(make, store, tenant, photos, tmp_path, work):
    runner = make(emit(tmp_path, three(photos)))
    job_id = runner.enqueue("batch-1", [p.id for p in photos[:2]], notes="camp day 3")
    report = runner.run_next()
    assert report.outcome == "done" and len(report.slots) == 3 and not report.rejected
    expected = [slot_id_for(tenant.slug, "batch-1", i) for i in range(3)]
    assert report.slots == expected and [s.id for s in slots_of(store, tenant)] == expected
    slot = store.get_slot(tenant.slug, expected[0])
    assert slot.media_ids == [photos[0].id] and slot.caption == "Hello from the team"
    assert slot.approved_version is None  # approval is asked for later, by a card
    job = runner.get_job(job_id)
    assert job.state == "done" and job.result["slots"][1] == {"index": 1, "slot_id": expected[1]}
    assert job.output == three(photos) and job.lease_expires_at is None
    assert [r["outcome"] for r in runner.runs(job_id)] == ["ok"]
    events = [r[0] for r in store.db.execute("SELECT event FROM event_log WHERE tenant_slug=?", (tenant.slug,))]
    assert "curator_job_queued" in events and "curator_job_done" in events
    assert not work.exists() or list(work.iterdir()) == []  # sandbox directory is gone


def test_a_curator_that_proposes_nothing_is_a_finished_job(make, store, tenant, photos, tmp_path):
    runner = make(emit(tmp_path, out()))
    job_id = runner.enqueue("empty", [photos[0].id])
    assert runner.run_next().outcome == "done" and runner.get_job(job_id).result == {"slots": [], "rejected": []}
    assert slots_of(store, tenant) == []


def test_the_run_is_journalled_and_the_lease_held_before_the_curator_starts(make, tenant, photos, tmp_path, store):
    probe = tmp_path / "probe.json"
    body = (f"import sqlite3\ndb = sqlite3.connect({str(store.path)!r})\n"
            "runs = db.execute('SELECT outcome, ended_at FROM curator_run').fetchall()\n"
            "job = db.execute('SELECT state, lease_owner IS NOT NULL FROM curator_job').fetchall()\n"
            f"open({str(probe)!r}, 'w').write(json.dumps([runs, job]))\n"
            "sys.stdout.write('{\"version\":2,\"slots\":[]}')\n")
    runner = make(script(tmp_path, body))
    runner.enqueue("b", [photos[0].id])
    assert runner.run_next().outcome == "done"
    runs, job = json.loads(probe.read_text())
    assert runs == [[None, None]] and job == [["running", 1]]


# --- enqueue: idempotency key per batch ---------------------------------------------------------------------------


def test_enqueue_is_idempotent_per_batch_key(make, tenant, photos, tmp_path):
    runner = make(emit(tmp_path, out()))
    first = runner.enqueue("batch-1", [photos[0].id, photos[1].id], notes="n")
    assert runner.enqueue("batch-1", [photos[1].id, photos[0].id], notes="n") == first  # order does not matter
    assert len(runner.jobs()) == 1
    with pytest.raises(BatchKeyConflict):
        runner.enqueue("batch-1", [photos[0].id])
    with pytest.raises(BatchKeyConflict):
        runner.enqueue("batch-1", [photos[0].id, photos[1].id], notes="other")
    assert runner.enqueue("batch-2", [photos[0].id]) != first


def test_a_finished_batch_is_not_run_again_when_it_is_enqueued_again(make, store, tenant, photos, tmp_path):
    runner = make(emit(tmp_path, three(photos)))
    runner.enqueue("batch-1", [photos[0].id])
    runner.drain()
    runner.enqueue("batch-1", [photos[0].id])
    assert runner.run_next().reason == "empty" and calls(tmp_path) == 1 and len(slots_of(store, tenant)) == 3


@pytest.mark.parametrize("key", ["", " ", "a b", "../x", "x" * 201, "-lead", "a/b"])
def test_bad_batch_keys(make, photos, tmp_path, key):
    with pytest.raises(ValueError, match="batch_key"):
        make(emit(tmp_path, out())).enqueue(key, [photos[0].id])


def test_bad_asset_lists(make, photos, tmp_path):
    runner = make(emit(tmp_path, out()), max_assets=2)
    for ids in ([], [photos[0].id, photos[0].id], [photos[0].id, photos[1].id, photos[2].id], [5]):
        with pytest.raises(ValueError):
            runner.enqueue("k", ids)
    with pytest.raises(ValueError, match="does not belong"):
        runner.enqueue("k", ["nope"])


def test_tenants_are_isolated(make, store, tenant, photos, tmp_path, work, clock):
    other = tenant.model_copy(update={"slug": "other"})
    store.register(other)
    foreign = Asset(tenant_slug="other", source="https://media.test/x.jpg", kind="photo")
    store.add_asset(foreign)
    mine = make(emit(tmp_path, out()))
    with pytest.raises(ValueError, match="does not belong"):
        mine.enqueue("k", [foreign.id])
    theirs = CuratorRunner(store, other, cfg(emit(tmp_path, out())), clock=clock, workdir_root=work)
    theirs.enqueue("k", [foreign.id])
    assert mine.run_next().reason == "empty"  # my runner never takes their job
    assert mine.jobs() == [] and len(theirs.jobs()) == 1
    assert theirs.run_next().outcome == "done"


# --- sandbox ------------------------------------------------------------------------------------------------------

PROBE = """
inp = os.environ["CF_INPUT_DIR"]
doc = json.load(open(inp + "/input.json"))
probe = {"env": sorted(os.environ), "home": os.environ["HOME"], "tmpdir": os.environ["TMPDIR"], "cwd": os.getcwd(),
         "llm": os.environ.get("LLM_KEY"), "doc": doc, "stdin": sys.stdin.read(),
         "files": sorted(os.path.relpath(os.path.join(d, f), inp) for d, _, fs in os.walk(inp) for f in fs),
         "contract": open(inp + "/contract.json").read(), "policy": open(inp + "/policy.md").read(),
         "assets": {a["id"]: open(inp + "/" + a["file"], "rb").read().decode() for a in doc["assets"] if a["file"]}}
for name in ("input.json", "assets"):
    try:
        if name == "assets":
            open(inp + "/assets/new.txt", "w").write("x")
        else:
            open(inp + "/" + name, "w").write("tampered")
        probe["write_" + name] = "allowed"
    except PermissionError:
        probe["write_" + name] = "denied"
open(os.environ["CF_PROBE"], "w").write(json.dumps(probe))
sys.stdout.write('{"version":2,"slots":[]}')
"""


def run_probe(make, monkeypatch, tmp_path, photos, tenant, **over):
    monkeypatch.setenv("CF_PROBE", str(tmp_path / "probe.json"))
    monkeypatch.setenv("LLM_KEY", "llm-credential")
    monkeypatch.setenv("UNRELATED_SECRET", "x")
    monkeypatch.setenv(tenant.channels[0].secret_ref, "publisher-token")
    runner = make(script(tmp_path, PROBE), env_allow=["CF_PROBE", "LLM_KEY"], **over)
    runner.enqueue("sandbox", [photos[0].id, photos[1].id], notes="camp day 3")
    report = runner.run_next()
    return report, json.loads((tmp_path / "probe.json").read_text())


def test_the_curator_sees_nothing_but_its_own_sandbox(make, monkeypatch, tmp_path, photos, tenant, work):
    report, probe = run_probe(make, monkeypatch, tmp_path, photos, tenant)
    assert report.outcome == "done"
    env = set(probe["env"])
    assert tenant.channels[0].secret_ref not in env and "UNRELATED_SECRET" not in env  # no inherited secrets
    assert probe["llm"] == "llm-credential"  # explicitly allowed variables pass
    extras = {n for n in env if n.startswith(("LC_", "__"))}  # added by the interpreter itself
    assert env - extras <= {"PATH", "HOME", "TMPDIR", "LANG", "CF_TENANT", "CF_BATCH_KEY", "CF_INPUT_DIR", "CF_CONTRACT",
                            "CF_PROBE", "LLM_KEY"}
    home = Path(probe["home"]).resolve()
    assert Path(probe["cwd"]).resolve() == home and home.is_relative_to(work.resolve())
    assert probe["tmpdir"].startswith(probe["home"])
    assert not work.exists() or list(work.iterdir()) == []


def test_only_the_inputs_of_this_batch_are_staged_as_read_only_copies(make, monkeypatch, tmp_path, photos, tenant):
    _, probe = run_probe(make, monkeypatch, tmp_path, photos, tenant)
    doc = probe["doc"]
    assert [a["id"] for a in doc["assets"]] == sorted([photos[0].id, photos[1].id])  # not photos[2], photos[3]
    assert doc["notes"] == "camp day 3" and doc["tenant"]["slug"] == tenant.slug
    assert sorted(probe["files"]) == sorted(["input.json", "contract.json", "policy.md", "assets/000.jpg", "assets/001.jpg"])
    originals = {p.id: Path(p.source).read_text() for p in photos[:2]}
    assert probe["assets"] == originals  # a copy of exactly the pinned bytes
    assert probe["contract"] == cr.CONTRACT_PATH.read_text() and probe["policy"] == (DEMO_DIR / "policy.md").read_text()
    blob = json.dumps(doc)
    assert "source" not in blob and "secret_ref" not in blob and "external_id" not in blob and "/lib/" not in blob
    if os.geteuid() != 0:  # root ignores file modes
        assert probe["write_input.json"] == "denied" and probe["write_assets"] == "denied"
    assert all(Path(p.source).read_text() == originals[p.id] for p in photos[:2])


def test_the_prompt_is_staged_and_fed_to_stdin(make, tmp_path, photos, tenant):
    tdir = tmp_path / "tdir"
    shutil.copytree(DEMO_DIR, tdir)
    (tdir / "curator.md").write_text("Pick the three best photos. JSON only.")
    body = ("inp = os.environ['CF_INPUT_DIR']\n"
            f"open({str(tmp_path / 'prompt.txt')!r}, 'w').write(sys.stdin.read() + '|' + open(inp + '/prompt.md').read())\n"
            "sys.stdout.write('{\"version\":2,\"slots\":[]}')\n")
    runner = make(script(tmp_path, body), tenant_dir=tdir, prompt_file="curator.md")
    runner.enqueue("k", [photos[0].id])
    assert runner.run_next().outcome == "done"
    assert (tmp_path / "prompt.txt").read_text() == "Pick the three best photos. JSON only.|Pick the three best photos. JSON only."
    with pytest.raises(CuratorConfigError):
        make(script(tmp_path, ""), tenant_dir=tdir, prompt_file="../curator.md")
    with pytest.raises(CuratorConfigError):
        make(script(tmp_path, ""), tenant_dir=tdir, prompt_file="missing.md")


def test_env_allow_can_never_name_a_publisher_or_bot_secret(make, store, tenant, tmp_path):
    command = emit(tmp_path, out())
    with pytest.raises(CuratorConfigError, match="secrets"):
        make(command, env_allow=[tenant.channels[0].secret_ref])
    store.bind_bot(BotBinding(bot_id="b1", token_ref="TG_BOT_TOKEN_X", mode="steward", tenant_slugs=[tenant.slug]))
    with pytest.raises(CuratorConfigError, match="secrets"):
        make(command, env_allow=["TG_BOT_TOKEN_X"])
    rival = tenant.model_copy(update={"slug": "rival", "channels": [
        tenant.channels[0].model_copy(update={"secret_ref": "RIVAL_CHANNEL_TOKEN"})]})
    store.register(rival)                                   # another tenant's publisher key is just as forbidden
    with pytest.raises(CuratorConfigError, match="secrets"):
        make(command, env_allow=["RIVAL_CHANNEL_TOKEN"])
    make(command, env_allow=["LLM_KEY"])
    with pytest.raises(ValueError):
        cfg(command, env_allow=["lower-case"])


def test_a_bot_bound_after_construction_is_caught_before_the_next_run(make, store, tenant, photos, tmp_path):
    runner = make(emit(tmp_path, out()), env_allow=["LATE_BOT_TOKEN"])
    runner.enqueue("k", [photos[0].id])
    store.bind_bot(BotBinding(bot_id="b2", token_ref="LATE_BOT_TOKEN", mode="steward", tenant_slugs=[tenant.slug]))
    with pytest.raises(CuratorConfigError):
        runner.run_next()
    assert calls(tmp_path) == 0


def test_staged_bytes_must_match_the_pinned_digest_and_the_curator_does_not_start(make, tmp_path, photos):
    runner = make(emit(tmp_path, out()), max_attempts=1)
    job_id = runner.enqueue("k", [photos[0].id])
    Path(photos[0].source).write_text("swapped after pinning")
    report = runner.run_next()
    assert report.outcome == "failed" and "pinned sha256" in report.reason and calls(tmp_path) == 0
    assert runner.get_job(job_id).state == "failed"


def test_remote_and_oversized_assets_are_described_but_not_copied(make, store, monkeypatch, tmp_path, photos, tenant):
    remote = Asset(tenant_slug=tenant.slug, source="https://media.test/clip.mp4?sig=SECRET", kind="video", duration=9)
    store.add_asset(remote)
    big = tmp_path / "lib" / "big.mp4"
    big.write_bytes(b"v" * 5000)
    heavy = Asset(tenant_slug=tenant.slug, source=str(big), kind="video")
    store.add_asset(heavy)
    monkeypatch.setenv("CF_PROBE", str(tmp_path / "probe.json"))
    body = ("doc = json.load(open(os.environ['CF_INPUT_DIR'] + '/input.json'))\n"
            "open(os.environ['CF_PROBE'], 'w').write(json.dumps(doc))\n"
            "sys.stdout.write('{\"version\":2,\"slots\":[]}')\n")
    runner = make(script(tmp_path, body), env_allow=["CF_PROBE"], max_stage_bytes=1000)
    runner.enqueue("k", [remote.id, heavy.id, photos[0].id])
    assert runner.run_next().outcome == "done"
    doc = json.loads((tmp_path / "probe.json").read_text())
    files = {a["id"]: a["file"] for a in doc["assets"]}
    assert files[remote.id] is None and files[heavy.id] is None and files[photos[0].id] is not None
    assert "SECRET" not in json.dumps(doc)  # a signed URL is not handed over


# --- failures of the subprocess -----------------------------------------------------------------------------------


def test_a_failing_curator_spends_attempts_then_the_job_fails(make, tmp_path, photos):
    runner = make(script(tmp_path, "sys.stderr.write('model overloaded')\nsys.exit(3)\n"), max_attempts=3)
    job_id = runner.enqueue("k", [photos[0].id])
    reports = runner.drain()
    assert [r.outcome for r in reports] == ["requeued", "requeued", "failed", "idle"]
    assert "code 3" in reports[0].reason and "model overloaded" in reports[0].reason
    job = runner.get_job(job_id)
    assert job.state == "failed" and job.failures == 3 and "model overloaded" in job.error
    assert [r["outcome"] for r in runner.runs(job_id)] == ["failed"] * 3 and calls(tmp_path) == 3
    assert runner.run_next().reason == "empty"  # a failed job is final until someone uses a new batch key


def test_retry_waits_for_the_delay(make, clock, tmp_path, photos):
    runner = make(script(tmp_path, "sys.exit(1)\n"), retry_delay_s=300)
    job_id = runner.enqueue("k", [photos[0].id])
    assert runner.run_next().outcome == "requeued"
    assert runner.run_next().reason == "not_due" and calls(tmp_path) == 1
    clock.now = WED + timedelta(seconds=301)
    assert runner.run_next().outcome == "requeued" and calls(tmp_path) == 2
    assert runner.get_job(job_id).failures == 2


def test_a_curator_that_cannot_be_started_fails_the_attempt(make, tmp_path, photos):
    runner = make(["/nonexistent/curator-binary"], max_attempts=1)
    runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.outcome == "failed" and "cannot start" in report.reason


def test_timeout_kills_the_whole_process_group(make, tmp_path, photos):
    pids = tmp_path / "pids"
    body = (f"child = subprocess.Popen(['sleep', '60'])\nopen({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            "time.sleep(60)\n")
    runner = make(script(tmp_path, body), timeout_s=0.6, max_attempts=1)
    job_id = runner.enqueue("k", [photos[0].id])
    started = time.monotonic()
    report = runner.run_next()
    assert report.outcome == "failed" and "longer than" in report.reason and time.monotonic() - started < 10
    assert gone(*map(int, pids.read_text().split()))
    assert [r["outcome"] for r in runner.runs(job_id)] == ["timeout"]


def test_a_curator_stopped_by_its_own_alarm_counts_as_a_timeout(make, tmp_path, photos):
    """The curator arms an alarm for `timeout_s` before exec; it may fire a hair before the runner's own deadline."""
    runner = make(script(tmp_path, "time.sleep(60)\n"), timeout_s=1, max_attempts=1)
    job_id = runner.enqueue("k", [photos[0].id])
    started = time.monotonic()
    report = runner.run_next()
    assert report.outcome == "failed" and "longer than" in report.reason and time.monotonic() - started < 10
    assert [r["outcome"] for r in runner.runs(job_id)] == ["timeout"]


def test_output_flood_is_cut_off(make, tmp_path, photos):
    body = "sys.stdout.write('x' * 50000)\nsys.stdout.flush()\ntime.sleep(60)\n"
    runner = make(script(tmp_path, body), max_output_bytes=2000, max_attempts=1)
    runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.outcome == "failed" and "more than 2000 bytes" in report.reason


@pytest.mark.parametrize("text", ["not json", "```json\n{\"version\":2,\"slots\":[]}\n```", '{"version":2,"slots":[],"x":1}'])
def test_output_that_breaks_the_contract_makes_no_slots(make, store, tenant, tmp_path, photos, text):
    runner = make(emit(tmp_path, text), max_attempts=2)
    job_id = runner.enqueue("k", [photos[0].id])
    assert [r.outcome for r in runner.drain()] == ["requeued", "failed", "idle"]
    assert slots_of(store, tenant) == [] and runner.get_job(job_id).output is None
    assert [r["outcome"] for r in runner.runs(job_id)] == ["invalid", "invalid"]


# --- proposals are judged by the plan's own gates -----------------------------------------------------------------


def test_each_proposal_is_judged_and_rejections_carry_reasons(make, store, tenant, photos, tmp_path):
    tenant.schedule.daily_caps["post"] = 2
    payload = out(
        proposal(photos, 13),                                              # fine
        proposal(photos, 14, channels=["no-such-channel"]),                # unknown channel
        proposal(photos, 15, media=[photos[3].id]),                        # tenant's asset, but not in this batch
        proposal(photos, 16),                                              # second post of the day: fine
        proposal(photos, 17),                                              # third: daily cap 2
        proposal(photos, 12, day=10),                                      # in the past
        proposal(photos, 18, at="2026-13-45T25:00:00Z"),                   # matches the pattern, is not a time
    )
    runner = make(emit(tmp_path, payload))
    job_id = runner.enqueue("k", [photos[0].id, photos[1].id])
    report = runner.run_next()
    assert report.outcome == "done" and [s for s in report.slots] == [slot_id_for(tenant.slug, "k", i) for i in (0, 3)]
    reasons = {r["index"]: " | ".join(r["reasons"]) for r in report.rejected}
    assert "unknown channel no-such-channel" in reasons[1]
    assert "media outside the batch" in reasons[2]
    assert "daily cap: post" in reasons[4]
    assert "not in the future" in reasons[5]
    assert "invalid slot" in reasons[6]
    assert len(slots_of(store, tenant)) == 2
    assert runner.get_job(job_id).result["rejected"] == report.rejected


def test_a_slot_in_the_shabbat_window_is_rejected_even_without_a_blackout_rule(make, store, tenant, photos, tmp_path):
    assert tenant.schedule.blackout == []  # admit() alone would let these through
    window = friday_window(tenant)
    video = Asset(tenant_slug=tenant.slug, source="https://media.test/v.mp4", kind="video", duration=9)
    store.add_asset(video)
    before_photo = window.start - timedelta(minutes=20)   # photo lead 15 min: ok
    before_video = window.start - timedelta(minutes=20)   # video lead 60 min: too late
    payload = out(
        proposal(photos, at=(window.start + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")),
        proposal(photos, at=before_photo.strftime("%Y-%m-%dT%H:%M:%SZ")),
        proposal(photos, at=before_video.strftime("%Y-%m-%dT%H:%M:%SZ"), media=[video.id]),
        proposal(photos, at=(window.end + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    runner = make(emit(tmp_path, payload))
    runner.enqueue("k", [photos[0].id, video.id])
    report = runner.run_next()
    reasons = {r["index"]: " | ".join(r["reasons"]) for r in report.rejected}
    assert "shabbat: in_window" in reasons[0]
    assert "shabbat: send_deadline" in reasons[2]
    assert sorted(report.slots) == sorted(slot_id_for(tenant.slug, "k", i) for i in (1, 3)) and 1 not in reasons


def test_a_commerce_style_tenant_cannot_run_without_a_facts_policy(make, store, tenant, tmp_path):
    wwg = tenant.model_copy(update={"slug": "wwg", "facts_ref": "facts.json", "facts_version": "v1",
                                    "languages": tenant.languages.model_copy(update={"content": ["en"]})})
    store.register(wwg)
    with pytest.raises(CuratorConfigError, match="facts"):
        make(emit(tmp_path, out()), tn=wwg)
    facts_path = shutil.copy(ROOT / "tests/fixtures/wwg_facts_sample.json", tmp_path / "facts.json")
    policy = load_facts_policy(ROOT / "tenants/wwg/claims.yaml", facts_path, tenant_slug="wwg")
    with pytest.raises(CuratorConfigError, match="belongs to tenant"):
        make(emit(tmp_path, out()), tenant_dir=None, facts=policy)  # a policy of another tenant (demo vs wwg)


def test_free_prose_with_a_number_or_guarantee_never_becomes_a_slot(make, store, tenant, photos, tmp_path):
    wwg = tenant.model_copy(update={"slug": "wwg", "facts_ref": "facts.json", "facts_version": "v1",
                                    "languages": tenant.languages.model_copy(update={"content": ["en"]})})
    store.register(wwg)
    asset = Asset(tenant_slug="wwg", source=photos[0].source, kind="photo")
    store.add_asset(asset)
    facts_path = shutil.copy(ROOT / "tests/fixtures/wwg_facts_sample.json", tmp_path / "facts.json")
    policy = load_facts_policy(ROOT / "tenants/wwg/claims.yaml", facts_path, tenant_slug="wwg")
    ok = "Book one clean at {{claim:estimate_url}} and we handle the rest."
    payload = out(proposal([asset], 13, caption="Trusted by 200+ reviews"),
                  proposal([asset], 14, caption=ok, claims=["estimate_url"], visual={asset.id: {"caps": "ok"}}))
    runner = make(emit(tmp_path, payload), tn=wwg, tenant_dir=None, facts=policy)
    runner.enqueue("k", [asset.id])
    report = runner.run_next()
    assert report.slots == [slot_id_for("wwg", "k", 1)]
    assert report.rejected[0]["index"] == 0 and report.rejected[0]["reasons"][0].startswith("facts:")


# --- quota and concurrency ----------------------------------------------------------------------------------------


def test_runs_per_day_are_capped_per_tenant_and_reset_on_the_local_day(make, tenant, photos, tmp_path, clock):
    runner = make(emit(tmp_path, out()), max_runs_per_day=2)
    for n in range(3):
        runner.enqueue(f"b{n}", [photos[0].id])
    reports = runner.drain()
    assert [r.outcome for r in reports] == ["done", "done", "idle"] and reports[-1].reason == "quota"
    assert [j.state for j in runner.jobs()] == ["done", "done", "queued"] and calls(tmp_path) == 2
    clock.now = WED + timedelta(hours=14)  # 04:00 next day in Kyiv (UTC+2)
    assert runner.run_next().outcome == "done" and calls(tmp_path) == 3


def test_the_day_is_the_tenants_local_day(make, tenant, photos, tmp_path, clock):
    runner = make(emit(tmp_path, out()), max_runs_per_day=1)
    runner.enqueue("a", [photos[0].id])
    runner.enqueue("b", [photos[0].id])
    clock.now = datetime(2026, 11, 11, 21, 30, tzinfo=UTC)  # 23:30 Kyiv, Wednesday
    assert runner.run_next().outcome == "done"
    clock.now = datetime(2026, 11, 11, 21, 59, tzinfo=UTC)  # still Wednesday in Kyiv
    assert runner.run_next().reason == "quota"
    clock.now = datetime(2026, 11, 11, 22, 0, tzinfo=UTC)   # midnight in Kyiv
    assert runner.run_next().outcome == "done"


def test_the_quota_of_one_tenant_does_not_touch_another(make, store, tenant, photos, tmp_path, clock, work):
    other = tenant.model_copy(update={"slug": "other"})
    store.register(other)
    foreign = Asset(tenant_slug="other", source="https://media.test/x.jpg", kind="photo")
    store.add_asset(foreign)
    mine = make(emit(tmp_path, out()), max_runs_per_day=1)
    theirs = CuratorRunner(store, other, cfg(emit(tmp_path, out()), max_runs_per_day=1), clock=clock, workdir_root=work)
    mine.enqueue("a", [photos[0].id]); mine.enqueue("b", [photos[0].id]); theirs.enqueue("a", [foreign.id])
    assert mine.run_next().outcome == "done" and mine.run_next().reason == "quota"
    assert theirs.run_next().outcome == "done"


def test_a_killed_run_still_counts_against_the_quota(make, other_store, tenant, photos, tmp_path, clock):
    dead = make(emit(tmp_path, out()), max_runs_per_day=1)
    dead.enqueue("a", [photos[0].id])
    claim, _ = dead._claim(clock.now)           # claimed, subprocess "started", then the worker vanished
    assert claim is not None
    clock.now = WED + timedelta(minutes=5)
    survivor = make(emit(tmp_path, out()), st=other_store, max_runs_per_day=1)
    assert survivor.run_next().reason == "quota" and calls(tmp_path) == 0
    assert [r["outcome"] for r in survivor.runs(claim.job.id)] == ["lease_expired"]


def test_concurrency_is_capped_per_tenant(make, other_store, tenant, photos, tmp_path):
    a = make(emit(tmp_path, out()), max_concurrent=1)
    a.enqueue("a", [photos[0].id]); a.enqueue("b", [photos[0].id])
    first, _ = a._claim(WED)
    assert first is not None
    b = make(emit(tmp_path, out()), st=other_store, max_concurrent=1)
    assert b._claim(WED) == (None, "concurrency")
    wide = make(emit(tmp_path, out()), st=other_store, max_concurrent=2)
    second, _ = wide._claim(WED)
    assert second is not None and second.job.id != first.job.id


# --- lease, fencing, recovery -------------------------------------------------------------------------------------


def test_one_job_is_claimed_by_one_worker_only(make, other_store, tenant, photos, tmp_path):
    a = make(emit(tmp_path, out()), max_concurrent=5)
    a.enqueue("a", [photos[0].id])
    b = make(emit(tmp_path, out()), st=other_store, max_concurrent=5)
    first, _ = a._claim(WED)
    assert first is not None and b._claim(WED) == (None, "empty")


def test_a_worker_that_lost_its_lease_cannot_change_the_job(make, store, other_store, clock, tenant, photos, tmp_path):
    a = make(emit(tmp_path, three(photos)), max_concurrent=2)
    job_id = a.enqueue("a", [photos[0].id])
    zombie, _ = a._claim(clock.now)
    clock.now = WED + timedelta(minutes=5)             # a stalls; its lease (1 s) is long gone
    b = make(emit(tmp_path, three(photos)), st=other_store, max_concurrent=2)
    assert b.recover() == [job_id]
    heir, _ = b._claim(clock.now)
    assert heir is not None and heir.token != zombie.token
    # the zombie wakes up: every write is fenced by the token
    assert a._heartbeat(zombie) is False
    assert a._store_output(zombie, three(photos)) is False
    assert a._fail(zombie, "failed", "late").outcome == "lost"
    assert a._complete(zombie, [], []).outcome == "lost"
    assert a._suspend(zombie, shabbat.check(WED, [])).outcome == "lost"
    assert a.get_job(job_id).state == "running" and a.get_job(job_id).failures == 1
    assert b._store_output(heir, three(photos)) is True        # the heir is unaffected
    assert b._store_output(heir, out()) is False               # and the output is write-once


def test_a_live_lease_is_renewed_and_never_recovered(make, other_store, clock, tenant, photos, tmp_path):
    a = make(emit(tmp_path, out()), lease_s=60, heartbeat_s=10)
    job_id = a.enqueue("a", [photos[0].id])
    claim, _ = a._claim(clock.now)
    clock.now = WED + timedelta(seconds=50)
    assert a._heartbeat(claim) is True
    clock.now = WED + timedelta(seconds=100)           # past the first lease, inside the renewed one
    assert make(emit(tmp_path, out()), st=other_store, lease_s=60, heartbeat_s=10).recover() == []
    clock.now = WED + timedelta(seconds=111)
    assert make(emit(tmp_path, out()), st=other_store, lease_s=60, heartbeat_s=10).recover() == [job_id]


def test_a_slow_curator_keeps_its_lease_by_heartbeat(make, store, photos, tmp_path):
    clk = RealSpeed(WED)
    runner = make(script(tmp_path, "time.sleep(0.8)\nsys.stdout.write('{\"version\":2,\"slots\":[]}')\n"),
                  clk=clk, lease_s=0.6, heartbeat_s=0.1)
    job_id = runner.enqueue("k", [photos[0].id])
    assert runner.run_next().outcome == "done"
    row = store.db.execute("SELECT heartbeat_at FROM curator_job WHERE id=?", (job_id,)).fetchone()
    started = runner.runs(job_id)[0]["started_at"]
    assert datetime.fromisoformat(row[0]) - datetime.fromisoformat(started) >= timedelta(seconds=0.5)


def test_a_job_that_keeps_killing_its_worker_ends_up_failed(make, other_store, clock, tenant, photos, tmp_path):
    first = make(emit(tmp_path, out()), max_attempts=2)
    job_id = first.enqueue("a", [photos[0].id])
    for expected in ("queued", "failed"):
        claim, _ = first._claim(clock.now)
        assert claim is not None
        clock.now += timedelta(minutes=5)
        make(emit(tmp_path, out()), st=other_store, max_attempts=2).recover()
        assert first.get_job(job_id).state == expected
    assert first.get_job(job_id).error.startswith("lease expired")


RUNNER_PROCESS = """
import json, os
from datetime import datetime
from pathlib import Path
from content_factory.config import load_tenant
from content_factory.curator.runner import CuratorConfig, CuratorRunner
from content_factory.storage import Store
tenant = load_tenant(os.environ["CF_T_TENANT"])
tenant.schedule.blackout = []; tenant.schedule.min_gap_minutes = 0
tenant.approval.mode = "auto"; tenant.approval.require_for_kinds = []
now = datetime.fromisoformat(os.environ["CF_T_NOW"])
with Store(os.environ["CF_T_DB"]) as store:
    store.migrate(); store.register(tenant)
    runner = CuratorRunner(store, tenant, CuratorConfig(**json.loads(os.environ["CF_T_CFG"])), clock=lambda: now,
                           workdir_root=Path(os.environ["CF_T_WORK"]))
    print(runner.run_next(), flush=True)
"""


def test_a_runner_killed_in_the_middle_of_a_run_is_recovered_without_duplicate_slots(
        make, store, tenant, photos, tmp_path, work, clock):
    """The done-criterion of T3.8, with a real SIGKILL: the runner process dies while the curator is working."""
    marker, pids = tmp_path / "started", tmp_path / "pids"
    first_run = f"open({str(marker)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    body = (f"if os.path.exists({str(marker)!r}):\n"
            f"    sys.stdout.write({json.dumps(three(photos))!r})\n    sys.exit(0)\n" + first_run)
    command = script(tmp_path, body)
    config = cfg(command, lease_s=30, heartbeat_s=5)
    job_id = make(command, lease_s=30, heartbeat_s=5).enqueue("camp-day-3", [photos[0].id, photos[1].id])
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "CF_T_TENANT": str(DEMO_DIR), "CF_T_DB": str(store.path),
           "CF_T_NOW": WED.isoformat(), "CF_T_CFG": config.model_dump_json(), "CF_T_WORK": str(work)}
    victim = subprocess.Popen([sys.executable, "-c", RUNNER_PROCESS], env=env, stdout=subprocess.PIPE)
    orphan = None
    try:
        assert wait_until(marker.exists), "the curator never started"
        orphan = int(marker.read_text())
        victim.send_signal(signal.SIGKILL)               # the runner dies; nothing of it gets to clean up
        victim.wait()
        assert victim.returncode == -signal.SIGKILL
        mid = make(command).get_job(job_id)
        assert mid.state == "running" and mid.output is None and slots_of(store, tenant) == []
        assert [r["outcome"] for r in make(command).runs(job_id)] == [None]  # journalled, never closed

        clock.now = WED + timedelta(minutes=5)           # the lease (30 s) has run out
        survivor = make(command, lease_s=30, heartbeat_s=5)
        report = survivor.run_next()
        assert report.outcome == "done", report

        expected = [slot_id_for(tenant.slug, "camp-day-3", i) for i in range(3)]
        assert [s.id for s in slots_of(store, tenant)] == expected         # exactly one set
        assert len({s.id for s in slots_of(store, tenant)}) == 3
        job = survivor.get_job(job_id)
        assert job.state == "done" and job.failures == 1
        assert [r["outcome"] for r in survivor.runs(job_id)] == ["lease_expired", "ok"]
        assert not work.exists() or list(work.iterdir()) == []             # dead worker's sandbox was removed too
    finally:
        victim.kill()
        if orphan is not None:
            try:
                os.killpg(orphan, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_the_curator_of_a_killed_runner_ends_by_its_own_deadline(make, store, tenant, photos, tmp_path, work):
    """Nobody supervises the curator after a SIGKILL of the runner, yet it must not outlive `timeout_s` (and with it
    the room the start gate left before the Shabbat window)."""
    marker = tmp_path / "started"
    command = script(tmp_path, f"open({str(marker)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    config = cfg(command, timeout_s=3, lease_s=30, heartbeat_s=5)
    make(command).enqueue("orphan", [photos[0].id])
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "CF_T_TENANT": str(DEMO_DIR), "CF_T_DB": str(store.path),
           "CF_T_NOW": WED.isoformat(), "CF_T_CFG": config.model_dump_json(), "CF_T_WORK": str(work)}
    victim = subprocess.Popen([sys.executable, "-c", RUNNER_PROCESS], env=env, stdout=subprocess.PIPE)
    orphan = None
    try:
        assert wait_until(lambda: marker.exists() and marker.read_text()), "the curator never started"
        orphan = int(marker.read_text())
        victim.send_signal(signal.SIGKILL)
        victim.wait()
        assert alive(orphan)                                   # no runner is left to stop it ...
        assert wait_until(lambda: not alive(orphan), 12)       # ... and still it ends, by the alarm armed before exec
    finally:
        victim.kill()
        if orphan is not None:
            try:
                os.killpg(orphan, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for leftover in work.glob("cf-curator-*"):             # the dead runner left its read-only sandbox behind
            cr._remove_tree(leftover)


def test_a_crash_in_the_middle_of_the_slots_resumes_from_the_stored_output(
        make, store, other_store, tenant, photos, tmp_path, clock, monkeypatch):
    runner = make(emit(tmp_path, three(photos)), lease_s=30, heartbeat_s=5)
    job_id = runner.enqueue("k", [photos[0].id])
    original, made = Store.add_slot, []

    def dying(self, slot):
        if len(made) == 2:
            raise Crash("power cut after two slots")
        original(self, slot)
        made.append(slot.id)

    monkeypatch.setattr(Store, "add_slot", dying)
    with pytest.raises(Crash):
        runner.run_next()
    assert len(slots_of(store, tenant)) == 2 and runner.get_job(job_id).state == "running"
    assert runner.get_job(job_id).output == three(photos)               # kept: the curator is not asked again
    monkeypatch.setattr(Store, "add_slot", original)

    # The heir comes back when the first two slots (13:00 and 14:00) are already in the past. They exist, so they are
    # reported as made; judging them again would call them "not in the future" and lose them from the result.
    clock.now = WED + timedelta(hours=26, minutes=30)      # 2026-11-12 14:30Z
    heir = make(emit(tmp_path, out()), st=other_store, lease_s=30, heartbeat_s=5)   # would make zero slots if asked
    report = heir.run_next()
    assert report.outcome == "done" and calls(tmp_path) == 1           # no second curator run
    expected = [slot_id_for(tenant.slug, "k", i) for i in range(3)]
    assert [s.id for s in slots_of(store, tenant)] == expected and report.slots == expected and report.rejected == []
    assert [r["outcome"] for r in heir.runs(job_id)] == ["ok"]


def test_a_crash_after_the_last_slot_but_before_done_does_not_double_anything(
        make, store, other_store, tenant, photos, tmp_path, clock, monkeypatch):
    runner = make(emit(tmp_path, three(photos)), lease_s=30, heartbeat_s=5)
    job_id = runner.enqueue("k", [photos[0].id])
    real_complete = CuratorRunner._complete

    def dying(self, *args, **kwargs):
        raise Crash("killed between the last slot and the done mark")

    monkeypatch.setattr(CuratorRunner, "_complete", dying)
    with pytest.raises(Crash):
        runner.run_next()
    monkeypatch.setattr(CuratorRunner, "_complete", real_complete)
    assert len(slots_of(store, tenant)) == 3 and runner.get_job(job_id).state == "running"
    clock.now = WED + timedelta(minutes=5)
    assert make(emit(tmp_path, out()), st=other_store).run_next().outcome == "done"
    assert len(slots_of(store, tenant)) == 3 and calls(tmp_path) == 1
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE event='slot_added'").fetchone()[0] == 3


def test_a_worker_that_wakes_up_after_the_heir_finished_creates_nothing(
        make, store, other_store, tenant, photos, tmp_path, clock):
    a = make(emit(tmp_path, three(photos)), max_concurrent=2)
    a.enqueue("k", [photos[0].id])
    zombie, _ = a._claim(clock.now)
    assert a._store_output(zombie, three(photos))
    clock.now = WED + timedelta(minutes=5)
    heir = make(emit(tmp_path, out()), st=other_store)
    assert heir.run_next().outcome == "done" and len(slots_of(store, tenant)) == 3
    zombie.job = a.get_job(zombie.job.id)
    assert a._materialize(zombie).outcome == "lost" and len(slots_of(store, tenant)) == 3


def test_a_worker_that_stalls_after_the_check_cannot_make_a_slot_the_heir_rejected(
        make, store, other_store, tenant, photos, tmp_path, clock, monkeypatch):
    """The heartbeat before `_judge` is not a fence for the write that comes after it."""
    payload = out(proposal(photos))
    a = make(emit(tmp_path, payload))
    job_id = a.enqueue("fence-gap", [photos[0].id])
    claim, _ = a._claim(clock.now)
    assert a._store_output(claim, payload)
    claim.job = a.get_job(job_id)
    heir = make(emit(tmp_path, out()), st=other_store)
    judged = a._judge

    def judge_then_stall(*args):
        verdict = judged(*args)                       # A has passed its heartbeat and found the proposal fine ...
        clock.now = WED + timedelta(days=2)           # ... then it stalls: the lease runs out and the heir finishes,
        report = heir.run_next()                      # by which time the proposal is in the past and is rejected
        assert report.outcome == "done" and len(report.rejected) == 1 and slots_of(other_store, tenant) == []
        return verdict

    monkeypatch.setattr(a, "_judge", judge_then_stall)
    assert a._materialize(claim).outcome == "lost"
    assert slots_of(store, tenant) == [] and not store.db.in_transaction
    assert len(a.get_job(job_id).result["rejected"]) == 1


def test_recovery_removes_only_the_sandbox_of_the_dead_lease(
        make, store, other_store, tenant, photos, tmp_path, clock, work, monkeypatch):
    a = make(emit(tmp_path, out()))
    job_id = a.enqueue("cleanup-race", [photos[0].id])
    dead, _ = a._claim(clock.now)
    old = Path(tempfile.mkdtemp(prefix=f"cf-curator-{job_id}-{dead.token}-", dir=work))
    clock.now += timedelta(minutes=5)
    b = make(emit(tmp_path, out()), st=other_store)
    heir, glob = {}, Path.glob

    def glob_after_the_heir_took_the_job(path, pattern):
        if path == work and pattern.startswith(f"cf-curator-{job_id}-") and not heir:
            claim, _ = b._claim(clock.now)            # recovery has committed; the job is claimed again ...
            root = Path(tempfile.mkdtemp(prefix=f"cf-curator-{job_id}-{claim.token}-", dir=work))
            b._stage(root, claim.job)                 # ... and its new owner has built its sandbox
            heir.update(claim=claim, root=root)
        return glob(path, pattern)

    monkeypatch.setattr(Path, "glob", glob_after_the_heir_took_the_job)
    assert a.recover() == [job_id]
    assert not old.exists()                           # the dead worker's directory is gone
    try:
        assert heir["root"].exists() and b._heartbeat(heir["claim"])   # the live one is untouched
    finally:
        cr._remove_tree(heir["root"])                 # staged inputs are read-only: tmp_path cleanup cannot do it


# --- Shabbat ------------------------------------------------------------------------------------------------------


def test_nothing_starts_inside_the_window(make, store, tenant, photos, tmp_path, clock):
    window = friday_window(tenant)
    runner = make(emit(tmp_path, out()))
    job_id = runner.enqueue("k", [photos[0].id])        # queueing is storage, not action: allowed in the window
    clock.now = window.start + timedelta(hours=3)
    report = runner.run_next()
    assert (report.outcome, report.reason, report.code) == ("idle", "shabbat", "in_window")
    assert report.resume_at == window.end
    assert calls(tmp_path) == 0 and runner.get_job(job_id).state == "queued" and runner.runs(job_id) == []
    clock.now = window.end                              # the first allowed instant
    assert runner.run_next().outcome == "done"


def test_a_run_that_could_not_finish_before_the_window_is_not_started(make, tenant, photos, tmp_path, clock):
    window = friday_window(tenant)
    runner = make(emit(tmp_path, out()), timeout_s=600)      # needs 10 minutes
    runner.enqueue("k", [photos[0].id])
    clock.now = window.start - timedelta(minutes=5)
    report = runner.run_next()
    assert (report.reason, report.code) == ("shabbat", "send_deadline") and calls(tmp_path) == 0
    clock.now = window.start - timedelta(minutes=11)
    assert runner.run_next().outcome == "done"


def test_a_window_that_opens_while_the_input_is_staged_prevents_the_start(
        make, store, tenant, photos, tmp_path, clock, monkeypatch):
    window = friday_window(tenant)
    runner = make(emit(tmp_path, out()))
    job_id = runner.enqueue("k", [photos[0].id])
    clock.now = window.start - timedelta(minutes=10)
    staged = runner._stage

    def slow_stage(root, job):
        box = staged(root, job)
        clock.now = window.start + timedelta(minutes=1)   # copying the files took long enough to cross the boundary
        return box

    monkeypatch.setattr(runner, "_stage", slow_stage)
    report = runner.run_next()
    assert (report.outcome, report.code) == ("shabbat", "in_window") and calls(tmp_path) == 0
    job = runner.get_job(job_id)
    assert job.state == "queued" and job.failures == 0 and job.not_before == window.end
    assert [r["outcome"] for r in runner.runs(job_id)] == ["shabbat"] and list(runner.workdir_root.iterdir()) == []
    monkeypatch.setattr(runner, "_stage", staged)
    clock.now = window.end + timedelta(minutes=1)
    assert runner.run_next().outcome == "done" and calls(tmp_path) == 1 and runner.get_job(job_id).failures == 0


def test_a_running_curator_is_killed_at_the_window_and_the_job_waits_without_losing_an_attempt(
        make, store, tenant, photos, tmp_path, clock):
    window = friday_window(tenant)
    marker, pids = tmp_path / "started", tmp_path / "pids"
    # Friday-night proposals would be rejected, so propose for the Monday after.
    monday = out(proposal(photos, 10, day=16), proposal(photos, 11, day=16))
    body = (f"if os.path.exists({str(marker)!r}):\n    sys.stdout.write({json.dumps(monday)!r})\n    sys.exit(0)\n"
            f"child = subprocess.Popen(['sleep', '60'])\n"
            f"open({str(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
            f"open({str(marker)!r}, 'w').write('1')\ntime.sleep(60)\n")
    runner = make(script(tmp_path, body), timeout_s=30)
    job_id = runner.enqueue("k", [photos[0].id])
    clock.now = window.start - timedelta(minutes=5)

    def sundown():
        wait_until(marker.exists)
        clock.now = window.start + timedelta(minutes=1)   # the boundary passes while the curator works

    thread = threading.Thread(target=sundown)
    thread.start()
    started = time.monotonic()
    report = runner.run_next()
    thread.join()
    assert (report.outcome, report.code) == ("shabbat", "in_window") and time.monotonic() - started < 10
    assert gone(*map(int, pids.read_text().split()))     # the curator AND its child are dead
    job = runner.get_job(job_id)
    assert job.state == "queued" and job.failures == 0 and job.not_before == window.end
    assert [r["outcome"] for r in runner.runs(job_id)] == ["shabbat"] and slots_of(store, tenant) == []

    clock.now = window.start + timedelta(hours=5)         # still the window: nothing happens
    assert runner.run_next().reason == "shabbat" and calls(tmp_path) == 1
    clock.now = window.end + timedelta(minutes=30)
    assert runner.run_next().outcome == "done" and calls(tmp_path) == 2
    assert runner.get_job(job_id).failures == 0 and len(slots_of(store, tenant)) == 2


def test_the_tenants_own_blackout_rules_also_stop_the_curator(make, tenant, photos, tmp_path, clock):
    from content_factory.config import WeeklyBlackout
    tenant.schedule.blackout = [WeeklyBlackout(type="weekly", **{"from": "wed 13:00", "to": "wed 15:00"})]  # Kyiv time
    runner = make(emit(tmp_path, out()))
    job_id = runner.enqueue("k", [photos[0].id])
    report = runner.run_next()                       # WED 12:00Z is 14:00 in Kyiv
    assert (report.outcome, report.reason) == ("idle", "shabbat") and "blackout: weekly" in str(runner._gate(WED))
    assert calls(tmp_path) == 0
    clock.now = WED + timedelta(hours=2)             # 16:00 Kyiv
    assert runner.run_next().outcome == "done" and runner.get_job(job_id).state == "done"


def test_an_error_in_the_shabbat_evaluation_stops_everything(make, tenant, photos, tmp_path, monkeypatch, clock):
    real = shabbat.check
    broken = threading.Event()

    def check(*args, **kwargs):
        if broken.is_set():
            raise RuntimeError("tz database unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(cr.shabbat, "check", check)
    marker, pids = tmp_path / "started", tmp_path / "pids"
    body = f"open({str(pids)!r}, 'w').write(str(os.getpid()))\nopen({str(marker)!r}, 'w').write('1')\ntime.sleep(60)\n"
    runner = make(script(tmp_path, body))
    job_id = runner.enqueue("k", [photos[0].id])

    thread = threading.Thread(target=lambda: (wait_until(marker.exists), broken.set()))
    thread.start()
    report = runner.run_next()                            # mid-run: the check starts raising
    thread.join()
    assert (report.outcome, report.code) == ("shabbat", "error_internal")
    assert gone(int(pids.read_text())) and runner.get_job(job_id).failures == 0
    n = calls(tmp_path)
    after = runner.run_next()                             # and a new run does not start while it is broken
    assert (after.outcome, after.reason, after.code) == ("idle", "shabbat", "error_internal") and calls(tmp_path) == n


def test_a_naive_clock_is_a_stop_not_a_go(make, tenant, photos, tmp_path, clock):
    runner = make(emit(tmp_path, out()))
    runner.enqueue("k", [photos[0].id])
    clock.now = datetime(2026, 11, 11, 12, 0)
    with pytest.raises(ValueError, match="aware"):
        runner.run_next()
    assert calls(tmp_path) == 0


def test_the_slots_stop_at_the_boundary_and_continue_after_it(
        make, store, tenant, photos, tmp_path, clock, monkeypatch):
    window = friday_window(tenant)
    monday = out(proposal(photos, 10, day=16), proposal(photos, 11, day=16), proposal(photos, 12, day=16))
    runner = make(emit(tmp_path, monday))
    job_id = runner.enqueue("k", [photos[0].id])
    clock.now = window.start - timedelta(minutes=30)
    original = Store.add_slot

    def add_then_sundown(self, slot):
        original(self, slot)
        clock.now = window.start + timedelta(minutes=1)    # the window opens after the first slot

    monkeypatch.setattr(Store, "add_slot", add_then_sundown)
    report = runner.run_next()
    assert report.outcome == "shabbat" and len(slots_of(store, tenant)) == 1
    job = runner.get_job(job_id)
    assert job.state == "queued" and job.output == monday and job.failures == 0
    monkeypatch.setattr(Store, "add_slot", original)
    clock.now = window.end + timedelta(minutes=1)
    assert runner.run_next().outcome == "done" and calls(tmp_path) == 1   # resumed from the stored output
    assert [s.id for s in slots_of(store, tenant)] == [slot_id_for(tenant.slug, "k", i) for i in range(3)]


# --- configuration ------------------------------------------------------------------------------------------------


def test_curator_config_is_loaded_and_validated(tmp_path):
    path = tmp_path / "curator.yaml"
    path.write_text("command: [claude, -p, --output-format, text]\nprompt_file: curator.md\ntimeout_s: 600\n"
                    "max_runs_per_day: 4\nenv_allow: [ANTHROPIC_API_KEY]\n")
    loaded = load_curator_config(tmp_path)
    assert loaded.command[0] == "claude" and loaded.timeout_s == 600 and loaded.max_concurrent == 1
    for text in ("command: []\n", "command: [x]\nunknown: 1\n", "command: [x]\nheartbeat_s: 30\nlease_s: 60\n",
                 "command: [x]\nenv_allow: [lower]\n", "command: [x]\ntimeout_s: 0\n", "- not a mapping\n"):
        path.write_text(text)
        with pytest.raises(ValueError, match="Invalid curator config"):
            load_curator_config(path)
    with pytest.raises(ValueError):
        load_curator_config(tmp_path / "missing.yaml")


def test_the_tenant_must_be_registered(store, tenant, tmp_path, clock):
    ghost = tenant.model_copy(update={"slug": "ghost"})
    with pytest.raises(CuratorConfigError, match="not registered"):
        CuratorRunner(store, ghost, cfg(emit(tmp_path, out())), clock=clock)


# --- contract v2 (T3.3): claims, visual verdicts, reservation, channel limits, input v2, previews ------------------


def wwg_tenant(store, tenant, tmp_path, photos, **channel):
    """A commerce-shaped tenant on the demo channels with the sample facts file and its policy."""
    channels = [tenant.channels[0].model_copy(update=channel)] if channel else tenant.channels
    wwg = tenant.model_copy(update={"slug": "wwg", "facts_ref": "facts.json", "facts_version": "v1",
                                    "channels": channels,
                                    "languages": tenant.languages.model_copy(update={"content": ["en"]})})
    store.register(wwg)
    assets = []
    for photo in photos:
        asset = Asset(tenant_slug="wwg", source=photo.source, kind="photo")
        store.add_asset(asset)
        assets.append(asset)
    facts_path = shutil.copy(ROOT / "tests/fixtures/wwg_facts_sample.json", tmp_path / "facts.json")
    return wwg, load_facts_policy(ROOT / "tenants/wwg/claims.yaml", facts_path, tenant_slug="wwg"), assets


def ok_visual(*assets):
    return {a.id: {"caps": "ok"} for a in assets}  # the sample facts file has one visual rule


def reasons_by_index(report):
    return {r["index"]: " | ".join(r["reasons"]) for r in report.rejected}


def test_claims_are_rendered_by_the_factory_and_the_slot_keeps_the_rendered_text(make, store, tenant, photos, tmp_path):
    wwg, policy, assets = wwg_tenant(store, tenant, tmp_path, photos)
    payload = out(
        proposal(assets, 13, caption="Fresh start. Book {{claim:price_standard}}: {{claim:estimate_url}}",
                 claims=["price_standard", "estimate_url"], visual=ok_visual(assets[0])),
        proposal(assets, 14, caption="Book standard cleaning from $175", visual=ok_visual(assets[0])),  # typed claim
        proposal(assets, 15, caption="{{claim:reviews}}", claims=["reviews"], visual=ok_visual(assets[0])),  # on hold
        proposal(assets, 16, caption="Sparkling, eco-friendly and {{claim:fully_insured}}", claims=["fully_insured"],
                 visual=ok_visual(assets[0])))
    runner = make(emit(tmp_path, payload), tn=wwg, tenant_dir=None, facts=policy)
    runner.enqueue("k", [assets[0].id])
    report = runner.run_next()
    assert report.slots == [slot_id_for("wwg", "k", 0)]
    slot = store.get_slot("wwg", report.slots[0])
    assert slot.caption == "Fresh start. Book standard cleaning from $175: https://cleaning.example.test/book/"
    assert policy.check_text(slot.caption).ok and policy.check_text(slot.caption).fact_ids == ["estimate_url",
                                                                                              "price_standard"]
    reasons = reasons_by_index(report)
    assert "price_standard is typed as prose" in reasons[1]
    assert "claim reviews is hold" in reasons[2]
    assert "facts: unapproved_claim: eco-friendly" in reasons[3]
    stored = runner.get_job(runner.jobs()[0].id).output["slots"][0]
    assert "{{claim:price_standard}}" in stored["caption"]  # the journal keeps what the curator wrote


def test_visual_verdicts_must_be_complete_and_a_condemned_frame_is_not_used(make, store, tenant, photos, tmp_path):
    wwg, policy, assets = wwg_tenant(store, tenant, tmp_path, photos)
    two = [assets[0].id, assets[1].id]
    payload = out(
        proposal(assets, 10, media=two, visual=ok_visual(assets[0], assets[1])),             # complete: made
        proposal(assets, 11),                                                                   # no visual at all
        proposal(assets, 12, media=two, visual=ok_visual(assets[0])),                           # second frame missing
        proposal(assets, 13, visual={assets[0].id: {"caps": "violated"}}),                      # its own verdict
        proposal(assets, 14, visual={assets[0].id: {"caps": "ok", "hats": "ok"}}),              # unknown rule
        proposal(assets, 15, visual={**ok_visual(assets[0]), assets[2].id: {"caps": "ok"}}),     # stray media
        proposal(assets, 16, visual={assets[0].id: {}}),                                        # no verdict for caps
        proposal(assets, 17, visual={assets[0].id: {"caps": "unsure"}}))                        # unsure passes here
    runner = make(emit(tmp_path, payload), tn=wwg, tenant_dir=None, facts=policy)
    runner.enqueue("k", two)
    report = runner.run_next()
    assert sorted(report.slots) == sorted(slot_id_for("wwg", "k", i) for i in (0, 7))
    reasons = reasons_by_index(report)
    assert "a verdict for every media item and every visual rule is required" in reasons[1]
    assert f"no verdicts for {assets[1].id}" in reasons[2]
    assert "violates ['caps']" in reasons[3]
    assert "unknown rules ['hats']" in reasons[4]
    assert "not in the slot" in reasons[5]
    assert "has no verdict for ['caps']" in reasons[6]


def test_a_tenant_without_visual_rules_takes_no_verdicts(make, store, tenant, photos, tmp_path):
    payload = out(proposal(photos, 13, visual={photos[0].id: {"caps": "ok"}}), proposal(photos, 14))
    runner = make(emit(tmp_path, payload))
    runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.slots == [slot_id_for(tenant.slug, "k", 1)]
    assert "no visual rules" in reasons_by_index(report)[0]


def test_frames_planned_by_another_batch_are_taken_reuse_inside_a_batch_is_allowed(make, store, tenant, photos,
                                                                                  tmp_path):
    first = make(emit(tmp_path, out(proposal(photos, 10, media=[photos[0].id]), proposal(photos, 12))))
    first.enqueue("a", [photos[0].id])
    assert len(first.run_next().slots) == 2  # the same frame twice inside one batch: the curator's choice
    second = make(emit(tmp_path, out(proposal(photos, 14, day=16), proposal(photos, 15, day=16, media=[photos[1].id]))))
    second.enqueue("b", [photos[0].id, photos[1].id])
    report = second.run_next()
    assert report.slots == [slot_id_for(tenant.slug, "b", 1)], report.rejected
    assert f"media already planned in slot {slot_id_for(tenant.slug, 'a', 0)}" in reasons_by_index(report)[0]
    store.cancel(tenant.slug, slot_id_for(tenant.slug, "a", 0))
    store.cancel(tenant.slug, slot_id_for(tenant.slug, "a", 1))
    third = make(emit(tmp_path, out(proposal(photos, 16, day=16))))
    third.enqueue("c", [photos[0].id])
    assert len(third.run_next().slots) == 1  # a cancelled slot frees its frames


def test_a_published_frame_is_not_offered_again(make, store, tenant, photos, tmp_path):
    done = make(emit(tmp_path, out(proposal(photos, 10))))
    done.enqueue("a", [photos[0].id])
    slot = store.get_slot(tenant.slug, done.run_next().slots[0])
    store.begin_delivery(slot, slot.channel_ids[0])  # a delivery that may be public
    store.cancel(tenant.slug, slot.id)
    again = make(emit(tmp_path, out(proposal(photos, 14, day=16))))
    again.enqueue("b", [photos[0].id])
    report = again.run_next()
    assert report.slots == [] and "media already published" in reasons_by_index(report)[0]


def test_curator_respects_channel_reservations_and_copies_until_refusal(make, store, tenant, photos, tmp_path):
    duplicate = Asset(tenant_slug=tenant.slug, source=photos[1].source, kind="photo")
    store.add_asset(duplicate)
    planned = Slot(tenant_slug=tenant.slug, at=WED + timedelta(days=1), kind="post", channel_ids=["demo-feed"],
                   media_ids=[photos[0].id], channel_content={"demo-feed": ChannelContent(media_ids=[photos[1].id])})
    store.add_slot(planned)
    runner = make(emit(tmp_path, out(proposal(photos, 14, day=16, media=[duplicate.id]))))
    assert runner._planned(WED)[0]["media"] == [photos[1].id]
    runner.enqueue("copy", [duplicate.id])
    assert "media already planned" in reasons_by_index(runner.run_next())[0]
    store.checkpoint(store.begin_delivery(planned, "demo-feed"), Result(state="failed"))
    assert runner._planned(WED)[0]["media"] == []
    runner = make(emit(tmp_path, out(proposal(photos, 14, day=16, media=[photos[1].id]))))
    runner.enqueue("released", [photos[1].id])
    assert len(runner.run_next().slots) == 1


def test_a_reel_is_exactly_one_video(make, store, tenant, photos, tmp_path):
    video = Asset(tenant_slug=tenant.slug, source="https://media.test/v.mp4", kind="video", duration=20)
    store.add_asset(video)
    payload = out(proposal(photos, 13, kind="reel"), proposal(photos, 15, kind="reel", media=[video.id]))
    runner = make(emit(tmp_path, payload))
    runner.enqueue("k", [photos[0].id, video.id])
    report = runner.run_next()
    assert report.slots == [slot_id_for(tenant.slug, "k", 1)]
    assert "a reel is exactly one video" in reasons_by_index(report)[0]


def test_the_caption_limit_of_the_channel_type_applies(make, store, tenant, photos, tmp_path):
    wwg, policy, assets = wwg_tenant(store, tenant, tmp_path, photos, type="gmb")
    long_text = ("A calm and bright kitchen. " * 60).strip()
    assert 1500 < len(long_text) < 2200
    payload = out(proposal(assets, 13, caption=long_text, visual=ok_visual(assets[0])),
                  proposal(assets, 15, caption=long_text[:1400], visual=ok_visual(assets[0])))
    runner = make(emit(tmp_path, payload), tn=wwg, tenant_dir=None, facts=policy)
    runner.enqueue("k", [assets[0].id])
    report = runner.run_next()
    assert report.slots == [slot_id_for("wwg", "k", 1)]
    assert "gmb takes 1500" in reasons_by_index(report)[0]


def _dump_input(tmp_path, body_out):
    return script(tmp_path, "inp = os.environ['CF_INPUT_DIR']\n"
                            f"open({str(tmp_path / 'seen.json')!r}, 'w').write(open(inp + '/input.json').read())\n"
                            "files = sorted(os.path.relpath(os.path.join(d, f), inp) for d, _, fs in os.walk(inp) for f in fs)\n"
                            f"open({str(tmp_path / 'files.json')!r}, 'w').write(json.dumps(files))\n"
                            f"sys.stdout.write({json.dumps(body_out)!r})\n")


def test_input_v2_carries_the_claim_catalogue_rules_plan_and_windows(make, store, tenant, photos, tmp_path):
    wwg, policy, assets = wwg_tenant(store, tenant, tmp_path, photos)
    planned = make(emit(tmp_path, out(proposal(assets, 10, visual=ok_visual(assets[0])))), tn=wwg, tenant_dir=None,
                   facts=policy)
    planned.enqueue("first", [assets[0].id])
    assert planned.run_next().outcome == "done"
    runner = make(_dump_input(tmp_path, out()), tn=wwg, tenant_dir=None, facts=policy)
    runner.enqueue("second", [assets[1].id])
    assert runner.run_next().outcome == "done"
    doc = json.loads((tmp_path / "seen.json").read_text())
    assert doc["version"] == 2 and doc["tenant"]["approval_mode"] == "none"
    claims = {c["ref"]: c for c in doc["facts"]["claims"]}
    assert claims["estimate_url"]["text"] == "https://cleaning.example.test/book/" and "reviews" not in claims
    assert doc["facts"]["version"] == policy.version and doc["facts"]["visual_rules"] == {"caps": "Avoid"}
    assert doc["planned"] == [{"at": "2026-11-12T10:00:00.000000+00:00", "kind": "post", "channels": ["demo-feed"],
                               "media": [assets[0].id]}]
    window = friday_window(wwg)
    assert doc["blocked"][0] == {"start": cr._ts(window.start), "end": cr._ts(window.end),
                                 "places": list(window.names)}
    assert doc["lead_minutes"] == {"photo": 15, "video": 60}
    assert doc["tenant"]["channels"][0]["caption_limit"] is None


def test_a_preview_replaces_the_original_and_a_bad_preview_fails_the_input(make, store, tenant, photos, tmp_path):
    from PIL import Image
    still = tmp_path / "still.jpg"
    Image.new("RGB", (40, 30), (10, 120, 200)).save(still, "JPEG")
    runner = make(_dump_input(tmp_path, out()))
    runner.preview = lambda asset: still if asset.id == photos[0].id else None
    runner.enqueue("k", [photos[0].id, photos[1].id])
    assert runner.run_next().outcome == "done"
    doc = json.loads((tmp_path / "seen.json").read_text())
    by_id = {a["id"]: a for a in doc["assets"]}
    assert by_id[photos[0].id]["preview"].startswith("previews/") and by_id[photos[0].id]["file"] is None
    assert by_id[photos[1].id]["preview"] is None and by_id[photos[1].id]["file"].startswith("assets/")
    files = json.loads((tmp_path / "files.json").read_text())
    assert by_id[photos[0].id]["preview"] in files and len([f for f in files if f.startswith("assets/")]) == 1

    text = tmp_path / "not-an-image.jpg"
    text.write_text("hello")
    bad = make(_dump_input(tmp_path, out()), max_attempts=1)
    bad.preview = lambda asset: text
    job_id = bad.enqueue("bad", [photos[2].id])
    report = bad.run_next()
    assert report.outcome == "failed" and "neither JPEG nor PNG" in report.reason
    assert bad.get_job(job_id).output is None


def test_the_command_receives_the_contract_inline_and_its_box(make, tenant, photos, tmp_path):
    body = ("schema = json.loads(sys.argv[1])\n"
            "assert '$schema' not in schema and '$id' not in schema and schema['properties']['version'] == {'const': 2}\n"
            "assert os.path.realpath(sys.argv[2]) == os.path.realpath(os.environ['HOME'])\n"
            "sys.stdout.write('{\"version\":2,\"slots\":[]}')\n")
    runner = make([*script(tmp_path, body), "{contract_json}", "{box}"])
    runner.enqueue("k", [photos[0].id])
    assert runner.run_next().outcome == "done"


def test_the_tenant_prompts_and_configs_load(store, tenant, clock, tmp_path):
    for slug in ("wwg", "yourhelp"):
        config = load_curator_config(ROOT / "tenants" / slug)
        assert config.sandbox == "bwrap" and config.prompt_file == "curator.md"
        assert "{contract_json}" in config.command and config.env_allow == ["CLAUDE_CODE_OAUTH_TOKEN"]
        assert "--tools" in config.command and config.command[config.command.index("--tools") + 1] == "Read"
        assert (ROOT / "tenants" / slug / "curator.md").read_text().strip()
    wwg_prompt = (ROOT / "tenants/wwg/curator.md").read_text()
    assert "{{claim:<ref>}}" in wwg_prompt and "visual" in wwg_prompt
    yourhelp = (ROOT / "tenants/yourhelp/curator.md").read_text()
    assert "`claims` всегда `[]`" in yourhelp and "донат" in yourhelp and "имена и фамилии детей" in yourhelp
    wwg = load_tenant(ROOT / "tenants/wwg/tenant.yaml")
    assert wwg.kind.value == "commerce" and {c.active_publisher.value for c in wwg.channels} == {"legacy_autopost"}
    assert {c.publisher for c in wwg.channels} == {"dry"}


# --- the jail (sandbox: bwrap) --------------------------------------------------------------------------------------


def _bwrap_works():
    from content_factory.curator.sandbox import Bwrap, SandboxError
    try:
        jail = Bwrap()
    except SandboxError:
        return False
    with tempfile.TemporaryDirectory() as box:
        return subprocess.run(jail.argv(["/bin/true"], Path(box)), capture_output=True).returncode == 0


needs_bwrap = pytest.mark.skipif(not _bwrap_works(), reason="bubblewrap with user namespaces is not available")


def jailed(tmp_path, body):
    """A curator script that the jail can see: alone in its own directory, stdlib only."""
    directory = tmp_path / "jailbin"
    directory.mkdir(exist_ok=True)
    path = directory / "curator.py"
    path.write_text("import json, os, sys\n" + body)
    return ["/usr/bin/python3", "-I", str(path)], [str(directory)]


LOOK = ("targets = json.loads(sys.argv[1])\n"
        "seen = [t for t in targets if os.path.exists(t)]\n"
        "inp = os.environ['CF_INPUT_DIR']\n"
        "doc = json.load(open(inp + '/input.json'))\n"
        "open(os.environ['HOME'] + '/scratch', 'w').write('home is writable')\n"
        "sys.stdout.write('{\"version\":2,\"slots\":[]}' if not seen and doc['version'] == 2 else 'LEAK ' + repr(seen))\n")


def _targets(store, tmp_path):
    secret = tmp_path / "other-tenant.txt"
    secret.write_text("not for the curator")
    found = [str(store.path), str(DEMO_DIR / "policy.md"), str(secret)]
    found += [p for p in ("/secure", "/root", "/home", "/opt", "/var/lib") if Path(p).exists()]
    # the home itself is a parent of the test directories (visible, empty); what lies in it must not be
    on_the_way = {a for a in (tmp_path, *tmp_path.parents)}
    found += [str(p) for p in sorted(Path.home().iterdir())[:40] if p not in on_the_way and not p.is_symlink()]
    return found


@needs_bwrap
def test_the_jailed_curator_sees_no_database_no_tenant_files_and_no_home(make, store, photos, tmp_path):
    command, ro = jailed(tmp_path, LOOK)
    targets = _targets(store, tmp_path)
    runner = make([*command, json.dumps(targets)], sandbox="bwrap", sandbox_ro_paths=ro)
    job_id = runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.outcome == "done", report.reason
    assert runner.get_job(job_id).output == out()


@needs_bwrap
def test_without_the_jail_the_same_curator_sees_the_database(make, store, photos, tmp_path):
    command, _ = jailed(tmp_path, LOOK)
    runner = make([*command, json.dumps(_targets(store, tmp_path))], max_attempts=1)
    runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.outcome == "failed" and "invalid" in report.reason  # it printed LEAK: the probe is meaningful


@needs_bwrap
def test_a_jail_that_would_show_the_database_refuses_the_runner(make, store, photos, tmp_path):
    command, ro = jailed(tmp_path, LOOK)
    with pytest.raises(CuratorConfigError, match="shows paths it must hide"):
        make([*command, "[]"], sandbox="bwrap", sandbox_ro_paths=[*ro, str(store.path.parent)])


def test_a_missing_bwrap_refuses_the_runner(make, monkeypatch, photos, tmp_path):
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "bwrap" else real(name, *a, **k))
    command, ro = jailed(tmp_path, LOOK)
    with pytest.raises(CuratorConfigError, match="bwrap is not installed"):
        make([*command, "[]"], sandbox="bwrap", sandbox_ro_paths=ro)


@needs_bwrap
def test_the_jailed_curator_dies_with_its_jail_at_the_window(make, store, tenant, photos, tmp_path, clock):
    window = friday_window(tenant)
    marker = tmp_path / "jail-started"
    command, ro = jailed(tmp_path, "import time\nopen(sys.argv[1] + '/m', 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    marker.mkdir()
    runner = make([*command, str(marker)], sandbox="bwrap", sandbox_ro_paths=ro, timeout_s=30)
    # the script reports its start in a directory outside its box: bind that one writable, for this test only
    runner._jail.argv = (lambda original: lambda cmd, box: original(cmd, box)[:-len(cmd) - 1]
                         + ["--bind", str(marker), str(marker), "--", *cmd])(runner._jail.argv)
    runner.enqueue("k", [photos[0].id])
    clock.now = window.start - timedelta(minutes=40)

    def sundown():
        wait_until(lambda: (marker / "m").exists())
        clock.now = window.start + timedelta(minutes=1)

    thread = threading.Thread(target=sundown)
    thread.start()
    started = time.monotonic()
    report = runner.run_next()
    thread.join()
    assert (report.outcome, report.code) == ("shabbat", "in_window") and time.monotonic() - started < 10
    assert wait_until(lambda: subprocess.run(["pgrep", "-f", str(command[-1])], capture_output=True).returncode == 1, 5)


@needs_bwrap
@pytest.mark.parametrize("what", ["database", "tenant_dir", "facts_file"])
def test_a_protected_path_mounted_by_its_own_name_still_refuses_the_runner(make, store, tenant, photos, tmp_path, what):
    command, ro = jailed(tmp_path, LOOK)
    wwg, policy, _ = wwg_tenant(store, tenant, tmp_path, photos)
    mounted = {"database": store.path, "tenant_dir": DEMO_DIR, "facts_file": policy.facts.path}[what]
    with pytest.raises(CuratorConfigError, match="shows paths it must hide"):
        make([*command, "[]"], sandbox="bwrap", sandbox_ro_paths=[*ro, str(mounted)], tn=wwg, facts=policy)


def test_the_frame_reservation_is_read_again_under_the_writer_lock(make, store, other_store, tenant, photos, tmp_path):
    runner = make(emit(tmp_path, out(proposal(photos, 10), proposal(photos, 15, media=[photos[1].id]))))
    judge = runner._judge

    def judge_then_lose_the_race(proposal_, slot_id, *rest):
        result = judge(proposal_, slot_id, *rest)
        if slot_id == slot_id_for(tenant.slug, "k", 0):  # a rival batch plans photo 0 after our snapshot was read
            other_store.add_slot(Slot(id=new_id(), tenant_slug=tenant.slug, at=datetime(2026, 11, 13, 10, tzinfo=UTC),
                                      kind=Kind.POST, channel_ids=["demo-feed"], caption="rival",
                                      media_ids=[photos[0].id]))
        return result

    runner._judge = judge_then_lose_the_race
    runner.enqueue("k", [photos[0].id, photos[1].id])
    report = runner.run_next()
    assert report.slots == [slot_id_for(tenant.slug, "k", 1)], report.rejected
    assert "store refused the slot" in reasons_by_index(report)[0] and "media already planned" in reasons_by_index(report)[0]
    assert [s.caption for s in slots_of(store, tenant) if photos[0].id in s.media_ids] == ["rival"]


def test_an_answer_that_carries_the_curators_own_token_is_refused(make, store, tenant, photos, tmp_path, monkeypatch):
    monkeypatch.setenv("CF_TEST_LLM_TOKEN", "sk-test-0123456789abcdef")
    payload = out(proposal(photos, 13, rationale="debug: sk-test-0123456789abcdef"))
    runner = make(emit(tmp_path, payload), env_allow=["CF_TEST_LLM_TOKEN"], max_attempts=1)
    job_id = runner.enqueue("k", [photos[0].id])
    report = runner.run_next()
    assert report.outcome == "failed" and "carries the value of CF_TEST_LLM_TOKEN" in report.reason
    assert "0123456789abcdef" not in str(report.reason) and runner.get_job(job_id).output is None
