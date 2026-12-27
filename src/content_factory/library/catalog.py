from collections import Counter
from dataclasses import dataclass
import hashlib
from pathlib import Path

from ..models import Asset, AssetOrigin
from ..storage import Store

SAME_AS = "same_as"


@dataclass(frozen=True)
class LibraryStats:
    tenant: str
    photos: int
    videos: int
    history_photos: int
    history_videos: int
    bytes: int
    hashed: int
    by_origin: dict[str, int]


@dataclass
class DigestReport:
    digested: int
    problems: list[str]


def _require_tenant(store: Store, tenant: str) -> None:
    if store.db.execute("SELECT 1 FROM tenant WHERE tenant_slug=?", (tenant,)).fetchone() is None:
        raise ValueError(f"tenant {tenant!r} is not registered in this database")


def stats(store: Store, tenant: str) -> LibraryStats:
    _require_tenant(store, tenant)
    assets = [a for a in store.assets(tenant) if a.kind != "voice"]
    library = [a for a in assets if a.origin != AssetOrigin.HISTORY]
    history = [a for a in assets if a.origin == AssetOrigin.HISTORY]
    return LibraryStats(
        tenant=tenant,
        photos=sum(a.kind == "photo" for a in library),
        videos=sum(a.kind == "video" for a in library),
        history_photos=sum(a.kind == "photo" for a in history),
        history_videos=sum(a.kind == "video" for a in history),
        bytes=sum(a.size or 0 for a in library),
        hashed=sum(a.sha256 is not None for a in library),
        by_origin=dict(Counter(a.origin.value if a.origin is not None else "unspecified" for a in assets)),
    )


def ensure_digest(store: Store, tenant: str, asset_id: str) -> Asset:
    asset = store.get_asset(tenant, asset_id)
    if asset.source.startswith(("http://", "https://")):
        raise ValueError("remote asset has no local file to digest")
    path = Path(asset.source)
    st = path.stat()
    key = {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if asset.sha256 is not None and asset.meta.get("digest_stat") == key:
        return asset
    with path.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    # Hash without the writer lock. An approval may have pinned the file in the meantime.
    with store.db:
        store.db.execute("BEGIN IMMEDIATE")
        asset = store.get_asset(tenant, asset_id)
        if Path(asset.source) != path:
            raise ValueError("asset source changed while hashing")
        # Only a channel that still waits needs the approved bytes. A finished slot must not block the file for ever.
        if (asset.sha256 is not None and asset.sha256 != digest
                and any(pinned == asset_id for _, pinned in store.pending_slot_assets(tenant))):
            raise ValueError("media changed since it was pinned for a slot")
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) != (st.st_size, st.st_mtime_ns):
            raise ValueError("file changed while hashing")
        asset.sha256 = digest
        asset.size = st.st_size
        asset.meta["digest_stat"] = key
        store.update_asset(asset)
    return asset


def ensure_digests(store: Store, tenant: str) -> DigestReport:
    """Digest every local library file that has no valid cache yet. Resumable: each file is saved on its own, a cached
    one costs a stat. A missing or unreadable file is reported and does not stop the run."""
    _require_tenant(store, tenant)
    report = DigestReport(digested=0, problems=[])
    for asset in store.assets(tenant):
        if asset.origin == AssetOrigin.HISTORY or asset.source.startswith(("http://", "https://")):
            continue
        try:
            ensure_digest(store, tenant, asset.id)
            report.digested += 1
        except (OSError, ValueError) as exc:
            report.problems.append(f"{asset.id} ({asset.source}): {exc}")
    return report


def _published(assets: list[Asset], delivered: set[str]) -> set[str]:
    excluded = delivered | {
        a.meta[SAME_AS] for a in assets if a.origin == AssetOrigin.HISTORY and SAME_AS in a.meta
    }
    legacy_sources = {a.source for a in assets if a.origin == AssetOrigin.HISTORY and "legacy_importer" in a.meta}
    excluded.update(a.id for a in assets if a.source in legacy_sources)
    digests = {a.sha256 for a in assets if a.sha256 is not None and (a.origin == AssetOrigin.HISTORY or a.id in excluded)}
    return excluded | {a.id for a in assets if a.origin != AssetOrigin.HISTORY and a.sha256 in digests}


def published_asset_ids(store: Store, tenant: str) -> set[str]:
    """Delivered or linked to a past post, plus known byte-identical copies."""
    return _published(store.assets(tenant), store.delivered_asset_ids(tenant))


@dataclass(frozen=True)
class AssetUse:
    published: set[str]
    planned: dict[str, str]  # asset ID -> a slot reserving it


def asset_use(store: Store, tenant: str, *, own: set[str], assets: list[Asset] | None = None) -> AssetUse:
    """A batch may reuse its own planned frames. Published frames always stay unavailable."""
    if assets is None:
        assets = store.assets(tenant)
    digests = {a.id: a.sha256 for a in assets if a.sha256}
    planned: dict[str, str] = {}
    by_digest: dict[str, str] = {}
    for slot, asset in store.pending_slot_assets(tenant):
        if slot not in own:
            planned.setdefault(asset, slot)
            if asset in digests:
                by_digest.setdefault(digests[asset], slot)
    for asset, digest in digests.items():
        if digest in by_digest:
            planned.setdefault(asset, by_digest[digest])
    return AssetUse(_published(assets, store.delivered_asset_ids(tenant)), planned)


def available_assets(store: Store, tenant: str, kind: str | None = None) -> list[Asset]:
    assets = store.assets(tenant)
    used = asset_use(store, tenant, own=set(), assets=assets)
    return [a for a in assets
            if a.kind != "voice" and a.origin != AssetOrigin.HISTORY and a.id not in used.published
            and a.id not in used.planned and (kind is None or a.kind == kind)]
