from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import wraps
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Annotated, Any, Callable, Literal
from urllib.parse import urlparse

import httpx
import typer

from . import __version__, shabbat
from .bot.telegram_io import HttpTelegramIO
from .config import Tenant, load_tenant
from .curator.batches import enqueue_ready_batches, finish_bot_batches
from .curator.runner import CuratorRunner, load_curator_config
from .facts import load_facts_policy
from .importers.autopost import read_autopost
from .importers.common import Report, process_report, read_channel_owners
from .importers.yourhelp import KYIV, read_yourhelp
from .library.catalog import ensure_digests, stats as library_stats
from .library.history import import_history
from .library.import_manifest import import_manifest
from .models import ActivePublisher, Asset, BotBinding, BotMode, Kind, Member, Role, Slot
from .receipt_view import safe_receipt
from .redact import redact
from .scheduler import mirror_drafts as run_mirror_drafts, tick as run_tick
from .shadow_evidence import EXPECTED_SKIPS, Capture, SNAPSHOT_NAMES, capture_yourhelp, covered_days, snapshot_paths
from .shadow_match import match_days
from .storage import LockedError, Store, Via, YOURHELP_TGCAMP

app = typer.Typer(no_args_is_help=True, pretty_exceptions_enable=False)
tenant_app = typer.Typer(no_args_is_help=True)
db_app = typer.Typer(no_args_is_help=True)
slot_app = typer.Typer(no_args_is_help=True)
approver_app = typer.Typer(no_args_is_help=True)
library_app = typer.Typer(no_args_is_help=True)
import_app = typer.Typer(no_args_is_help=True)
shadow_app = typer.Typer(no_args_is_help=True)
health_app = typer.Typer(no_args_is_help=True)
bot_app = typer.Typer(no_args_is_help=True)
member_app = typer.Typer(no_args_is_help=True)
admin_app = typer.Typer(no_args_is_help=True)
curator_app = typer.Typer(no_args_is_help=True)
app.add_typer(tenant_app, name="tenant")
app.add_typer(approver_app, name="approver")
app.add_typer(db_app, name="db")
app.add_typer(slot_app, name="slot")
app.add_typer(library_app, name="library")
app.add_typer(import_app, name="import")
app.add_typer(shadow_app, name="shadow")
app.add_typer(health_app, name="health")
app.add_typer(bot_app, name="bot")
app.add_typer(member_app, name="member")
app.add_typer(admin_app, name="admin")
app.add_typer(curator_app, name="curator")

TICK_BUSY = 75  # EX_TEMPFAIL, as in the YourHelp loader: nothing was done, the next tick tries again


@dataclass
class Settings:
    db: Path
    tenants_root: Path


def readable_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except shabbat.ShabbatError as exc:
            typer.echo(f"Error: {exc.code}: {exc}", err=True)
            raise typer.Exit(1) from None
        except (ValueError, OSError, LockedError) as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(1) from None
    return wrapped


