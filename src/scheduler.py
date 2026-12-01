from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone, tzinfo

from src.formatting import format_author_reminder, format_student_reminder
from src.max_client import MaxApiError, MaxClient
from src.storage import Lesson, Storage

logger = logging.getLogger(__name__)


async def send_lesson_reminder(
    client: MaxClient,
    lesson: Lesson,
    offset_minutes: int,
    tz: tzinfo,
) -> tuple[int, int]:
    """Send reminder to all enrolled students and the lesson author.

    Returns (sent_count, failed_count).
    """
    sent = 0
    failed = 0

    student_text, student_attachments = format_student_reminder(lesson, offset_minutes, tz)
    for student in lesson.students:
        try:
            await client.send_message(
                student_text,
                user_id=student.student_id,
                attachments=student_attachments,
            )
            sent += 1
        except MaxApiError as exc:
            failed += 1
            logger.warning(
                "Failed to send reminder for lesson %s to student %s: %s",
                lesson.id,
                student.student_id,
                exc,
            )

    author_text, author_attachments = format_author_reminder(lesson, offset_minutes, tz)
    try:
        await client.send_message(
            author_text,
            user_id=lesson.author_id,
            attachments=author_attachments or None,
        )
        sent += 1
    except MaxApiError as exc:
        failed += 1
        logger.warning(
            "Failed to send reminder for lesson %s to author %s: %s",
            lesson.id,
            lesson.author_id,
            exc,
        )

    return sent, failed


async def dispatch_due_reminders(
    storage: Storage,
    client: MaxClient,
    tz: tzinfo,
    now_utc: datetime | None = None,
) -> int:
    """Process all due reminders and mark them as sent. Returns number of reminders processed."""
    now = now_utc or datetime.now(timezone.utc)
    due_list = storage.get_due_reminders(now)
    processed = 0

    for due in due_list:
        sent, failed = await send_lesson_reminder(client, due.lesson, due.offset_minutes, tz)
        if sent > 0 or (len(due.lesson.students) == 0 and failed == 0):
            storage.mark_reminder_sent(due.reminder_id, now)
            processed += 1
        elif failed > 0:
            logger.error(
                "Reminder %s for lesson %s failed for all recipients; will retry on next poll.",
                due.reminder_id,
                due.lesson_id,
            )
    return processed


async def run_reminder_loop(
    storage: Storage,
    client: MaxClient,
    tz: tzinfo,
    poll_interval: int,
    stop_event: asyncio.Event,
) -> None:
    """Periodically check and send due reminders until stop_event is set."""
    logger.info("Reminder scheduler started (interval=%ss)", poll_interval)
    while not stop_event.is_set():
        try:
            count = await dispatch_due_reminders(storage, client, tz)
            if count:
                logger.info("Dispatched %d due reminder(s)", count)
        except Exception:
            logger.exception("Unexpected error in reminder loop")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
        except TimeoutError:
            continue
