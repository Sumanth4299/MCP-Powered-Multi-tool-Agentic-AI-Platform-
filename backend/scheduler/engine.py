from datetime import datetime, timedelta, timezone
import logging
import uuid

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import and_, delete, false, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.database import async_session_factory
from backend.models.reminder import InAppNotification, Reminder, ReminderStatus
from backend.models.task import Task
from backend.scheduler.notifications import NotificationDispatcher

logger = logging.getLogger("scheduler")
logging.basicConfig(level=logging.INFO)

settings = get_settings()

scheduler = AsyncIOScheduler()


async def process_due_reminders(is_startup_recovery: bool = False) -> int:
    """
    Core polling worker:
    1. Selects due reminders atomically.
    2. Uses status transition from SCHEDULED -> PROCESSING to ensure idempotency.
    3. Triggers notifications and marks status as SENT.
    """
    now_utc = datetime.now(timezone.utc)
    processed_count = 0

    async with async_session_factory() as db:
        # Atomic selection: filter status=SCHEDULED and scheduled_at <= now
        stmt = (
            select(Reminder, Task)
            .join(Task, Reminder.task_id == Task.id)
            .where(
                and_(
                    Reminder.status == ReminderStatus.SCHEDULED,
                    Reminder.scheduled_at <= now_utc,
                    Task.deleted_at.is_(None),
                )
            )
            .with_for_update(skip_locked=True)
        )
        result = await db.execute(stmt)
        records = result.all()

        if not records:
            return 0

        for reminder, task in records:
            try:
                # Mark as processing immediately
                reminder.status = ReminderStatus.PROCESSING
                await db.flush()

                # Dispatch notification
                success = await NotificationDispatcher.dispatch(
                    db=db,
                    reminder=reminder,
                    task=task,
                    is_catchup=is_startup_recovery,
                )

                if success:
                    reminder.status = ReminderStatus.SENT
                    reminder.sent_at = datetime.now(timezone.utc)
                    processed_count += 1
                else:
                    reminder.status = ReminderStatus.FAILED
                    reminder.retry_count += 1

            except Exception as e:
                logger.error(f"Failed processing reminder {reminder.id}: {str(e)}", exc_info=True)
                reminder.status = ReminderStatus.FAILED
                reminder.retry_count += 1

        await db.commit()

    if processed_count > 0:
        mode_str = "RECOVERY" if is_startup_recovery else "POLL"
        logger.info(f"[{mode_str}] Dispatched {processed_count} due reminder(s).")

    return processed_count


async def purge_expired_tasks() -> dict[str, int]:
    """
    Tasks are retained by default. Hard-delete only when TASK_RETENTION_DAYS is greater than zero,
    together with its reminders, and clear in-app notifications past the same age.

    "Older" means `created_at` before the cutoff. Safety rule (TASK_RETENTION_KEEP_FUTURE_DUE,
    on by default): a task whose due date is still in the future is kept, otherwise
    "dentist on the 20th" would vanish before the 20th. It is removed by the first sweep after
    its due date passes. Set the option to false for a strict age-only rule.

    Notifications have no link to a task, so they use NOTIFICATION_RETENTION_DAYS.
    Conversations and user accounts are never touched.
    """
    now = datetime.now(timezone.utc)
    task_retention_enabled = settings.TASK_RETENTION_DAYS > 0
    cutoff = now - timedelta(days=settings.TASK_RETENTION_DAYS) if task_retention_enabled else now

    expired = Task.created_at < cutoff if task_retention_enabled else false()
    if settings.TASK_RETENTION_KEEP_FUTURE_DUE:
        expired = and_(expired, or_(Task.due_at.is_(None), Task.due_at < now))

    async with async_session_factory() as db:
        # Reminders first (explicit, so it does not depend on SQLite's FK cascade being enabled)
        reminders = await db.execute(
            delete(Reminder)
            .where(Reminder.task_id.in_(select(Task.id).where(expired)))
            .execution_options(synchronize_session=False)
        )
        tasks = await db.execute(
            delete(Task).where(expired).execution_options(synchronize_session=False)
        )
        notifications = await db.execute(
            delete(InAppNotification)
            .where(InAppNotification.created_at < now - timedelta(days=settings.NOTIFICATION_RETENTION_DAYS))
            .execution_options(synchronize_session=False)
        )
        await db.commit()

    counts = {
        "tasks": tasks.rowcount or 0,
        "reminders": reminders.rowcount or 0,
        "notifications": notifications.rowcount or 0,
    }
    if any(counts.values()):
        logger.info(
            "Retention purge (older than %s days): removed %s task(s), %s reminder(s), %s notification(s).",
            settings.TASK_RETENTION_DAYS, counts["tasks"], counts["reminders"], counts["notifications"],
        )
    return counts


async def run_startup_recovery() -> None:
    """
    Run on application boot:
    Recovers any reminders that fell due while the server was down or restarting.
    """
    logger.info("Initializing Scheduler Startup Recovery scan...")
    # Reset any leftover orphaned 'PROCESSING' states from a sudden crash back to SCHEDULED
    async with async_session_factory() as db:
        reset_stmt = (
            update(Reminder)
            .where(Reminder.status == ReminderStatus.PROCESSING)
            .values(status=ReminderStatus.SCHEDULED)
        )
        await db.execute(reset_stmt)
        await db.commit()

    # Process all overdue reminders immediately as catch-up alerts
    recovered = await process_due_reminders(is_startup_recovery=True)
    logger.info(f"Scheduler Startup Recovery complete. Processed {recovered} missed reminder(s).")


def start_scheduler() -> AsyncIOScheduler:
    """Registers periodic polling job and boots APScheduler."""
    if not scheduler.running:
        scheduler.add_job(
            process_due_reminders,
            trigger="interval",
            seconds=30,
            id="poll_due_reminders",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            kwargs={"is_startup_recovery": False},
        )
        # Daily retention sweep at 03:30 server time. (The app also sweeps once at startup,
        # because a desktop PC is often switched off at 03:30.)
        scheduler.add_job(
            purge_expired_tasks,
            trigger="cron",
            hour=3,
            minute=30,
            id="purge_expired_tasks",
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=3600,
        )
        scheduler.start()
        logger.info("AsyncIOScheduler started (30s reminder polling + daily task purge at 03:30).")
    return scheduler


def stop_scheduler() -> None:
    """Graceful shutdown for background worker."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("AsyncIOScheduler shutdown.")