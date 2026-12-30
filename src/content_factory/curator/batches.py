"""Transfer finished bot batches to the curator in the host process."""
from collections.abc import Callable

from ..bot.dbutil import immediate, stamp
from ..bot.ingress import batch_media_issue, batch_notes
from .runner import BOT_ATTEMPT_SUFFIX, BOT_BATCH_PREFIX, CuratorRunner, slot_id_for

MAX_BOT_ATTEMPTS = 3


def _job_key(batch_id: str, attempt: int) -> str:
    base = f"{BOT_BATCH_PREFIX}{batch_id}"
    return base if attempt == 1 else f"{base}{BOT_ATTEMPT_SUFFIX}{attempt}"


def enqueue_ready_batches(runner: CuratorRunner, *, on_error: Callable[[str], None]) -> list[str]:
    return _process_batches(runner, enqueue=True, on_error=on_error)


def finish_bot_batches(runner: CuratorRunner, *, on_error: Callable[[str], None]) -> None:
    _process_batches(runner, enqueue=False, on_error=on_error)


def _process_batches(runner: CuratorRunner, *, enqueue: bool, on_error: Callable[[str], None]) -> list[str]:
    db, slug = runner.store.db, runner.tenant.slug

    def close(batch_id: str, outcome: str, reason: str) -> None:
        db.execute("""UPDATE bot_batch SET curator_outcome=?,claimed_at=coalesce(claimed_at,?)
                      WHERE tenant_slug=? AND batch_id=?""", (outcome, stamp(runner.clock()), slug, batch_id))
        if outcome != "done":
            runner.store._event(slug, f"bot_batch_{outcome}", details={"batch_id": batch_id, "reason": reason})

    ready = db.execute("""SELECT batch_id FROM bot_batch
        WHERE tenant_slug=? AND state='ready' AND curator_outcome IS NULL AND (? OR claimed_at IS NOT NULL)
        ORDER BY closed_at,batch_id""", (slug, enqueue)).fetchall()
    queued = []
    for (batch_id,) in ready:
        # Keep inputs frozen across job attempts. The batch becomes eligible again only when
        # its current job is terminal and no slot exists, under the same writer lock as intake.
        error = None
        with immediate(db):
            batch = db.execute("""SELECT claimed_at,curator_attempt FROM bot_batch WHERE tenant_slug=?
                AND batch_id=? AND state='ready' AND curator_outcome IS NULL""", (slug, batch_id)).fetchone()
            if batch is None:
                continue
            attempt = batch["curator_attempt"]
            if batch["claimed_at"] is not None:
                attempt = max(1, attempt)  # a pre-016 claim used the original bot:<id> key
                job = db.execute("SELECT state FROM curator_job WHERE tenant_slug=? AND batch_key=?",
                                 (slug, _job_key(batch_id, attempt))).fetchone()
                if job is not None and job["state"] not in ("failed", "done"):
                    continue
                slot = db.execute("SELECT 1 FROM slot WHERE tenant_slug=? AND id=?",
                                  (slug, slot_id_for(slug, _job_key(batch_id, 1), 0))).fetchone()
                if slot is not None:
                    close(batch_id, "done", "")
                    continue
                if attempt >= MAX_BOT_ATTEMPTS:
                    error = f"no slot after {attempt} curator attempts"
                    close(batch_id, "failed", error)
            if error is None and enqueue:
                issue = batch_media_issue(db, batch_id)
                if issue is not None and issue != "batch_needs_media":
                    close(batch_id, "skipped", issue)
                    continue
                items = db.execute("""SELECT kind,asset_id,media_error FROM ingress_update
                    WHERE tenant_slug=? AND batch_id=? AND kind IN ('media','voice')
                    ORDER BY ts,update_id""", (slug, batch_id)).fetchall()
                if any(not item["asset_id"] and not item["media_error"] for item in items):
                    continue
                media = [item["asset_id"] for item in items if item["kind"] == "media" and item["asset_id"]]
                if not media:
                    close(batch_id, "skipped", "no usable photo or video")
                    continue
                notes = batch_notes(db, slug, batch_id)
                if notes is None:
                    continue
                try:
                    job_id = runner.enqueue(_job_key(batch_id, attempt + 1), media, notes=notes)
                except ValueError as exc:
                    error = str(exc)
                    close(batch_id, "failed", error)
                else:
                    db.execute("""UPDATE bot_batch SET claimed_at=coalesce(claimed_at,?),curator_attempt=?
                                  WHERE tenant_slug=? AND batch_id=?""",
                               (stamp(runner.clock()), attempt + 1, slug, batch_id))
                    queued.append(job_id)
        if error is not None:
            on_error(f"bot batch {batch_id} failed: {error}")
    return queued
