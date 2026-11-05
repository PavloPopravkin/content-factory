from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import AwareDatetime, Field, field_validator

from ..models import Asset, AssetOrigin, Model
from ..storage import Store
from .catalog import SAME_AS


class HistoryMedia(Model):
    kind: Literal["photo", "video"]
    url: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size: int | None = Field(default=None, ge=0)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    duration: float | None = Field(default=None, gt=0)
    asset_id: str | None = None
    library_file: str | None = None

    @field_validator("url")
    @classmethod
    def http_url(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return value


class HistoryPost(Model):
    platform: Literal["fb", "ig", "gbp", "tg", "yt", "tiktok"]
    external_id: str = Field(min_length=1)
    permalink: str | None = None
    published_at: AwareDatetime
    kind: Literal["post", "carousel", "reel", "story"] = "post"
    text: str = ""
    media: list[HistoryMedia] = Field(default_factory=list)

    @field_validator("permalink")
    @classmethod
    def http_permalink(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("http://", "https://")):
            raise ValueError("permalink must start with http:// or https://")
        return value


class HistoryExport(Model):
    format: Literal["cf-history/1"]
    tenant: str
    posts: list[HistoryPost]


@dataclass
class HistoryReport:
    posts: int
    added: int
    existing: int
    matched: int
    unmatched: int
    text_only: int
    problems: list[str]


def _match(media: HistoryMedia, candidates: list[Asset], problems: list[str], label: str) -> str | None:
    if media.asset_id is not None:
        if any(a.id == media.asset_id for a in candidates):
            return media.asset_id
        problems.append(f"{label}: unknown asset_id {media.asset_id!r}")
        return None
    if media.library_file is not None:
        matches = [a.id for a in candidates if Path(a.source).name == media.library_file]
        if len(matches) > 1:
            problems.append(f"{label}: ambiguous library_file {media.library_file!r}")
        elif not matches:
            problems.append(f"{label}: library_file {media.library_file!r} matches no library asset")
    elif media.sha256 is not None:
        matches = [a.id for a in candidates if a.sha256 == media.sha256]
        if len(matches) > 1:
            problems.append(f"{label}: ambiguous sha256 {media.sha256!r}")
    else:
        return None
    return matches[0] if len(matches) == 1 else None


def import_history(store: Store, tenant: str, export_path: str | Path) -> HistoryReport:
    path = Path(export_path).resolve()
    try:
        export = HistoryExport.model_validate_json(path.read_text())
    except ValueError as exc:
        raise ValueError(f"{path}: invalid history export: {exc}") from exc
    if export.tenant != tenant:
        raise ValueError(f"{path}: tenant {export.tenant!r} differs from {tenant!r}")
    seen = set()
    for index, post in enumerate(export.posts):
        key = (post.platform, post.external_id)
        if key in seen:
            raise ValueError(f"{path}: post {index}: duplicate {key!r}")
        seen.add(key)

    assets = store.assets(tenant)
    existing = {a.id: a for a in assets}
    candidates = [a for a in assets if a.origin != AssetOrigin.HISTORY]
    report = HistoryReport(posts=len(export.posts), added=0, existing=0, matched=0,
                           unmatched=0, text_only=0, problems=[])
    new = []
    for post in export.posts:
        if not post.media:
            # Text-only posts have no Asset representation; see DEBT.md.
            report.text_only += 1
        for index, media in enumerate(post.media):
            asset_id = str(uuid5(NAMESPACE_URL,
                                f"content-factory:{tenant}:history:{post.platform}:{post.external_id}:{index}"))
            label = f"{post.platform}:{post.external_id} media {index}"
            if asset_id in existing:
                report.existing += 1
                # An item imported before its library file existed is linked now; a linked one is never rewritten.
                previous = existing[asset_id]
                if SAME_AS in previous.meta:
                    continue
                match = _match(media, candidates, report.problems, label)
                if match is None:
                    report.unmatched += 1
                    continue
                previous.meta[SAME_AS] = match
                store.update_asset(previous)
                report.matched += 1
                continue
            match = _match(media, candidates, report.problems, label)
            source = media.url or post.permalink
            if source is None:
                if match is None:
                    report.problems.append(f"{label}: neither media url nor post permalink is available")
                    continue
                # A story without a link still proves its library frame went out; the marker is not a fetchable address.
                source = f"history:{post.platform}:{post.external_id}:{index}"
            asset = Asset(
                id=asset_id, tenant_slug=tenant, source=source, kind=media.kind, sha256=media.sha256,
                size=media.size, width=media.width, height=media.height, duration=media.duration,
                origin=AssetOrigin.HISTORY, captured_at=post.published_at,
                meta={"post": {"platform": post.platform, "external_id": post.external_id,
                               "permalink": post.permalink, "kind": post.kind, "text": post.text,
                               "index": index, "count": len(post.media)}},
            )
            if match is not None:
                asset.meta[SAME_AS] = match
                report.matched += 1
            else:
                report.unmatched += 1
            new.append(asset)
    if new:
        store.add_assets(tenant, new, event="history_imported", details={"origin": "history", "export": str(path)})
    report.added = len(new)
    return report