def user_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Every command starts here: without a readable platform baseline it does nothing. `cf health` is the exception
    (`readable_errors` alone), it has to run to report the fault. Help and version run no command."""
    @wraps(fn)
    def started(*args: Any, **kwargs: Any) -> Any:
        shabbat.baseline()
        return fn(*args, **kwargs)
    return readable_errors(started)


def print_version(wanted: bool) -> None:
    if wanted:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(ctx: typer.Context,
         db: Annotated[Path, typer.Option(envvar="CF_DB")] = Path(".cf/content_factory.sqlite3"),
         tenants_root: Annotated[Path, typer.Option(envvar="CF_TENANTS_ROOT")] = Path("tenants"),
         version: Annotated[bool, typer.Option("--version", callback=print_version, is_eager=True,
                                               help="Print the version and exit")] = False) -> None:
    ctx.obj = Settings(db, tenants_root)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def _validate_tenant_slug(slug: str) -> None:
    if not slug or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789-" for c in slug):
        raise ValueError("invalid tenant slug")


def tenant_config(ctx: typer.Context, slug: str) -> Tenant:
    _validate_tenant_slug(slug)
    tenant = load_tenant(ctx.obj.tenants_root / slug / "tenant.yaml")
    if tenant.slug != slug:
        raise ValueError("tenant slug differs from directory name")
    return tenant


@bot_app.command("bind")
@user_errors
def bot_bind(ctx: typer.Context, bot_id: str, tenant: Annotated[list[str], typer.Option()],
             token_ref: Annotated[str, typer.Option()],
             secret_token_ref: Annotated[str | None, typer.Option()] = None,
             mode: Annotated[BotMode, typer.Option()] = BotMode.WEBHOOK) -> None:
    """Bind a bot to one or more tenants. Token options name environment variables."""
    binding = BotBinding(bot_id=bot_id, tenant_slugs=tenant, token_ref=token_ref,
                         secret_token_ref=secret_token_ref, mode=mode)
    configs = [tenant_config(ctx, slug) for slug in binding.tenant_slugs]
    with Store(ctx.obj.db) as store:
        store.migrate()
        for config in configs:
            store.register(config)
        store.bind_bot(binding, if_same=True)
    typer.echo(binding.bot_id)


@member_app.command("add")
@user_errors
def member_add(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
               tg_user_id: Annotated[int, typer.Option()], display_name: Annotated[str, typer.Option()],
               language: Annotated[str, typer.Option()], role: Annotated[Role, typer.Option()]) -> None:
    """Add a Telegram member to a tenant."""
    config = tenant_config(ctx, tenant)
    member = Member(tenant_slug=config.slug, tg_user_id=tg_user_id, display_name=display_name,
                    language=language, role=role)
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        member_id = store.add_member(member, if_same=True)
    typer.echo(member_id)


@admin_app.command("link-postiz-user")
@user_errors
def admin_link_postiz_user(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
                           member_id: Annotated[str, typer.Option()],
                           postiz_user: Annotated[str, typer.Option()]) -> None:
    """Let a Postiz user open the tenant's admin pages as this member (docs/admin-auth.md). Safe to repeat."""
    from .admin.auth import link_postiz_user  # the admin module pulls in FastAPI; other commands do not
    _validate_tenant_slug(tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        linked = link_postiz_user(store, tenant, member_id, postiz_user)
    typer.echo(f"{'linked' if linked else 'already linked'} postiz_user={postiz_user} member={member_id} tenant={tenant}")


def _library_problems(problems: list[str]) -> None:
    for problem in problems[:10]:
        typer.echo(f"  problem: {problem}")
    if len(problems) > 10:
        typer.echo(f"  ... and {len(problems) - 10} more")


def _legacy_import(ctx: typer.Context, importer: str, tenant: str, report: Report, *,
                   apply: bool, db: Path | None, inputs: list[Path], capture: Capture | None = None,
                   refresh: bool = False) -> None:
    _validate_tenant_slug(tenant)
    target = (db if db is not None else ctx.obj.db).resolve()
    owners_source = ""
    if apply:
        config = tenant_config(ctx, tenant)
        if report.entries or capture is not None:
            db_files = [target, *(target.with_name(target.name + suffix) for suffix in ("-wal", "-shm", ".lock"))]
            if any(output.resolve() == source.resolve() or
                   (output.exists() and source.exists() and output.samefile(source))
                   for output in db_files for source in inputs):
                raise ValueError("database path overlaps an import source")
            with Store(target) as store:
                store.migrate()
                store.register(config)
                process_report(config, importer, report, store=store, refresh=refresh)
                if capture is not None:
                    if report.warnings or report.skipped.keys() - EXPECTED_SKIPS:
                        raise ValueError("YourHelp snapshot has unreadable or unsupported records")
                    capture.verify(inputs[0])
                    capture.bind(store.db)
    elif (ctx.obj.tenants_root / tenant / "tenant.yaml").exists():
        config = tenant_config(ctx, tenant)
        if target.exists():
            owners = read_channel_owners(target, tenant)
            owners_source = "  channel owners from database (new channels use YAML)"
        else:
            owners = {}
            owners_source = "  channel owners from YAML"
        process_report(config, importer, report, owners=owners)
    else:
        report.warnings.append("tenant.yaml unavailable; --apply will refuse")
    mode = "applied" if apply else "dry-run"
    changes = f" added={report.added} existing={report.existing}" if apply else ""
    changes += f" refreshed={report.refreshed}" if refresh else ""
    typer.echo(f"{mode} importer={importer} tenant={tenant} total={report.total} published={report.published} "
               f"planned={report.planned} skipped={sum(report.skipped.values())}{changes}")
    if owners_source:
        typer.echo(owners_source)
    for reason, count in sorted(report.skipped.items()):
        typer.echo(f"  skipped {count}: {reason}")
    for slot_id, reason in report.kept.items():
        typer.echo(f"  kept slot {slot_id}: {reason}")
    for warning in dict.fromkeys(report.warnings):
        typer.echo(f"  warning: {warning}")


@import_app.command("yourhelp")
@user_errors
def import_yourhelp(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
                    source: Annotated[Path, typer.Option()], apply: Annotated[bool, typer.Option()] = False,
                    db: Annotated[Path | None, typer.Option()] = None,
                    state: Annotated[Path | None, typer.Option()] = None,
                    journal: Annotated[Path | None, typer.Option()] = None,
                    media_root: Annotated[Path | None, typer.Option(
                        help="Absolute directory for relative media files (default: beside slots.json)")] = None,
                    refresh_pending: Annotated[bool, typer.Option("--refresh-pending", help=(
                        "Also give imported slots without deliveries the text and media of the plan, while legacy "
                        "owns their channels"))] = False) -> None:
    """Import a YourHelp plan and its available publication receipts."""
    if media_root is not None and not media_root.is_absolute():
        raise ValueError("media root must be an absolute path")
    if refresh_pending and not apply:
        raise ValueError("--refresh-pending changes imported slots, so it needs --apply")
    _, default_state, default_journal = snapshot_paths(source)
    inputs = [source, state or default_state, journal or default_journal]
    report = read_yourhelp(source, state_path=state, journal_path=journal, media_root=media_root)
    _legacy_import(ctx, "yourhelp", tenant, report, apply=apply, db=db, inputs=inputs, refresh=refresh_pending)


@shadow_app.command("capture-yourhelp", hidden=True)
@user_errors
def capture_shadow_yourhelp(ctx: typer.Context, snapshot_dir: Path) -> None:
    """Capture canonical inputs and import them into a new staged shadow database."""
    target = ctx.obj.db.resolve()
    if target.exists():
        raise ValueError("YourHelp capture requires a fresh shadow database")
    capture = capture_yourhelp(snapshot_dir)
    source = Path(capture.media_root) / SNAPSHOT_NAMES[0]
    capture.verify(source)
    first_day = covered_days(capture.time())[0]
    before_first_day = datetime.combine(first_day, time.min, tzinfo=KYIV) - timedelta(microseconds=1)
    report = read_yourhelp(source, now=before_first_day, for_match=True)
    _legacy_import(ctx, "yourhelp", "yourhelp", report, apply=True, db=target,
                   inputs=snapshot_paths(source), capture=capture)


@import_app.command("autopost")
@user_errors
def import_autopost(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
                    source: Annotated[Path, typer.Option()], apply: Annotated[bool, typer.Option()] = False,
                    db: Annotated[Path | None, typer.Option()] = None) -> None:
    """Import an autopost journal and plan from the same directory."""
    report = read_autopost(source)
    _legacy_import(ctx, "autopost", tenant, report, apply=apply, db=db,
                   inputs=[source, source.with_name("posted.jsonl"), source.with_name("slots.json")])


@shadow_app.command("match")
@user_errors
def shadow_match(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
                 day: Annotated[str | None, typer.Option()] = None,
                 recent: Annotated[bool, typer.Option(help="Compare the three closed Kyiv days covered by the capture")] = False,
                 state: Annotated[Path | None, typer.Option(help="Report history (default: <db stem>.match.json)")] = None,
                 source: Annotated[Path | None, typer.Option(help="slots.json (default: beside the database)")] = None,
                 factory_db: Annotated[Path | None, typer.Option(
                     help="Working database, read only: proves the posts of a channel handed to the factory")] = None
                 ) -> None:
    """Compare closed Kyiv days in a captured YourHelp snapshot with the shadow plan."""
    if tenant != "yourhelp":
        raise ValueError("shadow matching supports only tenant yourhelp")
    if (day is not None) == recent:
        raise ValueError("choose either --day or --recent")
    calendar_day = None
    if day is not None:
        try:
            calendar_day = date.fromisoformat(day)
            if calendar_day.isoformat() != day or calendar_day in (date.min, date.max):
                raise ValueError
        except ValueError:
            raise ValueError("day must be a Kyiv calendar date in YYYY-MM-DD format") from None

    db = ctx.obj.db.resolve()
    source = source if source is not None else db.with_name("slots.json")
    state = state if state is not None else db.with_suffix(".match.json")
    for result in match_days(tenant_config(ctx, tenant), calendar_day, source, db, state, factory_db):
        typer.echo(result.summary())


@library_app.command("import-manifest")
@user_errors
def library_import_manifest(ctx: typer.Context, manifest: Path, tenant: Annotated[str, typer.Option()]) -> None:
    config = tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        report = import_manifest(store, tenant, manifest)
    typer.echo(f"imported tenant={tenant} added={report.added} existing={report.existing} problems={len(report.problems)}")
    _library_problems(report.problems)


@library_app.command("import-history")
@user_errors
def library_import_history(ctx: typer.Context, export: Path, tenant: Annotated[str, typer.Option()]) -> None:
    config = tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        report = import_history(store, tenant, export)
    typer.echo(f"imported tenant={tenant} posts={report.posts} added={report.added} existing={report.existing} "
               f"matched={report.matched} unmatched={report.unmatched} text_only={report.text_only} "
               f"problems={len(report.problems)}")
    _library_problems(report.problems)


@library_app.command("digest")
@user_errors
def library_digest(ctx: typer.Context, tenant: Annotated[str, typer.Option()]) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        report = ensure_digests(store, tenant)
    typer.echo(f"digested tenant={tenant} files={report.digested} problems={len(report.problems)}")
    _library_problems(report.problems)


@library_app.command("stats")
@user_errors
def library_show_stats(ctx: typer.Context, tenant: Annotated[str, typer.Option()]) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        report = library_stats(store, tenant)
    typer.echo(f"{report.tenant} library: {report.photos} photos / {report.videos} videos")
    typer.echo(f"  size: {report.bytes / 1e9:.2f} GB, sha256 cached: {report.hashed}/{report.photos + report.videos}")
    typer.echo(f"  history: {report.history_photos} photos / {report.history_videos} videos")
    origins = ", ".join(f"{label}={n}" for label, n in sorted(report.by_origin.items())) or "none"
    typer.echo(f"  origin: {origins}")


@tenant_app.command("validate")
@user_errors
def tenant_validate(path: Path) -> None:
    tenant = load_tenant(path)
    typer.echo(f"valid tenant={tenant.slug} schema_version={tenant.schema_version} channels={len(tenant.channels)}")


@db_app.command("migrate")
@user_errors
def migrate(ctx: typer.Context) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
    typer.echo("database migrated")


@slot_app.command("add")
@user_errors
def slot_add(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
             at: Annotated[str, typer.Option(help="ISO 8601 datetime with UTC offset")],
             kind: Annotated[Kind, typer.Option()], channels: Annotated[str, typer.Option(help="Comma-separated channel ids")],
             caption: Annotated[str, typer.Option()] = "",
             media: Annotated[list[str] | None, typer.Option(help="Repeat --media for each path or URL")] = None) -> None:
    config = tenant_config(ctx, tenant)
    assets = []
    for source in media or []:
        parsed = urlparse(source)
        path = parsed.path if parsed.scheme in ("https", "http") else source
        if parsed.scheme not in ("https", "http"):
            file = Path(source).resolve()
            if not file.is_file():
                raise ValueError(f"media file does not exist: {source}")
            source = str(file)
        media_kind = "video" if Path(path).suffix.lower() in (".mp4", ".mov", ".webm", ".m4v") else "photo"
        assets.append(Asset(tenant_slug=tenant, source=source, kind=media_kind))
    channel_ids = [c.strip() for c in channels.split(",")]
    for channel_id in channel_ids:
        config.channel(channel_id)
    slot = Slot(tenant_slug=tenant, at=at, kind=kind, channel_ids=channel_ids,
                caption=caption, media_ids=[a.id for a in assets])
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        for asset in assets:
            store.add_asset(asset)
        store.add_slot(slot)
    typer.echo(slot.id)


def slot_tenant(store: Store, slot_id: str, tenant: str | None) -> str:
    if tenant is not None:
        store.get_slot(tenant, slot_id)
        return tenant
    # Local CLI is an operator tool, not a remotely exposed authorization boundary.
    row = store.db.execute("SELECT tenant_slug FROM slot WHERE id=?", (slot_id,)).fetchone()
    if row is None:
        raise ValueError(f"slot {slot_id} not found")
    return row[0]


@slot_app.command("approve")
@user_errors
def slot_approve(ctx: typer.Context, slot_id: str,
                 actor: Annotated[str, typer.Option(help="Approver id registered with `cf approver add`")],
                 tenant: Annotated[str | None, typer.Option()] = None) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        record = store.approve(slot_tenant(store, slot_id, tenant), slot_id, actor=actor, via=Via.CLI)
    typer.echo(f"approved {slot_id} v{record.slot_version} hash={record.content_hash[:12]} by {actor}")


@slot_app.command("move")
@user_errors
def slot_move(ctx: typer.Context, slot_id: str, tenant: Annotated[str, typer.Option()],
              at: Annotated[str, typer.Option(help="New time, ISO 8601 with UTC offset, in the future")]) -> None:
    try:
        moved_at = datetime.fromisoformat(at)
    except ValueError:
        raise ValueError(f"--at is not an ISO 8601 datetime: {at}") from None
    if moved_at.tzinfo is None or moved_at.utcoffset() is None:
        raise ValueError("--at needs a timezone offset, for example 2026-12-18T10:00:00+02:00 or ...Z")
    if moved_at <= datetime.now(timezone.utc):
        raise ValueError(f"--at must be in the future: {at}")
    with Store(ctx.obj.db) as store:
        store.migrate()
        revised = store.revise(tenant, slot_id, caption=None, at=moved_at)  # None: keep the caption as stored now
    typer.echo(f"moved {slot_id} to {revised.at.isoformat()} v{revised.version}; approval cleared")


@approver_app.command("add")
@user_errors
def approver_add(ctx: typer.Context, tenant: Annotated[str, typer.Option()], actor: Annotated[str, typer.Option()]) -> None:
    config = tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        store.add_approver(tenant, actor)
    typer.echo(f"{actor} may approve for {tenant}")


@approver_app.command("remove")
@user_errors
def approver_remove(ctx: typer.Context, tenant: Annotated[str, typer.Option()], actor: Annotated[str, typer.Option()]) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.remove_approver(tenant, actor)
    typer.echo(f"{actor} no longer approves for {tenant}")


@approver_app.command("list")
@user_errors
def approver_list(ctx: typer.Context, tenant: Annotated[str, typer.Option()]) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        for actor in store.approvers(tenant):
            typer.echo(actor)


@slot_app.command("cancel")
@user_errors
def slot_cancel(ctx: typer.Context, slot_id: str, tenant: Annotated[str | None, typer.Option()] = None) -> None:
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.cancel(slot_tenant(store, slot_id, tenant), slot_id)
    typer.echo(f"cancelled {slot_id}; existing publications are retained")


@app.command("publisher-handoff")
@user_errors
def publisher_handoff(ctx: typer.Context, legacy_root: Annotated[Path, typer.Option()],
                      next_slot: Annotated[str, typer.Option()],
                      expected: Annotated[ActivePublisher, typer.Option()],
                      owner: Annotated[ActivePublisher, typer.Option("--to")]) -> None:
    """Transfer YourHelp tgcamp and its next slot in an existing, migrated database."""
    tenant, channel = YOURHELP_TGCAMP
    try:
        with Store(ctx.obj.db, existing=True) as store:
            unmatched = store.set_active_publisher(tenant, channel, owner, expected=expected,
                                                   legacy_root=legacy_root, next_slot_id=next_slot)
    except sqlite3.Error as exc:
        raise ValueError(f"handoff database unavailable, busy or incompatible: {exc}") from exc
    typer.echo(f"tenant={tenant} channel={channel} from={expected.value} to={owner.value} next_slot={next_slot}")
    for row in unmatched:
        typer.echo(f"pending only in {row['source']}: slot {row['slot_id']} at {row['at']}")


@app.command("delivery-resolve")
@user_errors
def delivery_resolve(ctx: typer.Context, slot_id: str, tenant: Annotated[str, typer.Option()],
                     channel: Annotated[str, typer.Option()],
                     outcome: Annotated[Literal["published", "not-published"], typer.Option()],
                     reason: Annotated[str, typer.Option(help="What was seen in the channel; kept in the audit")],
                     message_id: Annotated[list[int] | None, typer.Option(help="Repeat for every message")] = None,
                     confirmed: Annotated[bool, typer.Option("--confirm-channel-checked")] = False) -> None:
    """Close an `unknown` Telegram delivery after a person looked at the channel. Never sends or retries the post."""
    if not confirmed:
        raise ValueError("look at the channel first, then repeat with --confirm-channel-checked")
    try:
        with Store(ctx.obj.db, existing=True) as store:
            state = store.resolve_unknown(tenant, slot_id, channel, published=outcome == "published",
                                          message_ids=message_id or [], reason=reason)
    except sqlite3.Error as exc:
        raise ValueError(f"database unavailable, busy or incompatible: {exc}") from exc
    typer.echo(f"tenant={tenant} channel={channel} slot={slot_id} from=unknown to={state.value}")


@app.command("tick")
@user_errors
def tick(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
         mirror: Annotated[bool, typer.Option("--mirror-drafts")] = False) -> None:
    config = tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        try:
            report = run_tick(store, config, emit=typer.echo, mirror=mirror)
        except LockedError as exc:
            typer.echo(f"Error: {exc}", err=True)
            raise typer.Exit(TICK_BUSY) from None
    typer.echo(f"tick tenant={tenant} {report}")
    if report.mirror is not None and report.mirror.failed:
        raise typer.Exit(1)


@app.command("mirror-drafts")
@user_errors
def mirror_drafts(ctx: typer.Context, tenant: Annotated[str, typer.Option()]) -> None:
    config = tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        report = run_mirror_drafts(store, config, emit=typer.echo)
    counts = " ".join(f"{key}={value}" for key, value in vars(report).items())
    typer.echo(f"mirror-drafts tenant={tenant} {counts}")
    if report.failed:
        raise typer.Exit(1)


@curator_app.command("drain")
@user_errors
def curator_drain(ctx: typer.Context, tenant: Annotated[str, typer.Option()],
                  facts: Annotated[Path | None, typer.Option()] = None,
                  bot_media_dir: Annotated[Path | None, typer.Option(envvar="CF_CURATOR_BOT_MEDIA_DIR")] = None,
                  limit: Annotated[int, typer.Option(min=1)] = 100) -> None:
    config = tenant_config(ctx, tenant)
    tenant_dir = ctx.obj.tenants_root / tenant
    curator = load_curator_config(tenant_dir)
    if curator.sandbox != "bwrap":
        raise ValueError("curator drain requires sandbox: bwrap")
    policy = None
    if config.facts_ref is not None:
        if facts is None:
            raise ValueError("tenant pins a facts file; pass --facts")
        policy = load_facts_policy(tenant_dir / "claims.yaml", facts, tenant_slug=tenant)
        if policy.version != config.facts_version:
            raise ValueError("facts file does not match the tenant's pinned facts_version")
    with Store(ctx.obj.db) as store:
        store.migrate()
        store.register(config)
        runner = CuratorRunner(store, config, curator, tenant_dir=tenant_dir, facts=policy,
                               bot_media_dir=bot_media_dir)
        queue_errors = []
        jobs = enqueue_ready_batches(runner, on_error=queue_errors.append)
        typer.echo(f"curator tenant={tenant} enqueued={len(jobs)}")
        reports = runner.drain(limit=limit)
        finish_bot_batches(runner, on_error=queue_errors.append)
        for report in reports:
            typer.echo(json.dumps(asdict(report), default=str, ensure_ascii=False))
        for error in queue_errors:
            typer.echo(error, err=True)
        if queue_errors or any(report.outcome in ("failed", "lost") or report.rejected for report in reports):
            raise typer.Exit(1)


@app.command("status")
@user_errors
def status(ctx: typer.Context, tenant: Annotated[str, typer.Option()]) -> None:
    tenant_config(ctx, tenant)
    with Store(ctx.obj.db) as store:
        store.migrate()
        for slot in store.slots(tenant):
            deliveries = store.deliveries(tenant, slot.id)
            states = ",".join(f"{d.channel_id}={d.state}" for d in deliveries) or "pending"
            typer.echo(f"{slot.id} {slot.at.isoformat()} {slot.kind} v{slot.version} "
                       f"approved={slot.approved_version} cancelled={slot.cancelled} missed={slot.missed} {states}")
            for delivery in deliveries:
                if delivery.external_ids:
                    receipt, hidden = safe_receipt(delivery.external_ids)  # a credential never reaches the terminal
                    ids = json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                    typer.echo(f"  {delivery.channel_id}: external_ids={ids}" + (f" (+{hidden} not shown)" if hidden else ""))
                if delivery.error:
                    typer.echo(f"  {delivery.channel_id}: {redact(delivery.error)}")
                if delivery.next_attempt_at:
                    typer.echo(f"  next_attempt_at={delivery.next_attempt_at.isoformat()}")


def health_config(ctx: typer.Context) -> Any:
    from . import health  # the watchdog pulls in the policy API (FastAPI); `cf tick` does not need it
    tenants = [tenant_config(ctx, path.parent.name) for path in sorted(ctx.obj.tenants_root.glob("*/tenant.yaml"))]
    return health.HealthConfig.from_env(tenants, factory_db=ctx.obj.db)


@health_app.command("run")
@readable_errors
def health_run(ctx: typer.Context,
               dry: Annotated[bool, typer.Option("--dry", help="Check and print only: no state, no message")] = False) -> None:
    """One watchdog pass (PLAN 7.5 item 6). Run it every minute from cron or a systemd timer, as a different user and
    process than factory-api. Exit 0 when every check passes and the alert path works, 1 otherwise."""
    from . import health
    config = health_config(ctx)
    with httpx.Client(timeout=config.probe_timeout_s, follow_redirects=False, trust_env=False) as probes:
        if dry:
            report = health.evaluate(config, client=probes)
        else:
            token = os.environ.get(config.alert_token_ref)
            if not token:
                raise ValueError(f"environment variable {config.alert_token_ref} (the alert bot token) is not set")
            with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as telegram:
                io = HttpTelegramIO(telegram, lambda bot_id: os.environ[config.alert_token_ref])
                report = health.run(config, io=io, client=probes)
    for line in report.lines():
        typer.echo(line)
    if report.queued:
        typer.echo(f"queued {len(report.queued)} message(s)")
    if not report.ok:
        raise typer.Exit(1)


@health_app.command("status")
@readable_errors
def health_status(ctx: typer.Context) -> None:
    """Stored state of every check, as the last `cf health run` left it. Probes nothing."""
    from . import health
    config = health_config(ctx)
    state = health.read_status(config.state_db)
    if not state:
        typer.echo("no health state yet: `cf health run` has not run")
    for name, entry in state.items():
        typer.echo(f"{entry['status']:5} {name:9} since {entry['since']} fails={entry['fails']} {entry.get('detail', '')}".rstrip())


if __name__ == "__main__":
    app()
