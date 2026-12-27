from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import NAMESPACE_URL, uuid5

import pytest
from typer.testing import CliRunner

from content_factory.cli import app
from content_factory.library.catalog import (SAME_AS, available_assets, ensure_digest, ensure_digests,
                                             published_asset_ids, stats)
from content_factory.library.history import import_history
from content_factory.library.import_manifest import import_manifest
from content_factory.models import Asset, AssetOrigin, ChannelContent, Part, Result, Slot, State
from content_factory.storage import Store

ASSET_DATE = 1696338854687


def write_manifest(tmp_path: Path) -> tuple[Path, list[dict]]:
    originals = tmp_path / "originals"
    originals.mkdir()
    entries = []
    for index, (extension, uti) in enumerate([
        ("JPG", "public.jpeg"), ("heic", "public.heic"), ("png", "public.png"),
        ("mov", "com.apple.quicktime-movie"), ("mp4", "public.mpeg-4"),
    ]):
        file = originals / f"IMG_{index}.{extension}"
        content = f"tiny original {index}".encode()
        file.write_bytes(content)
        entries.append({"asset": f"guid-{index}", "master": f"master-{index}", "file": file.name,
                        "type": uti, "assetDate": ASSET_DATE, "w": 2268, "h": 4032,
                        "size": len(content), "path": str(file)})
    path = tmp_path / "manifest.json"
    write_json(path, entries)
    return path, entries


def write_json(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data))
    return path


def history_post(external_id: str, media: list[dict] | None = None, **fields: object) -> dict:
    return {"platform": "fb", "external_id": external_id, "permalink": f"https://social.test/{external_id}",
            "published_at": "2026-10-25T10:00:00Z", "media": media or [], **fields}


def write_history(tmp_path: Path, posts: list[dict], tenant: str = "demo") -> Path:
    return write_json(tmp_path / "history.json", {"format": "cf-history/1", "tenant": tenant, "posts": posts})


def fail_hash(*args: object, **kwargs: object) -> None:
    raise AssertionError("hashing was not expected")


def test_import_preserves_originals_and_metadata_without_hashing(store, tenant, tmp_path, monkeypatch):
    path, entries = write_manifest(tmp_path)
    before = sorted((tmp_path / "originals").iterdir())
    monkeypatch.setattr(Store, "pin_asset", fail_hash)
    monkeypatch.setattr(hashlib, "file_digest", fail_hash)
    report = import_manifest(store, tenant.slug, path)
    assert (report.added, report.existing, report.problems) == (5, 0, [])
    assets = store.assets(tenant.slug)
    assert [a.kind for a in assets] == ["photo", "photo", "photo", "video", "video"]
    assert sorted((tmp_path / "originals").iterdir()) == before
    for asset, entry in zip(assets, entries, strict=True):
        assert asset.source == entry["path"]
        assert asset.sha256 is None
        assert asset.origin == AssetOrigin.IMPORT
        assert asset.size == entry["size"]
        assert (asset.width, asset.height) == (2268, 4032)
        assert asset.captured_at == datetime.fromtimestamp(ASSET_DATE / 1000, tz=timezone.utc)
        assert asset.captured_at.utcoffset().total_seconds() == 0
        assert asset.meta == {"manifest": {"path": str(path.resolve()), **{
            key: entry[key] for key in ("asset", "master", "file", "type")}}}
    events = store.db.execute("SELECT details FROM event_log WHERE event='library_imported'").fetchall()
    assert len(events) == 1
    assert json.loads(events[0][0]) == {"origin": "import", "manifest": str(path), "problems": 0, "count": 5}


def test_import_is_idempotent_preserves_digests_and_scopes_deterministic_ids(store, tenant, tmp_path):
    path, entries = write_manifest(tmp_path)
    import_manifest(store, tenant.slug, path)
    first = store.assets(tenant.slug)[0]
    cached = ensure_digest(store, tenant.slug, first.id)
    report = import_manifest(store, tenant.slug, path)
    assert (report.added, report.existing, report.problems) == (0, 5, [])
    assert len(store.assets(tenant.slug)) == 5
    assert store.get_asset(tenant.slug, first.id) == cached
    assert first.id == str(uuid5(NAMESPACE_URL, f"content-factory:demo:import:{entries[0]['asset']}"))
    other = tenant.model_copy(update={"slug": "other"})
    store.register(other)
    assert import_manifest(store, other.slug, path).added == 5
    assert {a.id for a in store.assets(tenant.slug)}.isdisjoint(a.id for a in store.assets(other.slug))
    assert store.assets(other.slug)[0].id == str(uuid5(NAMESPACE_URL, "content-factory:other:import:guid-0"))
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE event='library_imported'").fetchone()[0] == 2


