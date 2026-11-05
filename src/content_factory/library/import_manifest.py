from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from pydantic import ConfigDict, Field, ValidationError, field_validator

from ..models import Asset, AssetOrigin, Model
from ..storage import Store

UTI_KINDS = {"public.jpeg": "photo", "public.heic": "photo", "public.png": "photo",
             "com.apple.quicktime-movie": "video", "public.mpeg-4": "video"}
EXTENSION_KINDS = {".jpg": "photo", ".jpeg": "photo", ".heic": "photo", ".png": "photo",
                   ".mov": "video", ".mp4": "video", ".m4v": "video"}


class _ManifestEntry(Model):
    # The manifest comes from the downloader; unknown keys carry nothing we rely on.
    model_config = ConfigDict(extra="ignore", strict=True)

    asset: str
    master: str
    file: str
    type: str
    assetDate: int
    w: int = Field(ge=0)
    h: int = Field(ge=0)
    size: int = Field(ge=0)
    path: str

    @field_validator("assetDate")
    @classmethod
    def valid_timestamp(cls, value: int) -> int:
        try:
            datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError("assetDate is outside the supported timestamp range") from exc
        return value


@dataclass
class ImportReport:
    added: int
    existing: int
    problems: list[str]


def import_manifest(store: Store, tenant: str, manifest_path: str | Path) -> ImportReport:
    path = Path(manifest_path).resolve()
    try:
        data = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"{path}: invalid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError(f"{path}: manifest must be a list")
    entries = []
    seen = set()
    for index, item in enumerate(data):
        try:
            entry = _ManifestEntry.model_validate(item)
        except ValidationError as exc:
            raise ValueError(f"{path}: entry {index}: {exc}") from exc
        if entry.asset in seen:
            raise ValueError(f"{path}: entry {index}: duplicate asset guid {entry.asset!r}")
        seen.add(entry.asset)
        entries.append(entry)

    existing = {a.id: a for a in store.assets(tenant)}
    report = ImportReport(added=0, existing=0, problems=[])
    new = []
    for index, entry in enumerate(entries):
        asset_id = str(uuid5(NAMESPACE_URL, f"content-factory:{tenant}:import:{entry.asset}"))
        label = f"entry {index} ({entry.file})"
        if asset_id in existing:
            report.existing += 1
            if existing[asset_id].source != entry.path:
                report.problems.append(f"{label}: moved original {existing[asset_id].source!r} to {entry.path!r}")
            continue
        kind = UTI_KINDS.get(entry.type) or EXTENSION_KINDS.get(Path(entry.file).suffix.lower())
        if kind is None:
            report.problems.append(f"{label}: unknown type {entry.type!r}")
            continue
        original = Path(entry.path)
        if not original.is_absolute():
            report.problems.append(f"{label}: path must be absolute: {entry.path}")
            continue
        try:
            # Later stages read and upload these files by path, so a manifest cannot point outside its own tree.
            if not original.resolve().is_relative_to(path.parent):
                report.problems.append(f"{label}: outside the manifest directory: {entry.path}")
                continue
            if not original.is_file():
                report.problems.append(f"{label}: missing file: {entry.path}")
                continue
            if original.stat().st_size != entry.size:
                report.problems.append(f"{label}: size mismatch: {entry.path}")
                continue
        except OSError as exc:
            report.problems.append(f"{label}: cannot stat {entry.path}: {exc}")
            continue
        new.append(Asset(
            id=asset_id, tenant_slug=tenant, source=entry.path, kind=kind, size=entry.size,
            width=entry.w or None, height=entry.h or None, origin=AssetOrigin.IMPORT,
            captured_at=datetime.fromtimestamp(entry.assetDate / 1000, tz=timezone.utc),
            meta={"manifest": {"path": str(path), "asset": entry.asset, "master": entry.master,
                               "file": entry.file, "type": entry.type}},
        ))
    if new:
        store.add_assets(tenant, new, event="library_imported",
                         details={"origin": "import", "manifest": str(path), "problems": len(report.problems)})
    report.added = len(new)
    return report
