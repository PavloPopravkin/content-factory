"""Offline curator of the `kolos` example tenant (PLAN-p10-clean-install section 2, block C3a).

The curator is `examples/tenants/kolos/offline_curator.py`, staged by the new `CuratorConfig.input_files` and run by
the real runner, in the real bwrap jail where bubblewrap is available. The tenant directory is a minimal one built
under tmp_path (the example's tenant.yaml, claims.yaml and facts.json belong to another block); only the shipped
curator.yaml, curator.md and offline_curator.py are copied from the example.
"""
import ast
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sys
from zoneinfo import ZoneInfo

import pytest

from content_factory.curator.compose import compose
from content_factory.curator.runner import (CuratorConfigError, CuratorRunner, load_curator_config, parse_output,
                                            slot_id_for)
from content_factory.facts import load_facts_policy
from content_factory.models import Asset, Kind, TenantKind
from content_factory.storage import Store
from test_curator_runner import ROOT, WED, Clock, needs_bwrap

EXAMPLE = ROOT / "examples/tenants/kolos"
KYIV = ZoneInfo("Europe/Kyiv")
SYSTEM_PYTHON = Path("/usr/bin/python3")

FACTS = {
    "schemaVersion": 1,
    "approvedAtUtc": "2026-11-01T09:00:00Z",
    "approvedBy": {"name": "Test Owner"},
    "contact": {"hours": "07:00-20:00", "address": "Kyiv, Test Street"},
    "prohibitedPublicClaims": [],
    "visualRules": {},
}
CLAIMS = """\
schema_version: 1
tenant: kolos
facts_schema_version: 1
prose_words: []
claims:
  hours:
    texts: ["Працюємо щодня {hours}"]
    slots: {hours: contact.hours}
"""
CLAIMS_WITHOUT_HOURS = """\
schema_version: 1
tenant: kolos
facts_schema_version: 1
prose_words: []
claims:
  address:
    texts: ["Ми на {address}"]
    slots: {address: contact.address}
"""

needs_system_python = pytest.mark.skipif(not SYSTEM_PYTHON.exists(), reason=f"{SYSTEM_PYTHON} is not installed")
# True = the shipped curator.yaml as it is (bwrap, /usr/bin/python3); False = the same script without a jail.
JAILS = [pytest.param(True, marks=[needs_bwrap, needs_system_python], id="bwrap"), pytest.param(False, id="no-jail")]


@dataclass
class World:
    tenant_dir: Path
    store: Store
    policy: object
    runner: CuratorRunner
    assets: dict[str, Asset]

    def enqueue(self, key: str, *names: str) -> str:
        return self.runner.enqueue(key, [self.assets[n].id for n in names])


@pytest.fixture
def make_world(tmp_path, tenant):
    stack = ExitStack()

    def build(name="a", *, jail=False, claims=CLAIMS, config_update=None, input_files=None, prepare=None) -> World:
        root = tmp_path / name
        tenant_dir = root / "kolos"
        (tenant_dir / "data").mkdir(parents=True)
        for file in ("curator.yaml", "curator.md", "offline_curator.py"):
            shutil.copyfile(EXAMPLE / file, tenant_dir / file)
        (tenant_dir / "policy.md").write_text("# Kolos (test policy)\n")
        (tenant_dir / "data" / "menu.txt").write_text("bagels\n")
        (tenant_dir / "claims.yaml").write_text(claims)
        (tenant_dir / "facts.json").write_text(json.dumps(FACTS))
        if prepare is not None:
            prepare(root, tenant_dir)
        policy = load_facts_policy(tenant_dir / "claims.yaml", tenant_dir / "facts.json", tenant_slug="kolos")
        channel = tenant.channels[0].model_copy(update={
            "id": "cft-telegram", "capabilities": ["post"], "external_id": "kolos-channel",
            "secret_ref": "KOLOS_TELEGRAM_TOKEN"})
        schedule = tenant.schedule.model_copy(update={
            "hours": ("08:00", "21:00"), "min_gap_minutes": 120,
            "daily_caps": {**tenant.schedule.daily_caps, Kind.POST: 1}})
        kolos = tenant.model_copy(update={
            "slug": "kolos", "name": "Pekarnia Kolos", "kind": TenantKind.COMMERCE, "channels": [channel],
            "schedule": schedule, "facts_ref": "facts.json", "facts_version": policy.version})
        store = stack.enter_context(Store(root / "factory.sqlite3"))
        store.migrate()
        store.register(kolos)
        config = load_curator_config(tenant_dir)
        update = dict(config_update or {})
        if not jail:
            update = {"sandbox": "none", "command": [sys.executable, "-I", "{input_dir}/offline_curator.py"], **update}
        if input_files is not None:
            update["input_files"] = input_files
        config = config.model_copy(update=update)
        assets = {}
        (root / "lib").mkdir()
        for asset_id, kind in (("a1-video", "video"), ("b1-photo", "photo"), ("b2-photo", "photo"),
                               ("b3-photo", "photo")):
            file = root / "lib" / f"{asset_id}.{'mp4' if kind == 'video' else 'jpg'}"
            file.write_bytes(asset_id.encode() * 20)
            assets[asset_id] = Asset(id=asset_id, tenant_slug="kolos", source=str(file), kind=kind)
            store.add_asset(assets[asset_id])
        runner = CuratorRunner(store, kolos, config, clock=Clock(WED), workdir_root=root / "work",
                               tenant_dir=tenant_dir, facts=policy)
        return World(tenant_dir, store, policy, runner, assets)

    yield build
    stack.close()