def test_import_reports_bad_files_and_types_but_imports_valid_entries(store, tmp_path):
    path, entries = write_manifest(tmp_path)
    entries[0]["path"] = str(tmp_path / "missing.jpg")
    entries[1]["size"] += 1
    entries[2].update(type="unknown", file="unknown.bin")
    entries[3]["path"] = "relative.mov"
    write_json(path, entries)
    report = import_manifest(store, "demo", path)
    assert report.added == 1 and report.existing == 0
    assert len(report.problems) == 4
    for problem, expected in zip(report.problems, ["missing file", "size mismatch", "unknown type", "absolute"]):
        assert expected in problem
    assert store.assets("demo")[0].source == entries[4]["path"]


@pytest.mark.parametrize("extension,kind", [("JPEG", "photo"), ("HEIC", "photo"), ("PNG", "photo"),
                                           ("MOV", "video"), ("MP4", "video"), ("M4V", "video")])
def test_import_extension_fallback_and_zero_dimensions(store, tmp_path, extension, kind):
    path, entries = write_manifest(tmp_path)
    entry = entries[0]
    entry.update(type="unknown", file=f"IMG.{extension}", w=0, h=0, downloader_extra="ignored")
    write_json(path, [entry])
    assert import_manifest(store, "demo", path).added == 1
    asset = store.assets("demo")[0]
    assert (asset.kind, asset.width, asset.height) == (kind, None, None)


@pytest.mark.parametrize("bad", ["json", "object", "missing", "duplicate", "entry_type", "size_type",
                                "date_type", "bool_width", "negative_height", "timestamp_range"])
def test_invalid_manifest_inserts_nothing_and_names_file_and_entry(store, tmp_path, bad):
    path, entries = write_manifest(tmp_path)
    if bad == "json":
        path.write_text("[")
    elif bad == "object":
        write_json(path, {})
    else:
        if bad == "missing":
            del entries[1]["master"]
        elif bad == "duplicate":
            entries[1]["asset"] = entries[0]["asset"]
        elif bad == "entry_type":
            entries[1] = "invalid"
        elif bad == "size_type":
            entries[1]["size"] = "15"
        elif bad == "date_type":
            entries[1]["assetDate"] = "yesterday"
        elif bad == "bool_width":
            entries[1]["w"] = True
        elif bad == "negative_height":
            entries[1]["h"] = -1
        else:
            entries[1]["assetDate"] = 10 ** 100
        write_json(path, entries)
    with pytest.raises(ValueError) as error:
        import_manifest(store, "demo", path)
    assert str(path) in str(error.value)
    if bad not in ("json", "object"):
        assert "entry 1" in str(error.value)
    assert store.assets("demo") == []
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE event='library_imported'").fetchone()[0] == 0


def test_original_outside_the_manifest_directory_is_a_problem(store, tmp_path):
    path, entries = write_manifest(tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "secret.jpg").write_bytes(b"secret")
    (tmp_path / "originals" / "link.jpg").symlink_to(outside / "secret.jpg")
    entries[0].update(path=str(outside / "secret.jpg"), size=6)
    entries[1].update(path=str(tmp_path / "originals" / "link.jpg"), size=6)
    entries[2].update(path=str(tmp_path / "originals" / ".." / "elsewhere" / "secret.jpg"), size=6)
    path = write_json(tmp_path / "originals" / "manifest.json", entries)  # the real layout: manifest inside the tree
    report = import_manifest(store, "demo", path)
    assert report.added == 2
    assert len(report.problems) == 3 and all("outside the manifest directory" in p for p in report.problems)


def test_moved_original_is_reported_without_updating_existing_row(store, tmp_path):
    path, entries = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    original = store.assets("demo")[0]
    entries[0]["path"] = str(tmp_path / "moved.jpg")
    write_json(path, entries)
    report = import_manifest(store, "demo", path)
    assert (report.added, report.existing) == (0, 5)
    assert len(report.problems) == 1 and "moved original" in report.problems[0]
    assert store.get_asset("demo", original.id) == original


