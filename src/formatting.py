from __future__ import annotations

from datetime import tzinfo

from src.max_client import inline_keyboard
from src.storage import Lesson

RSVP_LABELS = {
    "pending": "⏳ Ожидает ответа",
    "confirmed": "✅ Придёт",
    "declined": "❌ Не сможет",
}


def format_offset(minutes: int) -> str:
    """Format reminder lead time in Russian."""
    if minutes <= 0:
        return "прямо сейчас"
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"через {days} дн."
    if minutes % 60 == 0:
        hours = minutes // 60
        if hours == 1:
            return "через 1 час"
        if 2 <= hours <= 4:
            return f"через {hours} часа"
        return f"через {hours} часов"
    return f"через {minutes} мин."


def format_student_reminder(lesson: Lesson, offset_minutes: int, tz: tzinfo) -> tuple[str, list[dict]]:
    """Build reminder text and inline keyboard for a student."""
    local_start = lesson.starts_at.astimezone(tz)
    lines = [
        f"🔔 **Напоминание о занятии** ({format_offset(offset_minutes)})",
        f"📚 **{lesson.title}**",
        f"🕒 {local_start.strftime('%d.%m.%Y в %H:%M')} (длительность: {lesson.duration_minutes} мин.)",
        f"👨‍🏫 Преподаватель: {lesson.author_name}",
    ]
    if lesson.meeting_link:
        lines.append(f"🔗 Ссылка: {lesson.meeting_link}")
    if lesson.notes:
        lines.append(f"📝 {lesson.notes}")
    lines.append("\nПодтвердите, пожалуйста, участие:")

    buttons: list[list[dict[str, str]]] = [
        [
            {"text": "✅ Приду", "payload": f"rsvp:confirm:{lesson.id}"},
            {"text": "❌ Не смогу", "payload": f"rsvp:decline:{lesson.id}"},
        ]
    ]
    if lesson.meeting_link:
        buttons.append([{"text": "🔗 Открыть занятие", "url": lesson.meeting_link}])
    return "\n".join(lines), [inline_keyboard(buttons)]


def format_author_reminder(lesson: Lesson, offset_minutes: int, tz: tzinfo) -> tuple[str, list[dict]]:
    """Build reminder text for the lesson author with student RSVP summary."""
    local_start = lesson.starts_at.astimezone(tz)
    lines = [
        f"📢 **Напоминание автору занятия** ({format_offset(offset_minutes)})",
        f"📚 **{lesson.title}** (#{lesson.id})",
        f"🕒 {local_start.strftime('%d.%m.%Y в %H:%M')} ({lesson.duration_minutes} мин.)",
    ]
    if lesson.meeting_link:
        lines.append(f"🔗 Ссылка: {lesson.meeting_link}")

    if lesson.students:
        lines.append("\n👥 **Ученики:**")
        for st in lesson.students:
            badge = RSVP_LABELS.get(st.rsvp_status, st.rsvp_status)
            lines.append(f"• {st.name} — {badge}")
    else:
        lines.append("\n👥 Ученики пока не назначены.")

    attachments: list[dict] = []
    if lesson.meeting_link:
        attachments.append(
            inline_keyboard([[{"text": "🔗 Перейти к занятию", "url": lesson.meeting_link}]])
        )
    return "\n".join(lines), attachments
