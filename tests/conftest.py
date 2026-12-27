from datetime import datetime, timezone
import json
from pathlib import Path

import httpx
import pytest

from content_factory.config import load_tenant
from content_factory.models import Asset, Delivery, Slot
from content_factory.storage import Store


def pytest_addoption(parser):
    parser.addoption("--yourhelp-legacy-input", metavar="DIR",
                     help="run the offline handoff profile on five SHA-256-pinned YourHelp source copies")


class PlacesFile:
    """The places file of an installation (docs/shabbat.md), as an operator keeps it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.write(("kyiv", 50.4501, 30.5234, "Europe/Kyiv"))

    def write(self, *places) -> None:
        self.write_doc({"schema": 1, "places": [dict(zip(("name", "lat", "lon", "tz"), place)) for place in places]})

    def write_doc(self, doc) -> None:
        self.path.write_text(json.dumps(doc), encoding="utf-8")


@pytest.fixture(scope="session", autouse=True)
def platform_baseline(tmp_path_factory):
    """The platform baseline of every test is Kyiv, from a file of this run: the file of the host is never read."""
    places = PlacesFile(tmp_path_factory.mktemp("platform") / "places.json")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("CF_PLATFORM_PLACES", str(places.path))
        yield


@pytest.fixture
def places_file(tmp_path, monkeypatch):
    """The same baseline in a file of this one test, which may rewrite, break or delete it."""
    places = PlacesFile(tmp_path / "places.json")
    monkeypatch.setenv("CF_PLATFORM_PLACES", str(places.path))
    return places


@pytest.fixture(autouse=True)
def offline_http(respx_mock):
    # respx rejects every unregistered HTTP request, even in tests that forgot to opt in.
    yield respx_mock


@pytest.fixture
def tenant():
    config = load_tenant(Path(__file__).parents[1] / "examples/tenants/demo/tenant.yaml")
    config.schedule.blackout = []
    config.schedule.min_gap_minutes = 0
    config.approval.mode = "auto"
    config.approval.require_for_kinds = []
    return config


@pytest.fixture
def now():
    return datetime(2026, 10, 25, 10, tzinfo=timezone.utc)


@pytest.fixture
def slot(tenant, now):
    return Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id], caption="Hello")


@pytest.fixture
def delivery(slot):
    return Delivery(tenant_slug=slot.tenant_slug, slot_id=slot.id, channel_id=slot.channel_ids[0], delivery_key="test-key")


@pytest.fixture
def approver():
    return "tg:1001"


@pytest.fixture
def store(tmp_path, tenant, approver):
    with Store(tmp_path / "factory.sqlite3") as db:
        db.migrate()
        db.register(tenant)
        db.add_approver(tenant.slug, approver)
        yield db


@pytest.fixture
def photo(tenant):
    return Asset(tenant_slug=tenant.slug, source="https://media.test/photo.jpg", kind="photo")


@pytest.fixture
def video(tenant):
    return Asset(tenant_slug=tenant.slug, source="https://media.test/video.mp4", kind="video", width=1080, height=1920, duration=12)


@pytest.fixture
def client():
    with httpx.Client(timeout=1, trust_env=False) as client:
        yield client