def test_digest_persists_reuses_cache_and_recomputes_on_changed_stat(store, tmp_path, monkeypatch):
    path, _ = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    asset = store.assets("demo")[0]
    original_meta = deepcopy(asset.meta)
    file = Path(asset.source)
    result = ensure_digest(store, "demo", asset.id)
    assert result.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
    assert result.size == file.stat().st_size
    assert result.meta == {**original_meta, "digest_stat": {"size": file.stat().st_size,
                                                           "mtime_ns": file.stat().st_mtime_ns}}
    with Store(store.path) as other:
        assert other.get_asset("demo", asset.id) == result
    with monkeypatch.context() as patch:
        patch.setattr(hashlib, "file_digest", fail_hash)
        patch.setattr(store, "update_asset", fail_hash)
        assert ensure_digest(store, "demo", asset.id) == result
    old_stat = file.stat()
    file.write_bytes(b"x" * old_stat.st_size)
    os.utime(file, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
    changed = ensure_digest(store, "demo", asset.id)
    assert changed.sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
    assert changed.sha256 != result.sha256 and changed.size == file.stat().st_size
    with Store(store.path) as other:
        assert other.get_asset("demo", asset.id) == changed
    store.add_asset(Asset(id="remote", tenant_slug="demo", source="http://media.test/a.jpg", kind="photo"))
    with pytest.raises(ValueError, match="remote asset has no local file to digest"):
        ensure_digest(store, "demo", "remote")


def test_digest_rejects_unvalidated_cache_and_propagates_missing_file(store, tmp_path):
    path, _ = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    asset = store.assets("demo")[0]
    asset.sha256 = "a" * 64
    store.update_asset(asset)
    assert ensure_digest(store, "demo", asset.id).sha256 != asset.sha256
    asset.source = str(tmp_path / "missing")
    store.update_asset(asset)
    with pytest.raises(OSError):
        ensure_digest(store, "demo", asset.id)


@pytest.mark.parametrize("channel_only", [False, True])
def test_digest_keeps_approved_bytes_and_continues_with_other_files(store, slot, approver, tmp_path, channel_only):
    photo = local_file(tmp_path, "one.jpg", b"approved")
    first, other = register_files(store, "demo", [photo, local_file(tmp_path, "two.jpg", b"other")])
    if channel_only:
        slot.channel_content = {slot.channel_ids[0]: ChannelContent(media_ids=[first.id])}
    else:
        slot.media_ids = [first.id]
    store.add_slot(slot)
    store.approve("demo", slot.id, actor=approver, via="cli")
    pinned = store.get_asset("demo", first.id)
    photo.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="pinned"):
        ensure_digest(store, "demo", first.id)
    report = ensure_digests(store, "demo")
    assert report.digested == 1 and len(report.problems) == 1 and first.id in report.problems[0]
    assert store.get_asset("demo", first.id) == pinned
    assert store.get_asset("demo", other.id).sha256 == hashlib.sha256(b"other").hexdigest()


def test_digest_refuses_a_file_replaced_while_hashing(store, tmp_path, monkeypatch):
    photo = local_file(tmp_path, "one.jpg", b"original")
    asset, = register_files(store, "demo", [photo])
    digest = hashlib.file_digest

    def replace_during_hash(file, name):
        result = digest(file, name)
        photo.write_bytes(b"replacement")
        return result

    monkeypatch.setattr(hashlib, "file_digest", replace_during_hash)
    with pytest.raises(ValueError, match="while hashing"):
        ensure_digest(store, "demo", asset.id)
    assert store.get_asset("demo", asset.id).sha256 is None


@pytest.mark.parametrize("end", ["cancelled", "missed", "published"])
def test_finished_slot_does_not_block_a_replaced_file(store, tenant, now, tmp_path, end):
    photo = local_file(tmp_path, "one.jpg", b"first")
    asset, = register_files(store, tenant.slug, [photo])
    ensure_digest(store, tenant.slug, asset.id)
    slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id], media_ids=[asset.id])
    store.add_slot(slot)
    if end == "published":
        store.checkpoint(store.begin_delivery(slot, slot.channel_ids[0], at=now), Result(state=State.PUBLISHED))
    else:
        store.db.execute(f"UPDATE slot SET {end}=1 WHERE id=?", (slot.id,))
        store.db.commit()
    photo.write_bytes(b"replacement")
    assert ensure_digest(store, tenant.slug, asset.id).sha256 == hashlib.sha256(b"replacement").hexdigest()


def test_digest_cannot_overwrite_approval_made_while_hashing(store, slot, approver, tmp_path, monkeypatch):
    photo = local_file(tmp_path, "one.jpg", b"original")
    asset, = register_files(store, "demo", [photo])
    slot.media_ids = [asset.id]
    store.add_slot(slot)
    digest = hashlib.file_digest

    def approve_during_hash(file, name):
        result = digest(file, name)
        monkeypatch.setattr(hashlib, "file_digest", digest)
        photo.write_bytes(b"approved")
        with Store(store.path) as other:
            other.approve("demo", slot.id, actor=approver, via="cli")
        return result

    monkeypatch.setattr(hashlib, "file_digest", approve_during_hash)
    with pytest.raises(ValueError, match="pinned"):
        ensure_digest(store, "demo", asset.id)
    assert store.get_asset("demo", asset.id).sha256 == hashlib.sha256(b"approved").hexdigest()