# --- the shipped files ---------------------------------------------------------------------------------------------


def test_the_shipped_config_runs_the_staged_script_in_the_jail_without_a_login():
    config = load_curator_config(EXAMPLE)
    assert config.sandbox == "bwrap" and config.input_files == ["offline_curator.py"]
    assert config.command == ["/usr/bin/python3", "-I", "{input_dir}/offline_curator.py"]
    assert config.prompt_file == "curator.md" and (EXAMPLE / "curator.md").is_file()
    assert config.env_allow == [] and config.sandbox_ro_paths == []  # no key and nothing extra visible in the jail


def test_the_offline_curator_uses_only_the_standard_library_and_never_the_network():
    tree = ast.parse((EXAMPLE / "offline_curator.py").read_text(encoding="utf-8"))
    imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                for alias in node.names}
    imported |= {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imported <= set(sys.stdlib_module_names), imported
    assert not imported & {"socket", "ssl", "urllib", "http", "subprocess", "ftplib", "smtplib", "asyncio"}


def test_input_files_default_to_nothing():
    from content_factory.curator.runner import CuratorConfig
    assert CuratorConfig(command=["x"]).input_files == []


# --- staging -------------------------------------------------------------------------------------------------------


def test_input_files_are_staged_read_only_next_to_the_prompt_and_nothing_else_of_the_tenant(make_world, tmp_path):
    prompt = (EXAMPLE / "curator.md").read_text()
    script = (EXAMPLE / "offline_curator.py").read_bytes()
    checker = tmp_path / "checker.py"
    checker.write_text(f"""
import os, stat, sys
from pathlib import Path
inp = Path(os.environ["CF_INPUT_DIR"])
mode = lambda p: stat.S_IMODE(p.stat().st_mode)
assert (inp / "prompt.md").read_text() == {prompt!r}
assert (inp / "offline_curator.py").read_bytes() == {script!r}
assert (inp / "data" / "menu.txt").read_text() == "bagels\\n"
assert mode(inp / "offline_curator.py") == mode(inp / "data" / "menu.txt") == mode(inp / "prompt.md") == 0o400
assert mode(inp / "data") == mode(inp) == 0o500
assert not os.access(inp / "data" / "menu.txt", os.W_OK) or os.geteuid() == 0
names = sorted(p.name for p in inp.iterdir())
assert names == ["assets", "contract.json", "data", "input.json", "offline_curator.py", "policy.md", "previews",
                 "prompt.md"], names  # tenant.yaml, facts.json, claims.yaml, curator.yaml stay out
sys.stdout.write('{{"version":2,"slots":[]}}')
""")
    world = make_world(config_update={"command": [sys.executable, "-I", str(checker)]},
                       input_files=["offline_curator.py", "data/menu.txt"])
    world.enqueue("b1", "b1-photo")
    report = world.runner.run_next()
    assert report.outcome == "done" and report.slots == [], report.reason


def test_a_file_swapped_for_a_link_after_construction_fails_the_job_not_the_tenant(make_world, tmp_path):
    world = make_world(config_update={"max_attempts": 1})
    secret = tmp_path / "secret.py"
    secret.write_text("print('not the curator')\n")
    (world.tenant_dir / "offline_curator.py").unlink()
    (world.tenant_dir / "offline_curator.py").symlink_to(secret)
    world.enqueue("b1", "b1-photo")
    report = world.runner.run_next()
    assert report.outcome == "failed" and report.reason.startswith("failed: input: offline_curator.py"), report.reason
    assert world.store.slots("kolos") == []


# --- a bad input_files entry fails at construction -----------------------------------------------------------------


def _outside(root: Path) -> Path:
    path = root / "outside.txt"
    path.write_text("not for the curator")
    return path


def _link(name, target):
    def prepare(root: Path, tenant_dir: Path):
        (root / "elsewhere").mkdir()
        (root / "elsewhere" / "outside.txt").write_text("not for the curator")
        (tenant_dir / name).symlink_to(target(root))
    return prepare


def _files(root: Path, tenant_dir: Path):
    _outside(root)
    (tenant_dir / "assets").mkdir()
    (tenant_dir / "assets" / "x.py").write_text("x = 1\n")
    (tenant_dir / "big.bin").write_bytes(b"0" * (1024 * 1024 + 1))
    for n in range(21):
        (tenant_dir / f"f{n}.txt").write_text("x")


BAD = {
    "parent escape": (["../outside.txt"], "relative path"),
    "dotdot that comes back inside": (["data/../offline_curator.py"], "relative path"),
    "absolute path": (["/etc/hostname"], "relative path"),
    "dot segment": (["./offline_curator.py"], "relative path"),
    "empty part": (["data//menu.txt"], "relative path"),
    "empty name": ([""], "relative path"),
    "backslash": (["data\\menu.txt"], "relative path"),
    "missing file": (["nope.py"], "must be a file inside the tenant directory"),
    "directory": (["data"], "must be a file inside the tenant directory"),
    "reserved input.json": (["input.json"], "stages itself"),
    "reserved policy.md": (["policy.md"], "stages itself"),
    "reserved prompt.md": (["prompt.md"], "stages itself"),
    "reserved assets dir": (["assets/x.py"], "stages itself"),
    "under reserved input.json": (["input.json/menu.txt"], "stages itself"),
    "twice": (["offline_curator.py", "offline_curator.py"], "twice"),
    "too big": (["big.bin"], "at most"),
    "too many": ([f"f{n}.txt" for n in range(21)], "at most 20"),
}


@pytest.mark.parametrize("entries, message", BAD.values(), ids=BAD.keys())
def test_a_bad_input_files_entry_fails_construction(make_world, entries, message):
    with pytest.raises(CuratorConfigError, match=message):
        make_world(input_files=entries, prepare=_files)


@pytest.mark.parametrize("entry, target", [
    ("link.py", lambda root: root / "elsewhere" / "outside.txt"),
    ("linkdir/outside.txt", lambda root: root / "elsewhere"),
], ids=["symlink to a file outside", "symlinked directory outside"])
def test_a_link_out_of_the_tenant_directory_fails_construction(make_world, entry, target):
    with pytest.raises(CuratorConfigError, match="must be a file inside the tenant directory"):
        make_world(input_files=[entry], prepare=_link(entry.split("/")[0], target))


def test_a_ukrainian_tenant_without_a_closed_word_list_does_not_start(make_world):
    with pytest.raises(CuratorConfigError, match="needs prose_words"):
        make_world(claims=CLAIMS.replace("prose_words: []\n", ""))


def test_input_files_need_the_tenant_directory(make_world):
    world = make_world()
    config = world.runner.config.model_copy(update={"input_files": ["offline_curator.py"], "prompt_file": None})
    with pytest.raises(CuratorConfigError, match="needs tenant_dir"):
        CuratorRunner(world.store, world.runner.tenant, config, clock=Clock(WED), facts=world.policy)


# --- the offline curator through the runner ------------------------------------------------------------------------


@pytest.mark.parametrize("jail", JAILS)
def test_the_offline_curator_makes_one_valid_slot(make_world, jail):
    world = make_world(jail=jail)
    assert (world.runner._jail is not None) == jail
    job_id = world.enqueue("b1", "a1-video", "b1-photo", "b2-photo")
    report = world.runner.run_next()
    assert report.outcome == "done" and not report.rejected, report
    assert report.slots == [slot_id_for("kolos", "b1", 0)]

    output = world.runner.get_job(job_id).output
    assert parse_output(json.dumps(output).encode(), max_bytes=10_000) == output  # contract v2, strictly
    proposal, = output["slots"]
    assert proposal["kind"] == "post" and proposal["channels"] == ["cft-telegram"]
    assert proposal["media"] == ["b1-photo"]  # the first photo: the video before it is not a photo
    assert proposal["caption"] == "\U0001F956 {{claim:hours}}" and proposal["claims"] == ["hours"]
    assert "visual" not in proposal and 0 < len(proposal["rationale"]) <= 500
    assert compose(proposal["caption"], proposal["claims"], world.policy).ok  # the FactClaim judge

    slot = world.store.get_slot("kolos", report.slots[0])
    assert slot.caption == "\U0001F956 Працюємо щодня 07:00-20:00"  # the words come from claims.yaml and facts.json
    assert world.policy.check_text(slot.caption).ok
    assert slot.media_ids == ["b1-photo"] and slot.channel_ids == ["cft-telegram"]
    local = slot.at.astimezone(KYIV)
    assert local == datetime(2026, 11, 12, 10, 0, tzinfo=KYIV)  # the day after the fake "now", 10:00 Kyiv
    assert local.utcoffset().total_seconds() == 2 * 3600 and proposal["at"] == "2026-11-12T10:00:00+02:00"


@pytest.mark.parametrize("jail", JAILS)
def test_the_same_input_gives_the_same_output(make_world, jail):
    outputs = []
    for name in ("first", "second"):  # two separate databases, directories and processes; same batch, same clock
        world = make_world(name, jail=jail)
        job_id = world.enqueue("b1", "a1-video", "b1-photo", "b2-photo")
        assert world.runner.run_next().outcome == "done"
        outputs.append(world.runner.get_job(job_id).output)
    assert outputs[0] == outputs[1]
    assert json.dumps(outputs[0], sort_keys=True) == json.dumps(outputs[1], sort_keys=True)


@pytest.mark.parametrize("jail", JAILS)
def test_the_next_batch_plans_around_the_slot_already_in_the_plan(make_world, jail):
    world = make_world(jail=jail)
    world.enqueue("b1", "b1-photo")
    world.runner.clock.now += timedelta(minutes=1)  # the queue is first-in first-out by enqueue time
    world.enqueue("b2", "b2-photo", "b3-photo")
    assert [world.runner.run_next().outcome for _ in range(2)] == ["done", "done"]
    first, second = sorted(world.store.slots("kolos"), key=lambda s: s.at)
    assert first.media_ids == ["b1-photo"] and second.media_ids == ["b2-photo"]
    days = [s.at.astimezone(KYIV) for s in (first, second)]
    assert days[0].date() < days[1].date()  # one post a day in this tenant's caps
    assert all(day.weekday() not in (4, 5) and day.hour == 10 for day in days)  # no Friday, no Saturday


@pytest.mark.parametrize("jail", JAILS)
def test_a_batch_without_a_photo_makes_no_slot_and_is_not_a_failure(make_world, jail):
    world = make_world(jail=jail)
    job_id = world.enqueue("b1", "a1-video")
    report = world.runner.run_next()
    assert report.outcome == "done" and report.slots == [] and report.rejected == []
    assert world.runner.get_job(job_id).output == {"version": 2, "slots": []}


@pytest.mark.parametrize("jail", JAILS)
def test_a_tenant_without_the_hours_claim_fails_loudly(make_world, jail):
    world = make_world(jail=jail, claims=CLAIMS_WITHOUT_HOURS, config_update={"max_attempts": 1})
    world.enqueue("b1", "b1-photo")
    report = world.runner.run_next()
    assert report.outcome == "failed", report
    assert "curator exited with code 2" in report.reason and "no active `hours` claim" in report.reason
    assert world.store.slots("kolos") == []


def test_the_shipped_kolos_catalogue_admits_the_offline_caption():
    # The example tenant's own claims.yaml and facts.json (block C3b), not the fixture above: the caption the offline
    # curator prints must pass the FactClaim judge of the files a clean install ships.
    policy = load_facts_policy(EXAMPLE / "claims.yaml", EXAMPLE / "facts.json", tenant_slug="kolos")
    composed = compose("\U0001F956 {{claim:hours}}", ["hours"], policy)
    assert composed.ok, composed.reasons
    assert composed.text == "\U0001F956 Години роботи: неділя-п’ятниця, 08:00-14:00."
    assert policy.check_text(composed.text).ok
