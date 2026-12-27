"""NEXT 3c: run the Postiz PolicyClient against a disposable factory policy server.

From the content-factory root, with the factory's test dependencies and
the Postiz fork's locked dependencies already installed:

    .venv/bin/python -B scripts/check_postiz_policy.py /path/to/postiz-cf

The path defaults to the sibling postiz-cf checkout.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

FACTORY = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(FACTORY / "src"), str(FACTORY / "tests")]
os.environ.setdefault("CF_PLATFORM_PLACES", str(FACTORY / "examples/platform/places.json"))  # a stand needs no installation

import uvicorn

from content_factory.api.policy import create_app
from content_factory.config import Tenant, load_tenant
from content_factory.storage import Store
from guardkit import KEYS, LEASE_S, ORG_KEY, OTHER_KEY, OTHER_ORG, SECRET, World, build_world, rows, second_tenant

JEST_PROJECT = Path("libraries/nestjs-libraries/src/factory")
SPEC = "factory-policy.live.test.ts"
SHABBAT = datetime(2026, 11, 7, 12, tzinfo=timezone.utc)
STEP_ID = "fixture-container-101"
RELEASE_ID = "fixture-publication-202"
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


def serve(listener: socket.socket, directory: Path, tenants: list[Tenant], before: datetime) -> None:
    advance = directory / "shabbat"
    app = create_app(
        db_path=directory / "factory.sqlite3", tenants=tenants, secret=SECRET,
        keys=KEYS, lease_seconds=LEASE_S,
        clock=lambda: SHABBAT if advance.exists() else before,
        # The app's default transport clock stays on real UTC.
    )
    uvicorn.Server(uvicorn.Config(app, proxy_headers=False, timeout_graceful_shutdown=3)).run(sockets=[listener])


def wait_for_uvicorn(server: multiprocessing.Process, address: tuple[str, int]) -> None:
    deadline = time.monotonic() + 15
    while server.is_alive() and time.monotonic() < deadline:
        try:
            with socket.create_connection(address, timeout=0.25):
                return
        except ConnectionRefusedError:
            time.sleep(0.05)
    raise RuntimeError(f"uvicorn did not start on loopback (exit code {server.exitcode})")


def verify_journal(world: World) -> None:
    attempts = rows(world.store, "SELECT attempt_id,state,report FROM guard_attempt")
    if len(attempts) != 1 or attempts[0]["state"] != "published" or not attempts[0]["report"]:
        raise AssertionError("expected one published attempt with a recorded report")
    attempt = attempts[0]
    steps = rows(world.store, "SELECT seq,verdict,outcome,ids FROM guard_step WHERE attempt_id=?", attempt["attempt_id"])
    if len(steps) != 1 or (steps[0]["seq"], steps[0]["verdict"], steps[0]["outcome"]) != (1, "allow", "ok"):
        raise AssertionError(f"expected one allowed and reported step, got {steps!r}")
    if json.loads(steps[0]["ids"] or "null") != [STEP_ID]:
        raise AssertionError(f"step IDs were not persisted: {steps[0]['ids']!r}")
    [delivery] = world.store.deliveries(world.tenant.slug, world.slot.id)
    parts = {(part.kind, part.external_id) for part in world.store.parts(world.tenant.slug, delivery.id)}
    if parts != {("post", RELEASE_ID), ("step", STEP_ID)}:
        raise AssertionError(f"unexpected delivery parts: {parts!r}")
    events = world.events()
    if ([event["verdict"] for event in events] != ["deny", "allow", "allow", "deny", "deny", "deny"]
            or events[0]["reasons"] != ["org_key_mismatch"]
            or events[0]["postiz_org_id"] != OTHER_ORG
            or any("shabbat_window" not in event["reasons"] for event in events[-3:])):
        raise AssertionError(f"unexpected policy journal: {events!r}")
    audit_columns = ("path", "postiz_org_id", "tenant_slug", "step", "slot_id")
    actual_audit = [tuple(event[column] for column in audit_columns) for event in events[-2:]]
    if actual_audit != [
        ("agent", world.tenant.postiz_org_id, world.tenant.slug, "unknown", None),
        ("unknown", "platform", None, "unknown", None),
    ]:
        raise AssertionError(f"unexpected automation journal: {actual_audit!r}")
    if len(rows(world.store, "SELECT nonce FROM policy_nonce")) != 9:
        raise AssertionError("expected nonces only for the nine authenticated requests")
    print("SQLite verified: published attempt, step and release IDs, organization and Shabbat denials, nine nonces")


def run(postiz: Path, directory: Path, node: str, jest: Path) -> None:
    tenant = load_tenant(FACTORY / "examples/tenants/demo/tenant.yaml")
    tenant.schedule.blackout = []
    tenant.schedule.min_gap_minutes = 0
    tenant.approval.mode = "auto"
    tenant.approval.require_for_kinds = []

    with Store(directory / "factory.sqlite3") as store:
        store.migrate()
        world = build_world(store, tenant, directory)
        other = second_tenant(store, tenant)
        reserve = world.reserve_body(text=world.slot.caption)
        fixture = directory / "fixture.json"

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            address = listener.getsockname()
            fixture.write_text(json.dumps({
                "port": address[1],
                "platformSecret": SECRET,
                "orgKey": ORG_KEY,
                "otherOrg": OTHER_ORG,
                "otherOrgKey": OTHER_KEY,
                "reserve": reserve,
                "stepId": STEP_ID,
                "releaseId": RELEASE_ID,
                "advanceClockFile": str(directory / "shabbat"),
            }), encoding="utf-8")
            server = multiprocessing.get_context("spawn").Process(
                target=serve, args=(listener, directory, [tenant, other], world.clock()),
            )
            try:
                server.start()
                listener.close()
                wait_for_uvicorn(server, address)
                subprocess.run(
                    [node, str(jest), "--config", str(JEST_PROJECT / "jest.config.ts"),
                     "--runInBand", "--cacheDirectory", str(directory / "jest-cache"),
                     f"--testMatch=**/{SPEC}", "--runTestsByPath", str(JEST_PROJECT / SPEC)],
                    cwd=postiz, check=True, timeout=90,
                    env={"CF_POLICY_LIVE_FIXTURE": str(fixture), "TMPDIR": str(directory)},
                )
                verify_journal(world)
            finally:
                previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)
                try:
                    if server.pid is not None:
                        if server.is_alive():
                            server.terminate()
                        server.join(timeout=5)
                        if server.is_alive():
                            server.kill()
                            server.join()
                    server.close()
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def interrupted(signum: int, _frame: object) -> None:
    for stop_signal in STOP_SIGNALS:
        signal.signal(stop_signal, signal.SIG_IGN)
    raise SystemExit(128 + signum)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("postiz", type=Path, nargs="?", default=FACTORY.parent / "postiz-cf")
    postiz = parser.parse_args().postiz.resolve()
    node = shutil.which("node")
    jest = postiz / "node_modules/jest/bin/jest.js"
    if node is None or not jest.is_file():
        parser.exit(1, f"Node and a local Postiz Jest install are required (expected {jest}).\n")
    for stop_signal in STOP_SIGNALS:
        signal.signal(stop_signal, interrupted)
    with TemporaryDirectory(prefix="postiz-policy-") as workdir:
        run(postiz, Path(workdir), node, jest)


if __name__ == "__main__":
    main()