def test_stats_separates_history_counts_origins_and_rejects_unknown_tenants(store, tmp_path):
    assert stats(store, "demo").by_origin == {}
    path, entries = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    ensure_digest(store, "demo", store.assets("demo")[0].id)
    store.add_asset(Asset(tenant_slug="demo", source="https://media.test/cli.jpg", kind="photo"))
    history = write_history(tmp_path, [history_post("one", [{"kind": "photo", "sha256": "f" * 64, "size": 999}]),
                                       history_post("two", [{"kind": "video"}])])
    import_history(store, "demo", history)
    report = stats(store, "demo")
    assert (report.tenant, report.photos, report.videos) == ("demo", 4, 2)
    assert (report.history_photos, report.history_videos) == (1, 1)
    assert report.hashed == 1 and report.bytes == sum(e["size"] for e in entries)
    assert report.by_origin == {"import": 5, "history": 2, "unspecified": 1}
    with pytest.raises(ValueError, match="tenant 'nope' is not registered in this database"):
        stats(store, "nope")


def test_history_import_matches_media_preserves_metadata_and_is_idempotent(store, tmp_path, monkeypatch):
    path, _ = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    library = store.assets("demo")
    cached = ensure_digest(store, "demo", library[1].id)
    duplicates = [Asset(tenant_slug="demo", source=str(tmp_path / folder / "duplicate.jpg"), kind="photo")
                  for folder in ("one", "two")]
    store.add_assets("demo", duplicates, event="fixture")
    posts = [
        history_post("reel", [{"kind": "video", "url": "https://media.test/reel.mp4",
                               "library_file": Path(library[3].source).name,
                               "size": 12, "width": 1080, "height": 1920, "duration": 3.5}],
                     platform="ig", kind="reel", text="Past reel", published_at="2026-10-25T12:00:00+02:00"),
        history_post("carousel", [{"kind": "photo", "asset_id": library[0].id},
                                   {"kind": "photo", "sha256": cached.sha256}], kind="carousel"),
        history_post("ambiguous", [{"kind": "photo", "library_file": "duplicate.jpg", "sha256": cached.sha256}]),
        history_post("unknown", [{"kind": "photo", "asset_id": "nope", "library_file": Path(library[2].source).name,
                                 "sha256": cached.sha256}]),
        history_post("no-key", [{"kind": "photo"}]),
        history_post("text-only", text="No media here"),
    ]
    export_path = write_history(tmp_path, posts)
    monkeypatch.setattr(Store, "pin_asset", fail_hash)
    monkeypatch.setattr(hashlib, "file_digest", fail_hash)
    report = import_history(store, "demo", export_path)
    assert (report.posts, report.added, report.existing, report.matched, report.unmatched, report.text_only) == (
        6, 6, 0, 3, 3, 1)
    assert len(report.problems) == 2
    assert "ambiguous" in report.problems[0] and "unknown asset_id" in report.problems[1]
    history = [a for a in store.assets("demo") if a.origin == AssetOrigin.HISTORY]
    assert len(history) == 6
    reel = history[0]
    assert reel.id == str(uuid5(NAMESPACE_URL, "content-factory:demo:history:ig:reel:0"))
    assert reel.source == "https://media.test/reel.mp4" and reel.kind == "video"
    assert (reel.size, reel.width, reel.height, reel.duration) == (12, 1080, 1920, 3.5)
    assert reel.captured_at == datetime(2026, 10, 25, 10, tzinfo=timezone.utc)
    assert reel.meta == {"post": {"platform": "ig", "external_id": "reel", "permalink": posts[0]["permalink"],
                                  "kind": "reel", "text": "Past reel", "index": 0, "count": 1},
                         SAME_AS: library[3].id}
    assert history[1].source == posts[1]["permalink"]
    assert history[1].meta[SAME_AS] == library[0].id
    assert history[2].meta[SAME_AS] == library[1].id and history[2].sha256 == cached.sha256
    assert history[2].meta["post"]["index"] == 1 and history[2].meta["post"]["count"] == 2
    assert all(SAME_AS not in asset.meta for asset in history[3:])
    posts[0]["text"] = "Changed export must not update the row"
    write_history(tmp_path, posts)
    again = import_history(store, "demo", export_path)
    assert (again.posts, again.added, again.existing, again.matched, again.unmatched, again.text_only) == (
        6, 0, 6, 0, 3, 1)  # unlinked items stay visible on every run
    assert again.problems == report.problems  # unresolved references are reported again, never guessed
    assert [a for a in store.assets("demo") if a.origin == AssetOrigin.HISTORY] == history
    events = store.db.execute("SELECT details FROM event_log WHERE event='history_imported'").fetchall()
    assert len(events) == 1
    assert json.loads(events[0][0]) == {"origin": "history", "export": str(export_path), "count": 6}


