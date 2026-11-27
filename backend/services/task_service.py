from datetime import datetime, timedelta, timezone
import difflib
import re
import uuid

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.models.reminder import Reminder, ReminderStatus
from backend.models.task import Task, TaskPriority, TaskStatus
from backend.schemas.task import TaskCreate, TaskUpdate


def normalize_title(title: str) -> str:
    """Lower-case, strip punctuation, collapse whitespace: 'Buy  MILK!!' -> 'buy milk'."""
    return " ".join(re.sub(r"[^\w\s]", " ", title.lower()).split())


def titles_are_similar(a: str, b: str, threshold: float = 0.85) -> bool:
    """True when two titles are the same after normalising, or at least `threshold` alike."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return False
    return na == nb or difflib.SequenceMatcher(None, na, nb).ratio() >= threshold


class TaskService:
    """
    Domain service for task lifecycle.
    Automatically maintains durable reminder schedules when tasks specify due_at.
    """

    @staticmethod
    async def create_task(
        db: AsyncSession,
        user_id: uuid.UUID,
        data: TaskCreate,
    ) -> Task:
        now = datetime.now(timezone.utc)
        completed_at = now if data.status == TaskStatus.COMPLETED else None

        task = Task(
            user_id=user_id,
            title=data.title.strip(),
            description=data.description.strip() if data.description else None,
            due_at=data.due_at,
            priority=data.priority,
            status=data.status,
            source=data.source.strip().lower(),
            completed_at=completed_at,
        )
        db.add(task)
        await db.flush()  # Generate task.id before creating reminder

        # Durable reminder scheduling:
        # Default policy: trigger reminder 15 minutes before due_at (or at due_at if tight window)
        if task.due_at and task.status != TaskStatus.COMPLETED:
            target_scheduled = task.due_at - timedelta(minutes=15)
            # If 15 minutes before is already in the past, schedule for due_at
            if target_scheduled <= now:
                target_scheduled = task.due_at

            reminder = Reminder(
                task_id=task.id,
                user_id=user_id,
                scheduled_at=target_scheduled,
                status=ReminderStatus.SCHEDULED,
            )
            db.add(reminder)

        await db.commit()
        await db.refresh(task)
        return task

    @staticmethod
    async def find_conflict(
        db: AsyncSession,
        user_id: uuid.UUID,
        title: str,
        due_at: datetime | None,
        similarity_threshold: float = 0.85,
    ) -> tuple[Task, str] | None:
        """Look for a LIVE task of this user that a new task would duplicate.

        Live = not soft-deleted and not completed (finishing "buy milk" yesterday must not block
        "buy milk" today). Returns ``(existing_task, reason)`` where reason is:

        * ``"same_time"``     - another live task is due at exactly `due_at`
        * ``"similar_title"`` - a live task has a highly similar title (see `titles_are_similar`)

        A missing `due_at` never matches by time: SQL would otherwise compare "IS NULL" and report
        every undated task as a conflict.
        """
        live = and_(
            Task.user_id == user_id,
            Task.deleted_at.is_(None),
            Task.status != TaskStatus.COMPLETED,
        )

        if due_at is not None:
            result = await db.execute(
                select(Task).where(live, Task.due_at == due_at).order_by(Task.created_at.asc()).limit(1)
            )
            same_time = result.scalar_one_or_none()
            if same_time is not None:
                return same_time, "same_time"

        # Titles are compared in Python (fuzzy matching is not expressible in portable SQL).
        # A user's live task list is small; cap the scan anyway.
        result = await db.execute(select(Task).where(live).order_by(Task.created_at.desc()).limit(500))
        for candidate in result.scalars().all():
            if titles_are_similar(title, candidate.title, similarity_threshold):
                return candidate, "similar_title"
        return None

    @staticmethod
    async def complete_task(
        db: AsyncSession,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
    ) -> Task | None:
        stmt = select(Task).where(
            and_(
                Task.id == task_id,
                Task.user_id == user_id,
                Task.deleted_at.is_(None),
            )
        )
        res = await db.execute(stmt)
        task = res.scalar_one_or_none()
        if not task:
            return None

        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now(timezone.utc)

        # Cancel any pending scheduled reminders when task is marked complete
        cancel_stmt = (
            update(Reminder)
            .where(
                and_(
                    Reminder.task_id == task.id,
                    Reminder.status == ReminderStatus.SCHEDULED,
                )
            )
            .values(status=ReminderStatus.CANCELLED)
        )
        await db.execute(cancel_stmt)
        await db.commit()
        await db.refresh(task)
        return task

    @staticmethod
    async def delete_task(
        db: AsyncSession,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
    ) -> bool:
        stmt = select(Task).where(
            and_(
                Task.id == task_id,
                Task.user_id == user_id,
                Task.deleted_at.is_(None),
            )
        )
        res = await db.execute(stmt)
        task = res.scalar_one_or_none()
        if not task:
            return False

        task.deleted_at = datetime.now(timezone.utc)

        # Cancel scheduled reminders on soft delete
        cancel_stmt = (
            update(Reminder)
            .where(
                and_(
                    Reminder.task_id == task.id,
                    Reminder.status == ReminderStatus.SCHEDULED,
                )
            )
            .values(status=ReminderStatus.CANCELLED)
        )
        await db.execute(cancel_stmt)
        await db.commit()
        return True

    @staticmethod
    async def list_tasks(
        db: AsyncSession,
        user_id: uuid.UUID,
        status: TaskStatus | None = None,
        priority: TaskPriority | None = None,
        search: str | None = None,
    ) -> list[Task]:
        conditions = [Task.user_id == user_id, Task.deleted_at.is_(None)]
        if status:
            conditions.append(Task.status == status)
        if priority:
            conditions.append(Task.priority == priority)
        if search:
            s = f"%{search.strip()}%"
            conditions.append(or_(Task.title.ilike(s), Task.description.ilike(s)))

        stmt = select(Task).where(and_(*conditions)).order_by(Task.due_at.asc().nulls_last())
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_task(db: AsyncSession, user_id: uuid.UUID, task_id: uuid.UUID) -> Task | None:
        stmt = select(Task).where(
            and_(Task.id == task_id, Task.user_id == user_id, Task.deleted_at.is_(None))
        )
        res = await db.execute(stmt)
        return res.scalar_one_or_none()

    @staticmethod
    async def update_task(
        db: AsyncSession,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
        data: TaskUpdate,
    ) -> Task | None:
        task = await TaskService.get_task(db, user_id=user_id, task_id=task_id)
        if not task:
            return None

        patch = data.model_dump(exclude_unset=True)
        # Columns that are NOT NULL must never be overwritten with None
        # (clients may send explicit nulls). Only due_at/description may be cleared.
        for field in ("title", "priority", "status", "source"):
            if field in patch and patch[field] is None:
                del patch[field]
        if isinstance(patch.get("title"), str):
            patch["title"] = patch["title"].strip() or task.title

        for k, v in patch.items():
            setattr(task, k, v)

        now = datetime.now(timezone.utc)

        if patch.get("status") == TaskStatus.COMPLETED and task.completed_at is None:
            task.completed_at = now
        elif "status" in patch and patch["status"] != TaskStatus.COMPLETED:
            task.completed_at = None

        if "due_at" in patch:
            pending = await db.execute(
                select(Reminder).where(
                    and_(
                        Reminder.task_id == task.id,
                        Reminder.status == ReminderStatus.SCHEDULED,
                    )
                )
            )
            reminders = list(pending.scalars().all())
            new_due = patch["due_at"]

            if new_due is None:
                # Deadline removed -> nothing left to remind about.
                for reminder in reminders:
                    reminder.status = ReminderStatus.CANCELLED
            else:
                target_scheduled = new_due - timedelta(minutes=15)
                if target_scheduled <= now:
                    target_scheduled = new_due
                if reminders:
                    for reminder in reminders:
                        reminder.scheduled_at = target_scheduled
                elif task.status != TaskStatus.COMPLETED:
                    # Task had no deadline before, so no reminder existed yet.
                    db.add(
                        Reminder(
                            task_id=task.id,
                            user_id=user_id,
                            scheduled_at=target_scheduled,
                            status=ReminderStatus.SCHEDULED,
                        )
                    )

        if task.status == TaskStatus.COMPLETED:
            await db.execute(
                update(Reminder)
                .where(
                    and_(
                        Reminder.task_id == task.id,
                        Reminder.status == ReminderStatus.SCHEDULED,
                    )
                )
                .values(status=ReminderStatus.CANCELLED)
            )

        await db.commit()
        await db.refresh(task)
        return task