def test_history_imported_before_the_library_is_linked_on_reimport(store, tmp_path):
    path, _ = write_manifest(tmp_path)
    export = write_history(tmp_path, [history_post("early", [{"kind": "photo", "library_file": "IMG_0.JPG"}]),
                                      history_post("never", [{"kind": "photo", "library_file": "gone.jpg"}])])
    first = import_history(store, "demo", export)
    assert (first.added, first.matched, first.unmatched) == (2, 0, 2)
    import_manifest(store, "demo", path)
    library = [a for a in store.assets("demo") if a.origin == AssetOrigin.IMPORT]
    assert published_asset_ids(store, "demo") == set()
    second = import_history(store, "demo", export)
    assert (second.added, second.existing, second.matched, second.unmatched) == (0, 2, 1, 1)
    assert len(second.problems) == 1 and "'gone.jpg' matches no library asset" in second.problems[0]
    history = [a for a in store.assets("demo") if a.origin == AssetOrigin.HISTORY]
    assert history[0].meta[SAME_AS] == library[0].id and SAME_AS not in history[1].meta
    assert published_asset_ids(store, "demo") == {library[0].id}
    assert library[0].id not in [a.id for a in available_assets(store, "demo")]
    third = import_history(store, "demo", export)
    assert (third.existing, third.matched, third.unmatched) == (2, 0, 1)
    assert [a for a in store.assets("demo") if a.origin == AssetOrigin.HISTORY] == history


@pytest.mark.parametrize("bad", ["tenant", "format", "duplicate", "naive", "unknown", "media_unknown",
                                "scheme", "permalink_scheme", "json", "digest", "width"])
def test_invalid_history_inserts_nothing_and_names_file(store, tmp_path, bad):
    data = {"format": "cf-history/1", "tenant": "demo", "posts": [
        history_post("valid", [{"kind": "photo"}]), history_post("invalid", [{"kind": "photo"}])
    ]}
    if bad == "tenant":
        data["tenant"] = "other"
    elif bad == "format":
        data["format"] = "cf-history/2"
    elif bad == "duplicate":
        data["posts"][1]["external_id"] = "valid"
    elif bad == "naive":
        data["posts"][1]["published_at"] = "2026-10-25T10:00:00"
    elif bad == "unknown":
        data["posts"][1]["unknown"] = True
    elif bad == "media_unknown":
        data["posts"][1]["media"][0]["unknown"] = True
    elif bad == "scheme":
        data["posts"][1]["media"][0]["url"] = "file:///local/file.jpg"
    elif bad == "permalink_scheme":
        data["posts"][1]["permalink"] = "ftp://social.test/post"
    elif bad == "digest":
        data["posts"][1]["media"][0]["sha256"] = "F" * 64
    elif bad == "width":
        data["posts"][1]["media"][0]["width"] = 0
    path = write_json(tmp_path / "bad-history.json", data)
    if bad == "json":
        path.write_text("{")
    with pytest.raises(ValueError) as error:
        import_history(store, "demo", path)
    assert str(path) in str(error.value)
    assert store.assets("demo") == []
    assert store.db.execute("SELECT COUNT(*) FROM event_log WHERE event='history_imported'").fetchone()[0] == 0


def test_history_without_a_link_is_kept_only_when_it_proves_a_library_frame(store, tmp_path):
    library = [Asset(tenant_slug="demo", source=f"https://media.test/{i}.jpg", kind="photo", sha256="a" * 64)
               for i in range(2)]
    store.add_assets("demo", library, event="fixture")
    posts = [history_post("story", [{"kind": "photo", "asset_id": library[0].id}], permalink=None, kind="story"),
             history_post("no-source", [{"kind": "photo", "asset_id": "nope"}], permalink=None),
             history_post("missing-name", [{"kind": "photo", "library_file": "missing.jpg", "sha256": "a" * 64}]),
             history_post("ambiguous-digest", [{"kind": "photo", "sha256": "a" * 64}]),
             history_post("missing-digest", [{"kind": "photo", "sha256": "b" * 64}])]
    report = import_history(store, "demo", write_history(tmp_path, posts))
    assert (report.added, report.matched, report.unmatched) == (4, 1, 3)
    assert len(report.problems) == 4
    assert "unknown asset_id" in report.problems[0] and "neither" in report.problems[1]
    assert "matches no library asset" in report.problems[2] and "ambiguous sha256" in report.problems[3]
    story = next(a for a in store.assets("demo") if a.meta.get("post", {}).get("external_id") == "story")
    assert story.source == "history:fb:story:0" and story.meta[SAME_AS] == library[0].id
    assert library[0].id in published_asset_ids(store, "demo")


def test_history_matching_is_tenant_scoped_and_history_is_not_a_candidate(store, tenant, tmp_path):
    other = tenant.model_copy(update={"slug": "other"})
    store.register(other)
    foreign = Asset(tenant_slug="other", source="https://media.test/foreign.jpg", kind="photo", sha256="a" * 64)
    previous = Asset(tenant_slug="demo", source="https://media.test/old.jpg", kind="photo", origin=AssetOrigin.HISTORY)
    store.add_assets("other", [foreign], event="fixture")
    store.add_assets("demo", [previous], event="fixture")
    posts = [history_post("foreign", [{"kind": "photo", "asset_id": foreign.id}]),
             history_post("previous", [{"kind": "photo", "asset_id": previous.id}]),
             history_post("foreign-digest", [{"kind": "photo", "sha256": foreign.sha256}])]
    report = import_history(store, "demo", write_history(tmp_path, posts))
    assert report.matched == 0 and report.unmatched == 3 and len(report.problems) == 2


def test_available_assets_excludes_history_and_public_deliveries_but_keeps_failed(store, tenant, now, tmp_path):
    path, _ = write_manifest(tmp_path)
    import_manifest(store, tenant.slug, path)
    library = store.assets(tenant.slug)
    import_history(store, tenant.slug, write_history(tmp_path, [
        history_post("past", [{"kind": "photo", "asset_id": library[0].id}])]))
    for asset, state in [(library[1], State.PUBLISHED), (library[2], State.FAILED)]:
        slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id],
                    media_ids=[asset.id])
        store.add_slot(slot)
        delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
        store.checkpoint(delivery, Result(state=state))
    assert published_asset_ids(store, tenant.slug) == {library[0].id, library[1].id}
    assert [a.id for a in available_assets(store, tenant.slug)] == [a.id for a in library[2:]]
    assert [a.id for a in available_assets(store, tenant.slug, "photo")] == [library[2].id]
    assert [a.id for a in available_assets(store, tenant.slug, "video")] == [a.id for a in library[3:]]


def test_available_assets_holds_pending_channels_without_calling_them_published(store, tenant, slot, now, tmp_path):
    tenant.channels.append(tenant.channels[0].model_copy(update={"id": "second"}))
    store.register(tenant)
    shared, own = register_files(store, tenant.slug, [local_file(tmp_path, "one.jpg", b"one"),
                                                     local_file(tmp_path, "two.jpg", b"two")])
    slot.channel_ids.append("second")
    slot.media_ids = [shared.id]
    slot.channel_content = {"second": ChannelContent(media_ids=[own.id])}
    store.add_slot(slot)
    assert available_assets(store, tenant.slug) == []
    assert published_asset_ids(store, tenant.slug) == set()
    store.checkpoint(store.begin_delivery(slot, "second", at=now), Result(state=State.FAILED))
    assert available_assets(store, tenant.slug) == [own]
    store.cancel(tenant.slug, slot.id)
    assert available_assets(store, tenant.slug) == [shared, own]


def test_available_assets_releases_a_deferred_frame_when_the_slot_is_missed(store, slot, photo, now):
    store.add_asset(photo)
    slot.media_ids = [photo.id]
    store.add_slot(slot)
    store.defer(store.begin_delivery(slot, slot.channel_ids[0], at=now), at=now, error="wait")
    assert published_asset_ids(store, "demo") == set()
    assert available_assets(store, "demo") == []
    store.miss(slot)
    assert available_assets(store, "demo") == [photo]


def test_available_assets_reserves_only_the_planned_frames_and_their_copies(store, slot, tmp_path):
    shared, own, copy = register_files(store, "demo", [
        local_file(tmp_path, "shared.jpg", b"one"), local_file(tmp_path, "own.jpg", b"two"),
        local_file(tmp_path, "copy.jpg", b"two")])
    ensure_digests(store, "demo")
    slot.media_ids = [shared.id]
    slot.channel_content = {slot.channel_ids[0]: ChannelContent(media_ids=[own.id])}
    store.add_slot(slot)
    assert [a.id for a in available_assets(store, "demo")] == [shared.id]
    assert not published_asset_ids(store, "demo")
    store.cancel("demo", slot.id)
    assert [a.id for a in available_assets(store, "demo")] == [shared.id, own.id, copy.id]


def test_importers_require_registered_tenants(store, tmp_path):
    path, _ = write_manifest(tmp_path)
    with pytest.raises(ValueError, match="not registered"):
        import_manifest(store, "nope", path)
    export = write_history(tmp_path, [history_post("past", [{"kind": "photo"}])], tenant="nope")
    with pytest.raises(ValueError, match="not registered"):
        import_history(store, "nope", export)
    assert store.db.execute("SELECT COUNT(*) FROM asset").fetchone()[0] == 0


def invoke(tmp_path: Path, *args: str):
    return CliRunner().invoke(app, ["--db", str(tmp_path / "cli.sqlite3"),
                                    "--tenants-root", str(tmp_path / "tenants"), *args])


def copy_demo(tmp_path: Path) -> None:
    shutil.copytree(Path(__file__).parents[1] / "examples/tenants/demo", tmp_path / "tenants/demo")


def test_library_cli_imports_manifest_history_and_prints_exact_stats(tmp_path):
    copy_demo(tmp_path)
    path, _ = write_manifest(tmp_path)
    result = invoke(tmp_path, "library", "import-manifest", str(path), "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert result.output == "imported tenant=demo added=5 existing=0 problems=0\n"
    result = invoke(tmp_path, "library", "stats", "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert result.output == ("demo library: 3 photos / 2 videos\n"
                             "  size: 0.00 GB, sha256 cached: 0/5\n"
                             "  history: 0 photos / 0 videos\n"
                             "  origin: import=5\n")
    export = write_history(tmp_path, [history_post("past", [{"kind": "photo", "library_file": "IMG_0.JPG"}])])
    result = invoke(tmp_path, "library", "import-history", str(export), "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert result.output == ("imported tenant=demo posts=1 added=1 existing=0 matched=1 "
                             "unmatched=0 text_only=0 problems=0\n")
    # Stats reads the database even when the tenant YAML is unavailable.
    (tmp_path / "tenants/demo/tenant.yaml").rename(tmp_path / "tenants/demo/tenant.saved")
    result = invoke(tmp_path, "library", "stats", "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert result.output == ("demo library: 3 photos / 2 videos\n"
                             "  size: 0.00 GB, sha256 cached: 0/5\n"
                             "  history: 1 photos / 0 videos\n"
                             "  origin: history=1, import=5\n")
    result = invoke(tmp_path, "library", "stats", "--tenant", "nope")
    assert result.exit_code == 1
    assert result.output == "Error: tenant 'nope' is not registered in this database\n"


def test_library_cli_empty_stats_and_invalid_inputs(tmp_path):
    copy_demo(tmp_path)
    manifest = write_json(tmp_path / "empty.json", [])
    assert invoke(tmp_path, "library", "import-manifest", str(manifest), "--tenant", "demo").exit_code == 0
    assert invoke(tmp_path, "library", "stats", "--tenant", "demo").output == (
        "demo library: 0 photos / 0 videos\n  size: 0.00 GB, sha256 cached: 0/0\n"
        "  history: 0 photos / 0 videos\n  origin: none\n")
    manifest.write_text("[")
    result = invoke(tmp_path, "library", "import-manifest", str(manifest), "--tenant", "demo")
    assert result.exit_code == 1 and f"Error: {manifest}" in result.output
    result = invoke(tmp_path, "library", "import-history", str(manifest), "--tenant", "demo")
    assert result.exit_code == 1 and f"Error: {manifest}" in result.output


@pytest.mark.parametrize("command", ["import-manifest", "import-history"])
def test_library_cli_limits_problem_output_to_ten(tmp_path, command):
    copy_demo(tmp_path)
    if command == "import-manifest":
        path, entries = write_manifest(tmp_path)
        bad = [{**entries[0], "asset": f"bad-{i}", "path": str(tmp_path / f"missing-{i}.jpg")} for i in range(12)]
        write_json(path, bad)
    else:
        path = write_history(tmp_path, [history_post(str(i), [{"kind": "photo", "asset_id": "missing"}])
                                        for i in range(12)])
    result = invoke(tmp_path, "library", command, str(path), "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert "problems=12\n" in result.output
    assert result.output.count("  problem: ") == 10
    assert result.output.endswith("  ... and 2 more\n")


def local_file(tmp_path: Path, name: str, content: bytes) -> Path:
    file = tmp_path / name
    file.write_bytes(content)
    return file


def register_files(store: Store, tenant: str, files: list[Path]) -> list[Asset]:
    assets = [Asset(tenant_slug=tenant, source=str(f), kind="photo", origin=AssetOrigin.IMPORT) for f in files]
    store.add_assets(tenant, assets, event="fixture")
    return assets


def test_digest_command_fills_every_local_file_and_survives_a_missing_one(store, tmp_path):
    path, _ = write_manifest(tmp_path)
    import_manifest(store, "demo", path)
    store.add_asset(Asset(tenant_slug="demo", source="https://media.test/remote.jpg", kind="photo"))
    store.add_assets("demo", [Asset(tenant_slug="demo", source="https://media.test/past.jpg", kind="photo",
                                    origin=AssetOrigin.HISTORY)], event="fixture")
    Path(store.assets("demo")[1].source).unlink()
    report = ensure_digests(store, "demo")
    assert report.digested == 4 and len(report.problems) == 1 and "No such file" in report.problems[0]
    assert stats(store, "demo").hashed == 4
    assert ensure_digests(store, "demo").digested == 4  # a rerun is only stats
    with pytest.raises(ValueError, match="not registered"):
        ensure_digests(store, "nope")


def test_digest_cli_prints_counts_and_problems(tmp_path):
    copy_demo(tmp_path)
    path, entries = write_manifest(tmp_path)
    assert invoke(tmp_path, "library", "import-manifest", str(path), "--tenant", "demo").exit_code == 0
    Path(entries[0]["path"]).unlink()
    result = invoke(tmp_path, "library", "digest", "--tenant", "demo")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("digested tenant=demo files=4 problems=1\n  problem: ")
    assert "sha256 cached: 4/5" in invoke(tmp_path, "library", "stats", "--tenant", "demo").output
    result = invoke(tmp_path, "library", "digest", "--tenant", "nope")
    assert result.exit_code == 1 and "not registered" in result.output


def test_byte_identical_copies_of_a_published_frame_are_not_offered(store, tenant, now, tmp_path):
    other = tenant.model_copy(update={"slug": "other"})
    store.register(other)
    same, fresh = b"identical-media-bytes", b"another frame"
    original, copy, distinct = register_files(store, tenant.slug, [
        local_file(tmp_path, "original.jpg", same), local_file(tmp_path, "copy.jpg", same),
        local_file(tmp_path, "distinct.jpg", fresh)])
    foreign, = register_files(store, "other", [local_file(tmp_path, "foreign.jpg", same)])
    undigested = register_files(store, tenant.slug, [local_file(tmp_path, "undigested.jpg", same)])[0]
    for asset in (original, copy, distinct):
        ensure_digest(store, tenant.slug, asset.id)
    ensure_digest(store, "other", foreign.id)
    assert [a.id for a in available_assets(store, tenant.slug)] == [original.id, copy.id, distinct.id, undigested.id]
    # 1) a past post linked by id hides the original and its digested copy
    export = write_history(tmp_path, [history_post("past", [{"kind": "photo", "asset_id": original.id}])],
                           tenant=tenant.slug)
    import_history(store, tenant.slug, export)
    assert [a.id for a in available_assets(store, tenant.slug)] == [distinct.id, undigested.id]
    assert [a.id for a in available_assets(store, "other")] == [foreign.id]  # other tenants are untouched
    # 2) once the stray copy is digested too, it goes as well
    ensure_digest(store, tenant.slug, undigested.id)
    assert [a.id for a in available_assets(store, tenant.slug)] == [distinct.id]


def test_history_digest_hides_every_copy_even_when_the_match_is_ambiguous(store, tenant, tmp_path):
    content = b"posted bytes"
    first, second = register_files(store, tenant.slug, [local_file(tmp_path, "a.jpg", content),
                                                       local_file(tmp_path, "b.jpg", content)])
    for asset in (first, second):
        ensure_digest(store, tenant.slug, asset.id)
    digest = hashlib.sha256(content).hexdigest()
    report = import_history(store, tenant.slug, write_history(
        tmp_path, [history_post("past", [{"kind": "photo", "sha256": digest}])], tenant=tenant.slug))
    assert (report.matched, report.unmatched) == (0, 1) and "ambiguous sha256" in report.problems[0]
    assert available_assets(store, tenant.slug) == []


def test_published_copy_is_found_through_a_delivered_slot(store, tenant, now, tmp_path):
    same = b"delivered bytes"
    sent, copy = register_files(store, tenant.slug, [local_file(tmp_path, "sent.jpg", same),
                                                    local_file(tmp_path, "copy.jpg", same)])
    ensure_digest(store, tenant.slug, copy.id)
    slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id], media_ids=[sent.id])
    store.add_slot(slot)
    delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
    store.checkpoint(delivery, Result(state=State.PUBLISHED))
    # approval/hash pinned the delivered file; the copy's cached digest alone links them
    assert store.get_asset(tenant.slug, sent.id).sha256 is None
    assert [a.id for a in available_assets(store, tenant.slug)] == [copy.id]
    ensure_digest(store, tenant.slug, sent.id)
    assert available_assets(store, tenant.slug) == []


def test_failed_delivery_with_a_public_part_still_occupies_its_frames(store, tenant, now):
    photo = Asset(tenant_slug=tenant.slug, source="https://media.test/p.jpg", kind="photo")
    video = Asset(tenant_slug=tenant.slug, source="https://media.test/v.mp4", kind="video")
    clean = Asset(tenant_slug=tenant.slug, source="https://media.test/c.jpg", kind="photo")
    store.add_assets(tenant.slug, [photo, video, clean], event="fixture")
    for media, parts in (([photo, video], True), ([clean], False)):
        slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id],
                    media_ids=[a.id for a in media])
        store.add_slot(slot)
        delivery = store.begin_delivery(slot, slot.channel_ids[0], at=now)
        saved = [Part(tenant_slug=tenant.slug, delivery_id=delivery.id, kind="story", external_id="1")] if parts else []
        store.checkpoint(delivery, Result(state=State.FAILED, parts=saved, error="video processing failed"))
    assert [a.id for a in available_assets(store, tenant.slug)] == [clean.id]


def test_history_assets_cannot_be_put_into_a_slot(store, tenant, now):
    past = Asset(tenant_slug=tenant.slug, source="https://media.test/expired.jpg", kind="photo",
                 origin=AssetOrigin.HISTORY)
    store.add_assets(tenant.slug, [past], event="fixture")
    slot = Slot(tenant_slug=tenant.slug, at=now, kind="post", channel_ids=[tenant.channels[0].id], media_ids=[past.id])
    with pytest.raises(ValueError, match="history assets"):
        store.add_slot(slot)
    assert store.slots(tenant.slug) == []
