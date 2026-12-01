from __future__ import annotations

import base64
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any

from src.formatting import RSVP_LABELS, format_offset
from src.max_client import MaxApiError, MaxClient, inline_keyboard
from src.scheduler import send_lesson_reminder
from src.storage import Lesson, Storage, User

logger = logging.getLogger(__name__)

REMINDER_PRESETS = [
    (1440, "24 часа"),
    (120, "2 часа"),
    (60, "1 час"),
    (30, "30 мин"),
    (15, "15 мин"),
    (5, "5 мин"),
]

TIME_SLOTS = ["10:00", "12:00", "14:00", "16:00", "18:00", "19:00", "20:00", "21:00"]


def _extract_user_info(raw: dict[str, Any]) -> tuple[int, str, str | None]:
    user_id = int(raw["user_id"])
    name = raw.get("name")
    if not name:
        first = raw.get("first_name", "")
        last = raw.get("last_name", "")
        name = f"{first} {last}".strip()
    if not name:
        name = raw.get("username") or f"User {user_id}"
    username = raw.get("username")
    return user_id, name, username


def parse_local_datetime(text: str, tz: tzinfo) -> datetime:
    """Parse 'YYYY-MM-DD HH:MM' or 'DD.MM.YYYY HH:MM' in bot timezone and return UTC."""
    cleaned = text.strip()
    for fmt in ("%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            naive = datetime.strptime(cleaned, fmt)
            return naive.replace(tzinfo=tz).astimezone(timezone.utc)
        except ValueError:
            continue
    raise ValueError("Неверный формат даты. Используйте `ГГГГ-ММ-ДД ЧЧ:ММ` или `ДД.ММ.ГГГГ ЧЧ:ММ`.")


def parse_local_date(text: str, tz: tzinfo) -> str:
    """Parse 'YYYY-MM-DD' or 'DD.MM.YYYY' and return 'YYYY-MM-DD'."""
    cleaned = text.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(cleaned, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError("Неверный формат даты. Используйте `ГГГГ-ММ-ДД` или `ДД.ММ.ГГГГ`.")


@dataclass
class WizardState:
    step: str
    data: dict[str, Any] = field(default_factory=dict)


class UpdateHandler:
    """Routes MAX Bot API updates to command, wizard, and callback handlers."""

    def __init__(
        self,
        storage: Storage,
        client: MaxClient,
        tz: tzinfo,
        default_reminder_minutes: list[int],
        bot_username: str | None = None,
        author_password: str = "dsn83zs199",
    ) -> None:
        self._storage = storage
        self._client = client
        self._tz = tz
        self._fallback_reminders = default_reminder_minutes
        self._bot_username = bot_username or "se15225472_bot"
        self._author_password = author_password
        self._wizards: dict[int, WizardState] = {}

    def _miniapp_students_url(self) -> str:
        """Build a MAX Mini App deep link carrying all registered students."""
        students = self._storage.list_users(role="student")
        items: list[dict[str, Any]] = []
        for s in students:
            candidate = items + [{"id": s.user_id, "n": s.name[:40]}]
            encoded = base64.urlsafe_b64encode(
                json.dumps(candidate, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).decode("ascii").rstrip("=")
            if len(encoded) > 490:
                break
            items = candidate
        b64 = base64.urlsafe_b64encode(
            json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).decode("ascii").rstrip("=")
        return f"https://max.ru/{self._bot_username}?startapp=stu_{b64}"

    def _active_reminders(self) -> list[int]:
        return self._storage.get_default_reminders(self._fallback_reminders)

    async def handle_update(self, update: dict[str, Any]) -> None:
        update_type = update.get("update_type")
        if update_type == "bot_started":
            raw_user = update.get("user")
            if raw_user:
                user_id, name, username = _extract_user_info(raw_user)
                user = self._storage.upsert_user(user_id, name, username)
                payload = (update.get("payload") or "").strip()
                if payload:
                    await self._handle_start_payload(user, payload)
                else:
                    await self._send_welcome(user)
            return

        if update_type == "message_created":
            await self._handle_message(update.get("message") or {})
            return

        if update_type == "message_callback":
            await self._handle_callback(update.get("callback") or {})
            return

    async def _handle_start_payload(self, user: User, payload: str) -> None:
        """Handle deep-link payloads sent directly from the MAX Mini App."""
        if payload == "lessons":
            await self._send_lessons_list(user)
            return

        if payload == "sync_students":
            if user.role != "author":
                await self._prompt_author_password(user)
                return
            await self._send_students_list(user)
            return

        if payload.startswith("rem_"):
            raw_offsets = [int(x) for x in payload[4:].split("_") if x.isdigit()]
            if raw_offsets:
                updated = self._storage.set_default_reminders(raw_offsets)
                labels = ", ".join(format_offset(m) for m in updated)
                await self._client.send_message(
                    f"⚙️ Напоминания обновлены: **{labels}**",
                    user_id=user.user_id,
                )
                return

        if payload.startswith("add_"):
            b64 = payload[4:]
            padded = b64 + "=" * (-len(b64) % 4)
            try:
                data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                starts_at = parse_local_datetime(data["d"], self._tz)
            except Exception:
                await self._client.send_message(
                    "Не удалось прочитать данные занятия из мини-приложения.",
                    user_id=user.user_id,
                )
                return

            if user.role != "author":
                await self._prompt_author_password(user)
                return

            student_ids, err = self._resolve_student_ids(str(data.get("s") or "all"))
            if err:
                await self._client.send_message(err, user_id=user.user_id)
                return

            offsets = data.get("r")
            if isinstance(offsets, list) and offsets:
                self._storage.set_default_reminders([int(x) for x in offsets])

            await self._finalize_lesson(
                author=user,
                title=str(data.get("t") or "Занятие").strip(),
                starts_at=starts_at,
                duration_minutes=max(5, int(data.get("m") or 60)),
                student_ids=student_ids,
                meeting_link=(str(data["l"]).strip() if data.get("l") else None),
                client_key=(str(data["c"]).strip() if data.get("c") else None),
            )
            return

        if payload.startswith("del_"):
            if user.role != "author":
                await self._prompt_author_password(user)
                return
            client_key = payload[4:].strip()
            lesson = self._storage.get_lesson_by_client_key(client_key)
            if lesson is None or lesson.status == "cancelled":
                await self._client.send_message("Занятие уже удалено или не найдено.", user_id=user.user_id)
                return
            await self._handle_cancel_lesson(user, str(lesson.id))
            return

        if payload.startswith("ed_"):
            if user.role != "author":
                await self._prompt_author_password(user)
                return
            client_key = payload[3:].strip()
            lesson = self._storage.get_lesson_by_client_key(client_key)
            if lesson is None or lesson.status == "cancelled":
                await self._send_lessons_list(user)
                return
            await self._send_edit_menu(user, lesson)
            return

        if payload.startswith("edit_"):
            b64 = payload[5:]
            padded = b64 + "=" * (-len(b64) % 4)
            try:
                data = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
                lesson_id = int(data["id"])
                starts_at = parse_local_datetime(data["d"], self._tz) if data.get("d") else None
            except Exception:
                await self._client.send_message(
                    "Не удалось прочитать изменения занятия из мини-приложения.",
                    user_id=user.user_id,
                )
                return

            if user.role != "author":
                await self._prompt_author_password(user)
                return

            lesson = self._storage.get_lesson(lesson_id)
            if lesson is None or lesson.author_id != user.user_id:
                await self._client.send_message(f"Занятие #{lesson_id} не найдено.", user_id=user.user_id)
                return

            offsets = [int(x) for x in data["r"]] if isinstance(data.get("r"), list) and data["r"] else None
            updated = self._storage.update_lesson(
                lesson_id,
                title=(str(data["t"]).strip() if data.get("t") else None),
                starts_at=starts_at,
                duration_minutes=(max(5, int(data["m"])) if data.get("m") else None),
                meeting_link=(str(data["l"]).strip() if "l" in data else None),
                reminder_offsets_minutes=offsets,
            )
            if updated:
                await self._send_lesson_updated(updated)
            return

        await self._send_welcome(user)

    async def _handle_message(self, message: dict[str, Any]) -> None:
        sender = message.get("sender") or {}
        if not sender or "user_id" not in sender:
            return
        user_id, name, username = _extract_user_info(sender)
        user = self._storage.upsert_user(user_id, name, username)

        body = message.get("body") or {}
        text = (body.get("text") or "").strip()
        if not text:
            return

        if text.startswith("/"):
            await self._handle_command(user, text)
            return

        if user.user_id in self._wizards:
            await self._handle_wizard_step(user, text)
            return

        await self._send_welcome(user)

    async def _handle_command(self, user: User, text: str) -> None:
        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@")[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd == "/cancel":
            if self._wizards.pop(user.user_id, None) is not None:
                await self._client.send_message("❌ Действие отменено.", user_id=user.user_id)
            else:
                await self._client.send_message("Нет активного действия для отмены.", user_id=user.user_id)
            return

        if cmd in ("/start", "/menu"):
            self._wizards.pop(user.user_id, None)
            await self._send_welcome(user)
            return

        if cmd == "/help":
            await self._send_help(user)
            return

        if cmd == "/role":
            if arg == "author":
                await self._prompt_author_password(user)
            elif arg == "student":
                await self._prompt_student_fullname(user)
            else:
                await self._client.send_message(
                    "Укажите роль: `/role author` (автор занятий) или `/role student` (ученик).",
                    user_id=user.user_id,
                )
            return

        if cmd == "/settings":
            await self._send_reminder_settings(user)
            return

        if cmd == "/students":
            await self._send_students_list(user)
            return

        if cmd == "/lessons":
            await self._send_lessons_list(user)
            return

        if cmd == "/add_lesson":
            await self._start_or_parse_add_lesson(user, arg)
            return

        if cmd == "/cancel_lesson":
            await self._handle_cancel_lesson(user, arg)
            return

        if cmd == "/edit_lesson":
            await self._handle_edit_lesson_cmd(user, arg)
            return

        if cmd == "/remind_test":
            await self._handle_remind_test(user, arg)
            return

        await self._client.send_message(
            "Неизвестная команда. Отправьте /help для списка команд.",
            user_id=user.user_id,
        )

    async def _handle_callback(self, callback: dict[str, Any]) -> None:
        callback_id = callback.get("callback_id")
        raw_user = callback.get("user") or {}
        payload = callback.get("payload") or ""
        if not callback_id or "user_id" not in raw_user:
            return

        user_id, name, username = _extract_user_info(raw_user)
        user = self._storage.upsert_user(user_id, name, username)

        if payload.startswith("role:"):
            new_role = payload.split(":", 1)[1]
            if new_role == "author":
                await self._client.answer_callback(callback_id, notification="Требуется пароль")
                await self._prompt_author_password(user)
                return
            if new_role == "student":
                await self._client.answer_callback(callback_id, notification="Введите имя и фамилию")
                await self._prompt_student_fullname(user)
                return

        if payload == "cmd:lessons":
            await self._client.answer_callback(callback_id)
            await self._send_lessons_list(user)
            return

        if payload == "cmd:students":
            await self._client.answer_callback(callback_id)
            await self._send_students_list(user)
            return

        if payload == "cmd:add_lesson":
            await self._client.answer_callback(callback_id)
            await self._start_or_parse_add_lesson(user, "")
            return

        if payload == "cmd:settings":
            await self._client.answer_callback(callback_id)
            await self._send_reminder_settings(user)
            return

        if payload.startswith("rem:toggle:"):
            await self._handle_toggle_reminder(callback_id, user, payload)
            return

        if payload.startswith("wiz:"):
            await self._handle_wizard_callback(callback_id, user, payload)
            return

        if payload.startswith("edit:"):
            await self._handle_edit_callback(callback_id, user, payload)
            return

        if payload.startswith("rsvp:"):
            await self._handle_rsvp_callback(callback_id, user, payload)
            return

        await self._client.answer_callback(callback_id, notification="Действие не распознано")

    async def _handle_toggle_reminder(self, callback_id: str, user: User, payload: str) -> None:
        if user.role != "author":
            await self._client.answer_callback(callback_id, notification="Доступно только авторам")
            return
        try:
            minutes = int(payload.split(":")[2])
        except (IndexError, ValueError):
            await self._client.answer_callback(callback_id, notification="Ошибка параметра")
            return

        current = self._active_reminders()
        if minutes in current:
            if len(current) == 1:
                await self._client.answer_callback(callback_id, notification="Должно остаться хотя бы одно напоминание")
                return
            current.remove(minutes)
        else:
            current.append(minutes)
        updated = self._storage.set_default_reminders(current)
        await self._client.answer_callback(callback_id, notification="Настройки сохранены")
        text, attachments = self._build_reminder_settings_message(updated)
        await self._client.send_message(text, user_id=user.user_id, attachments=attachments)

    def _build_reminder_settings_message(self, active: list[int]) -> tuple[str, list[dict]]:
        active_labels = ", ".join(format_offset(m) for m in active)
        rows: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for minutes, label in REMINDER_PRESETS:
            mark = "☑️" if minutes in active else "☐"
            row.append({"text": f"{mark} {label}", "payload": f"rem:toggle:{minutes}"})
            if len(row) == 2:
                rows.append(row)
                row = []
        if row:
            rows.append(row)
        text = (
            "⚙️ **Настройка напоминаний по умолчанию**\n"
            f"Сейчас включены: **{active_labels}**\n\n"
            "Нажмите на интервал, чтобы включить или выключить его:"
        )
        return text, [inline_keyboard(rows)]

    async def _send_reminder_settings(self, user: User) -> None:
        if user.role != "author":
            await self._client.send_message(
                "Настройка напоминаний доступна авторам занятий (`/role author`).",
                user_id=user.user_id,
            )
            return
        text, attachments = self._build_reminder_settings_message(self._active_reminders())
        await self._client.send_message(text, user_id=user.user_id, attachments=attachments)

    async def _handle_wizard_callback(self, callback_id: str, user: User, payload: str) -> None:
        state = self._wizards.get(user.user_id)
        if state is None:
            await self._client.answer_callback(callback_id, notification="Мастер создания не активен")
            return

        if payload.startswith("wiz:date:") and state.step == "date":
            date_str = payload.split(":", 2)[2]
            state.data["date"] = date_str
            state.step = "time"
            await self._client.answer_callback(callback_id, notification=f"Дата: {date_str}")
            await self._prompt_time_step(user)
            return

        if payload.startswith("wiz:time:") and state.step == "time":
            time_str = payload.split(":", 2)[2]
            try:
                state.data["starts_at"] = parse_local_datetime(f"{state.data['date']} {time_str}", self._tz)
            except ValueError as exc:
                await self._client.answer_callback(callback_id, notification=str(exc))
                return
            state.step = "duration"
            await self._client.answer_callback(callback_id, notification=f"Время: {time_str}")
            await self._prompt_duration_step(user)
            return

        if payload.startswith("wiz:dur:") and state.step == "duration":
            minutes = int(payload.split(":", 2)[2])
            state.data["duration"] = minutes
            state.step = "students"
            state.data.setdefault("selected_students", [])
            await self._client.answer_callback(callback_id, notification=f"{minutes} мин.")
            await self._prompt_students_step(user, state)
            return

        if payload.startswith("wiz:stu:") and state.step == "students":
            action = payload.split(":", 2)[2]
            if action == "all":
                all_ids = [s.user_id for s in self._storage.list_users(role="student")]
                state.data["student_ids"] = all_ids
                state.step = "link"
                await self._client.answer_callback(callback_id, notification=f"Выбрано: {len(all_ids)}")
                await self._prompt_link_step(user)
                return
            if action == "done":
                selected = state.data.get("selected_students", [])
                state.data["student_ids"] = selected
                state.step = "link"
                await self._client.answer_callback(callback_id, notification=f"Выбрано: {len(selected)}")
                await self._prompt_link_step(user)
                return
            sid = int(action)
            selected = state.data.setdefault("selected_students", [])
            if sid in selected:
                selected.remove(sid)
            else:
                selected.append(sid)
            await self._client.answer_callback(callback_id)
            await self._prompt_students_step(user, state)
            return

        if payload == "wiz:link:skip" and state.step == "link":
            data = state.data
            self._wizards.pop(user.user_id, None)
            await self._client.answer_callback(callback_id, notification="Занятие создаётся...")
            await self._finalize_lesson(
                author=user,
                title=data["title"],
                starts_at=data["starts_at"],
                duration_minutes=data["duration"],
                student_ids=data["student_ids"],
                meeting_link=None,
            )
            return

        await self._client.answer_callback(callback_id, notification="Шаг уже завершён")

    async def _handle_rsvp_callback(self, callback_id: str, user: User, payload: str) -> None:
        parts = payload.split(":")
        if len(parts) != 3:
            await self._client.answer_callback(callback_id, notification="Некорректные данные")
            return
        _, action, lesson_id_str = parts
        try:
            lesson_id = int(lesson_id_str)
        except ValueError:
            await self._client.answer_callback(callback_id, notification="Некорректный ID занятия")
            return

        status = "confirmed" if action == "confirm" else "declined"
        updated = self._storage.set_rsvp(lesson_id, user.user_id, status)
        if not updated:
            await self._client.answer_callback(callback_id, notification="Вы не записаны на это занятие")
            return

        lesson = self._storage.get_lesson(lesson_id)
        badge = RSVP_LABELS[status]
        await self._client.answer_callback(callback_id, notification=f"Ответ сохранён: {badge}")
        await self._client.send_message(
            f"Ваш статус по занятию **«{lesson.title if lesson else lesson_id}»**: {badge}",
            user_id=user.user_id,
        )

        if lesson:
            try:
                await self._client.send_message(
                    f"📩 Ученик **{user.name}** обновил статус по занятию **«{lesson.title}»** (#{lesson.id}): {badge}",
                    user_id=lesson.author_id,
                )
            except MaxApiError as exc:
                logger.warning("Failed to notify author %s on RSVP: %s", lesson.author_id, exc)

    async def _prompt_author_password(self, user: User) -> None:
        if user.role == "author":
            await self._client.send_message(
                "Вы уже находитесь в роли **👨‍🏫 Автор занятий**.",
                user_id=user.user_id,
            )
            await self._send_welcome(user)
            return
        self._wizards[user.user_id] = WizardState(step="author_password")
        await self._client.send_message(
            "🔐 Введите пароль для доступа к роли **автора занятий** (или `/cancel` для отмены):",
            user_id=user.user_id,
        )

    async def _prompt_student_fullname(self, user: User) -> None:
        self._storage.upsert_user(user.user_id, user.name, user.username, role="student")
        self._wizards[user.user_id] = WizardState(step="student_fullname")
        await self._client.send_message(
            "🎓 Вы выбрали роль **Ученик**.\n"
            "📝 Введите ваши **Имя и Фамилию** (например: `Иван Петров`), чтобы преподаватель видел вас в списке:",
            user_id=user.user_id,
        )

    async def _send_welcome(self, user: User) -> None:
        role_label = "👨‍🏫 Автор занятий" if user.role == "author" else "🎓 Ученик"
        text = (
            f"Привет, **{user.name}**!\n"
            f"Ваш MAX ID: `{user.user_id}`\n"
            f"Текущая роль: **{role_label}**\n"
        )
        if user.role == "author":
            students = self._storage.list_users(role="student")
            if students:
                names = ", ".join(s.name for s in students[:15])
                more = f" и ещё {len(students) - 15}" if len(students) > 15 else ""
                text += f"\n👥 **Ученики в боте ({len(students)}):** {names}{more}\n"
            else:
                text += "\n👥 Учеников в боте пока нет (попросите учеников нажать «Старт»).\n"

            lessons = self._storage.list_lessons_for_user(user.user_id, role="author")
            if lessons:
                text += f"\n📅 **Все ваши занятия ({len(lessons)}):**\n"
                for l in lessons[:15]:
                    local_start = l.starts_at.astimezone(self._tz)
                    text += f"• **#{l.id} {l.title}** — {local_start.strftime('%d.%m %H:%M')} ({len(l.students)} уч.)\n"
                if len(lessons) > 15:
                    text += f"…и ещё {len(lessons) - 15}\n"
            else:
                text += "\n📅 Занятий пока нет.\n"
        text += "\nБот автоматически отправляет напоминания о занятиях ученикам и автору."
        rows: list[list[dict[str, str]]] = [
            [
                {"text": "🎓 Я ученик", "payload": "role:student"},
                {"text": "👨‍🏫 Я автор занятий", "payload": "role:author"},
            ],
            [{"text": "📅 Мои занятия", "payload": "cmd:lessons"}],
        ]
        if user.role == "author":
            students = self._storage.list_users(role="student")
            rows.append(
                [
                    {
                        "text": f"📱 Мини-приложение (учеников: {len(students)})",
                        "url": self._miniapp_students_url(),
                    }
                ]
            )
            rows.append(
                [
                    {"text": "➕ Создать занятие", "payload": "cmd:add_lesson"},
                    {"text": "✏️ Редактировать", "payload": "cmd:lessons"},
                ]
            )
            rows.append(
                [
                    {"text": "👥 Ученики", "payload": "cmd:students"},
                    {"text": "⚙️ Напоминания", "payload": "cmd:settings"},
                ]
            )
            for l in self._storage.list_lessons_for_user(user.user_id, role="author")[:5]:
                rows.append([{"text": f"✏️ #{l.id} {l.title[:22]}", "payload": f"edit:menu:{l.id}"}])
        await self._client.send_message(text, user_id=user.user_id, attachments=[inline_keyboard(rows)])

    async def _send_role_updated(self, user: User) -> None:
        role_label = "👨‍🏫 Автор занятий" if user.role == "author" else "🎓 Ученик"
        await self._client.send_message(
            f"Роль изменена на: **{role_label}**.\nНажмите /start для обновления меню.",
            user_id=user.user_id,
        )

    async def _send_help(self, user: User) -> None:
        lines = [
            "📖 **Команды бота:**",
            "• `/start` — главное меню и ваш ID",
            "• `/role author` — переключиться в режим автора занятий",
            "• `/role student` — переключиться в режим ученика",
            "• `/lessons` — список предстоящих занятий",
        ]
        if user.role == "author":
            lines.extend(
                [
                    "• `/students` — список зарегистрированных учеников и их ID",
                    "• `/add_lesson` — создать занятие (кнопками или в одну строку)",
                    "• `/settings` — настройка интервалов напоминаний",
                    "• `/cancel_lesson <id>` — отменить занятие",
                    "• `/remind_test <id>` — отправить тестовое напоминание прямо сейчас",
                    "• `/cancel` — отменить текущий ввод",
                ]
            )
        await self._client.send_message("\n".join(lines), user_id=user.user_id)

    async def _send_students_list(self, user: User) -> None:
        if user.role != "author":
            await self._client.send_message(
                "Список учеников доступен только авторам занятий (`/role author`).",
                user_id=user.user_id,
            )
            return
        students = self._storage.list_users(role="student")
        if not students:
            await self._client.send_message(
                "Пока нет зарегистрированных учеников. Попросите ученика написать боту `/start` и выбрать роль «Ученик».",
                user_id=user.user_id,
                attachments=[
                    inline_keyboard(
                        [[{"text": "📱 Обновить мини-приложение (0 учеников)", "url": self._miniapp_students_url()}]]
                    )
                ],
            )
            return
        lines = [f"👥 **Зарегистрированные ученики ({len(students)}):**"]
        for st in students:
            uname = f" (@{st.username})" if st.username else ""
            lines.append(f"• **{st.name}**{uname} — ID: `{st.user_id}`")
        await self._client.send_message(
            "\n".join(lines),
            user_id=user.user_id,
            attachments=[
                inline_keyboard(
                    [[{"text": "📱 Открыть список учеников в мини-приложении", "url": self._miniapp_students_url()}]]
                )
            ],
        )

    async def _send_lessons_list(self, user: User) -> None:
        lessons = self._storage.list_lessons_for_user(user.user_id, role=user.role)
        if not lessons:
            await self._client.send_message("Предстоящих занятий пока нет.", user_id=user.user_id)
            return

        if user.role == "author":
            for lesson in lessons:
                local_start = lesson.starts_at.astimezone(self._tz)
                if lesson.students:
                    st_summary = ", ".join(
                        f"{s.name} ({'✅' if s.rsvp_status == 'confirmed' else '❌' if s.rsvp_status == 'declined' else '⏳'})"
                        for s in lesson.students
                    )
                else:
                    st_summary = "пока нет"
                card_lines = [
                    f"📚 **#{lesson.id} {lesson.title}**",
                    f"🕒 {local_start.strftime('%d.%m.%Y %H:%M')} ({lesson.duration_minutes} мин.)",
                    f"👥 Ученики ({len(lesson.students)}): {st_summary}",
                ]
                if lesson.meeting_link:
                    card_lines.append(f"🔗 {lesson.meeting_link}")
                buttons = [
                    [
                        {"text": "✏️ Редактировать", "payload": f"edit:menu:{lesson.id}"},
                        {"text": "📨 Напомнить", "payload": f"edit:remind:{lesson.id}"},
                        {"text": "🗑 Удалить", "payload": f"edit:cancel:{lesson.id}"},
                    ]
                ]
                await self._client.send_message(
                    "\n".join(card_lines),
                    user_id=user.user_id,
                    attachments=[inline_keyboard(buttons)],
                )
            return

        lines = ["📅 **Ваши занятия:**"]
        for lesson in lessons:
            local_start = lesson.starts_at.astimezone(self._tz)
            lines.append(
                f"\n**#{lesson.id} {lesson.title}** — {local_start.strftime('%d.%m.%Y %H:%M')} ({lesson.duration_minutes} мин.)"
            )
            if lesson.meeting_link:
                lines.append(f"🔗 {lesson.meeting_link}")
            me = next((s for s in lesson.students if s.student_id == user.user_id), None)
            badge = RSVP_LABELS.get(me.rsvp_status, "⏳") if me else ""
            lines.append(f"Статус: {badge}")
        await self._client.send_message("\n".join(lines), user_id=user.user_id)

    async def _start_or_parse_add_lesson(self, user: User, arg: str) -> None:
        if user.role != "author":
            await self._client.send_message(
                "Создавать занятия могут только авторы. Переключитесь командой `/role author`.",
                user_id=user.user_id,
            )
            return

        if not arg:
            self._wizards[user.user_id] = WizardState(step="title")
            await self._client.send_message(
                "➕ **Создание занятия (шаг 1/6)**\nВведите название занятия (или `/cancel` для отмены):",
                user_id=user.user_id,
            )
            return

        parts = [p.strip() for p in arg.split("|")]
        if len(parts) < 2:
            await self._client.send_message(
                "Формат: `/add_lesson Название | ГГГГ-ММ-ДД ЧЧ:ММ | мин | all или ID через запятую | ссылка`",
                user_id=user.user_id,
            )
            return

        title = parts[0]
        try:
            starts_at = parse_local_datetime(parts[1], self._tz)
        except ValueError as exc:
            await self._client.send_message(str(exc), user_id=user.user_id)
            return

        duration = 60
        if len(parts) >= 3 and parts[2]:
            try:
                duration = max(5, int(parts[2]))
            except ValueError:
                await self._client.send_message("Длительность должна быть числом минут.", user_id=user.user_id)
                return

        students_spec = parts[3] if len(parts) >= 4 and parts[3] else "all"
        student_ids, err = self._resolve_student_ids(students_spec)
        if err:
            await self._client.send_message(err, user_id=user.user_id)
            return

        link = parts[4] if len(parts) >= 5 and parts[4] and parts[4] != "-" else None
        await self._finalize_lesson(
            author=user,
            title=title,
            starts_at=starts_at,
            duration_minutes=duration,
            student_ids=student_ids,
            meeting_link=link,
        )

    async def _prompt_date_step(self, user: User) -> None:
        today = datetime.now(self._tz).date()
        labels = ["Сегодня", "Завтра", "Послезавтра", "+3 дня"]
        buttons: list[list[dict[str, str]]] = []
        row: list[dict[str, str]] = []
        for idx, label in enumerate(labels):
            d = today + timedelta(days=idx)
            row.append({"text": f"{label} ({d.strftime('%d.%m')})", "payload": f"wiz:date:{d.isoformat()}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        await self._client.send_message(
            "Шаг 2/6: Выберите дату занятия или введите вручную (`ДД.ММ.ГГГГ` / `ГГГГ-ММ-ДД`):",
            user_id=user.user_id,
            attachments=[inline_keyboard(buttons)],
        )

    async def _prompt_time_step(self, user: User) -> None:
        buttons: list[list[dict[str, str]]] = []
        for i in range(0, len(TIME_SLOTS), 4):
            buttons.append(
                [{"text": slot, "payload": f"wiz:time:{slot}"} for slot in TIME_SLOTS[i : i + 4]]
            )
        await self._client.send_message(
            "Шаг 3/6: Выберите время начала или введите вручную (`ЧЧ:ММ`):",
            user_id=user.user_id,
            attachments=[inline_keyboard(buttons)],
        )

    async def _prompt_duration_step(self, user: User) -> None:
        buttons = [
            [
                {"text": "30 мин", "payload": "wiz:dur:30"},
                {"text": "45 мин", "payload": "wiz:dur:45"},
                {"text": "60 мин", "payload": "wiz:dur:60"},
                {"text": "90 мин", "payload": "wiz:dur:90"},
            ]
        ]
        await self._client.send_message(
            "Шаг 4/6: Выберите длительность или введите число минут:",
            user_id=user.user_id,
            attachments=[inline_keyboard(buttons)],
        )

    async def _prompt_students_step(self, user: User, state: WizardState) -> None:
        students = self._storage.list_users(role="student")
        selected = set(state.data.get("selected_students", []))
        buttons: list[list[dict[str, str]]] = [
            [{"text": "✅ Все ученики", "payload": "wiz:stu:all"}]
        ]
        for st in students[:10]:
            mark = "☑️" if st.user_id in selected else "☐"
            buttons.append([{"text": f"{mark} {st.name}", "payload": f"wiz:stu:{st.user_id}"}])
        buttons.append([{"text": f"➡️ Готово (выбрано: {len(selected)})", "payload": "wiz:stu:done"}])
        await self._client.send_message(
            "Шаг 5/6: Выберите учеников кнопками (или введите ID через запятую / `all`):",
            user_id=user.user_id,
            attachments=[inline_keyboard(buttons)],
        )

    async def _prompt_link_step(self, user: User) -> None:
        buttons = [[{"text": "⏭ Пропустить ссылку", "payload": "wiz:link:skip"}]]
        await self._client.send_message(
            "Шаг 6/6: Отправьте ссылку на занятие или нажмите «Пропустить»:",
            user_id=user.user_id,
            attachments=[inline_keyboard(buttons)],
        )

    async def _handle_wizard_step(self, user: User, text: str) -> None:
        state = self._wizards[user.user_id]
        if state.step == "author_password":
            if text.strip() == self._author_password:
                self._wizards.pop(user.user_id, None)
                updated = self._storage.upsert_user(user.user_id, user.name, user.username, role="author")
                await self._client.send_message(
                    "✅ Пароль принят! Роль изменена на **👨‍🏫 Автор занятий**.",
                    user_id=user.user_id,
                )
                await self._send_welcome(updated)
            else:
                await self._client.send_message(
                    "❌ Неверный пароль. Попробуйте ещё раз или отправьте `/cancel`.",
                    user_id=user.user_id,
                )
            return

        if state.step == "student_fullname":
            full_name = " ".join(text.strip().split())
            if len(full_name) < 2:
                await self._client.send_message(
                    "Введите корректные **Имя и Фамилию** (минимум 2 символа):",
                    user_id=user.user_id,
                )
                return
            self._wizards.pop(user.user_id, None)
            updated = self._storage.upsert_user(
                user.user_id,
                full_name,
                user.username,
                role="student",
                overwrite_name=True,
            )
            await self._client.send_message(
                f"✅ Сохранено! Вы зарегистрированы как ученик: **{updated.name}**.",
                user_id=user.user_id,
            )
            for author in self._storage.list_users(role="author"):
                if author.user_id == updated.user_id:
                    continue
                try:
                    await self._client.send_message(
                        f"🎓 Новый ученик в боте: **{updated.name}** (ID: `{updated.user_id}`)",
                        user_id=author.user_id,
                        attachments=[
                            inline_keyboard(
                                [
                                    [
                                        {
                                            "text": "📱 Открыть мини-приложение с учениками",
                                            "url": self._miniapp_students_url(),
                                        }
                                    ]
                                ]
                            )
                        ],
                    )
                except MaxApiError as exc:
                    logger.warning("Failed to notify author %s about new student: %s", author.user_id, exc)
            return

        if state.step == "title":
            state.data["title"] = text
            state.step = "date"
            await self._prompt_date_step(user)
            return

        if state.step == "date":
            try:
                state.data["date"] = parse_local_date(text, self._tz)
            except ValueError as exc:
                await self._client.send_message(str(exc), user_id=user.user_id)
                return
            state.step = "time"
            await self._prompt_time_step(user)
            return

        if state.step == "time":
            try:
                state.data["starts_at"] = parse_local_datetime(f"{state.data['date']} {text}", self._tz)
            except ValueError:
                await self._client.send_message("Введите время в формате `ЧЧ:ММ`, например `18:30`.", user_id=user.user_id)
                return
            state.step = "duration"
            await self._prompt_duration_step(user)
            return

        if state.step == "duration":
            if text == "-":
                state.data["duration"] = 60
            else:
                try:
                    state.data["duration"] = max(5, int(text))
                except ValueError:
                    await self._client.send_message("Введите целое число минут или `-`.", user_id=user.user_id)
                    return
            state.step = "students"
            state.data.setdefault("selected_students", [])
            await self._prompt_students_step(user, state)
            return

        if state.step == "students":
            student_ids, err = self._resolve_student_ids(text)
            if err:
                await self._client.send_message(err, user_id=user.user_id)
                return
            state.data["student_ids"] = student_ids
            state.step = "link"
            await self._prompt_link_step(user)
            return

        if state.step == "link":
            link = None if text == "-" else text
            data = state.data
            self._wizards.pop(user.user_id, None)
            await self._finalize_lesson(
                author=user,
                title=data["title"],
                starts_at=data["starts_at"],
                duration_minutes=data["duration"],
                student_ids=data["student_ids"],
                meeting_link=link,
            )
            return

        if state.step.startswith("edit_"):
            lesson_id = int(state.data["lesson_id"])
            field_name = state.step[5:]
            updated: Lesson | None = None
            if field_name == "title":
                updated = self._storage.update_lesson(lesson_id, title=text)
            elif field_name == "datetime":
                try:
                    starts_at = parse_local_datetime(text, self._tz)
                except ValueError as exc:
                    await self._client.send_message(str(exc), user_id=user.user_id)
                    return
                updated = self._storage.update_lesson(lesson_id, starts_at=starts_at)
            elif field_name == "duration":
                try:
                    mins = max(5, int(text))
                except ValueError:
                    await self._client.send_message("Введите целое число минут.", user_id=user.user_id)
                    return
                updated = self._storage.update_lesson(lesson_id, duration_minutes=mins)
            elif field_name == "link":
                link_val = None if text == "-" else text
                updated = self._storage.update_lesson(lesson_id, meeting_link=link_val)

            self._wizards.pop(user.user_id, None)
            if updated:
                await self._send_lesson_updated(updated)
                await self._send_edit_menu(user, updated)

    def _resolve_student_ids(self, spec: str) -> tuple[list[int], str | None]:
        cleaned = spec.strip().lower()
        if cleaned == "all":
            students = self._storage.list_users(role="student")
            return [s.user_id for s in students], None

        ids: list[int] = []
        for token in spec.split(","):
            token = token.strip()
            if not token:
                continue
            try:
                uid = int(token)
            except ValueError:
                return [], f"Некорректный ID ученика: `{token}`."
            if self._storage.get_user(uid) is None:
                return [], f"Ученик с ID `{uid}` не найден. Попросите его сначала написать боту `/start`."
            ids.append(uid)
        return ids, None

    async def _finalize_lesson(
        self,
        *,
        author: User,
        title: str,
        starts_at: datetime,
        duration_minutes: int,
        student_ids: list[int],
        meeting_link: str | None,
        client_key: str | None = None,
    ) -> Lesson:
        offsets = self._active_reminders()
        lesson = self._storage.create_lesson(
            title=title,
            author_id=author.user_id,
            starts_at=starts_at,
            duration_minutes=duration_minutes,
            student_ids=student_ids,
            reminder_offsets_minutes=offsets,
            meeting_link=meeting_link,
            client_key=client_key,
        )
        local_start = lesson.starts_at.astimezone(self._tz)
        offsets_str = ", ".join(format_offset(m) for m in offsets)

        await self._client.send_message(
            f"✅ Занятие **«{lesson.title}»** (#{lesson.id}) создано!\n"
            f"🕒 {local_start.strftime('%d.%m.%Y в %H:%M')} ({lesson.duration_minutes} мин.)\n"
            f"👥 Учеников: {len(lesson.students)}\n"
            f"🔔 Напоминания запланированы: {offsets_str}",
            user_id=author.user_id,
            attachments=[
                inline_keyboard(
                    [
                        [
                            {"text": f"✏️ Редактировать #{lesson.id}", "payload": f"edit:menu:{lesson.id}"},
                            {"text": "📅 Все занятия", "payload": "cmd:lessons"},
                        ]
                    ]
                )
            ],
        )

        for st in lesson.students:
            try:
                await self._client.send_message(
                    f"📅 Вы записаны на занятие **«{lesson.title}»**\n"
                    f"🕒 {local_start.strftime('%d.%m.%Y в %H:%M')} ({lesson.duration_minutes} мин.)\n"
                    f"👨‍🏫 Преподаватель: {author.name}"
                    + (f"\n🔗 Ссылка: {lesson.meeting_link}" if lesson.meeting_link else ""),
                    user_id=st.student_id,
                )
            except MaxApiError as exc:
                logger.warning("Failed to notify student %s about new lesson: %s", st.student_id, exc)

        return lesson

    async def _handle_edit_lesson_cmd(self, user: User, arg: str) -> None:
        if user.role != "author":
            await self._client.send_message("Редактировать занятия может только автор.", user_id=user.user_id)
            return
        try:
            lesson_id = int(arg)
        except ValueError:
            await self._send_lessons_list(user)
            return
        lesson = self._storage.get_lesson(lesson_id)
        if lesson is None or lesson.author_id != user.user_id:
            await self._client.send_message("Занятие не найдено.", user_id=user.user_id)
            return
        await self._send_edit_menu(user, lesson)

    async def _send_edit_menu(self, user: User, lesson: Lesson) -> None:
        local_start = lesson.starts_at.astimezone(self._tz)
        reminders = self._storage.get_lesson_reminders(lesson.id)
        rem_str = ", ".join(format_offset(r["offset_minutes"]) for r in reminders) or "нет"
        if lesson.students:
            stu_str = "\n".join(
                f"  • {s.name} — {RSVP_LABELS.get(s.rsvp_status, s.rsvp_status)}"
                for s in lesson.students
            )
        else:
            stu_str = "  • пока не назначены"
        text = (
            f"✏️ **Редактирование занятия #{lesson.id}**\n"
            f"📚 Название: **{lesson.title}**\n"
            f"🕒 Время: **{local_start.strftime('%d.%m.%Y %H:%M')}** ({lesson.duration_minutes} мин.)\n"
            f"🔔 Напоминания: {rem_str}\n"
            f"🔗 Ссылка: {lesson.meeting_link or 'нет'}\n"
            f"👥 **Ученики ({len(lesson.students)}):**\n{stu_str}"
        )
        rows = [
            [
                {"text": "📝 Название", "payload": f"edit:field:{lesson.id}:title"},
                {"text": "📅 Дата и время", "payload": f"edit:field:{lesson.id}:datetime"},
            ],
            [
                {"text": "⏱ Длительность", "payload": f"edit:field:{lesson.id}:duration"},
                {"text": "🔗 Ссылка", "payload": f"edit:field:{lesson.id}:link"},
            ],
            [
                {"text": "👥 Ученики", "payload": f"edit:students:{lesson.id}"},
                {"text": "📨 Напомнить сейчас", "payload": f"edit:remind:{lesson.id}"},
            ],
            [
                {"text": "🚫 Отменить занятие", "payload": f"edit:cancel:{lesson.id}"},
                {"text": "⬅️ К списку", "payload": "cmd:lessons"},
            ],
        ]
        await self._client.send_message(text, user_id=user.user_id, attachments=[inline_keyboard(rows)])

    async def _send_lesson_updated(self, lesson: Lesson) -> None:
        local_start = lesson.starts_at.astimezone(self._tz)
        await self._client.send_message(
            f"✅ Занятие **«{lesson.title}»** (#{lesson.id}) обновлено:\n"
            f"🕒 {local_start.strftime('%d.%m.%Y в %H:%M')} ({lesson.duration_minutes} мин.)",
            user_id=lesson.author_id,
        )

    async def _handle_edit_callback(self, callback_id: str, user: User, payload: str) -> None:
        if user.role != "author":
            await self._client.answer_callback(callback_id, notification="Доступно только авторам")
            return
        parts = payload.split(":")
        action = parts[1] if len(parts) > 1 else ""
        try:
            lesson_id = int(parts[2])
        except (IndexError, ValueError):
            await self._client.answer_callback(callback_id, notification="Некорректный ID")
            return

        lesson = self._storage.get_lesson(lesson_id)
        if lesson is None or lesson.author_id != user.user_id or lesson.status == "cancelled":
            await self._client.answer_callback(callback_id, notification="Занятие не найдено или уже удалено")
            return

        if action == "menu":
            await self._client.answer_callback(callback_id)
            await self._send_edit_menu(user, lesson)
            return

        if action == "remind":
            sent, failed = await send_lesson_reminder(self._client, lesson, 0, self._tz)
            await self._client.answer_callback(callback_id, notification=f"Отправлено: {sent}")
            await self._client.send_message(
                f"📨 Напоминание отправлено (успешно: {sent}, ошибок: {failed}).",
                user_id=user.user_id,
            )
            return

        if action == "cancel":
            await self._client.answer_callback(callback_id, notification="Занятие отменено")
            await self._handle_cancel_lesson(user, str(lesson_id))
            return

        if action == "dur" and len(parts) >= 4:
            mins = int(parts[3])
            updated = self._storage.update_lesson(lesson_id, duration_minutes=mins)
            await self._client.answer_callback(callback_id, notification=f"{mins} мин.")
            if updated:
                await self._send_lesson_updated(updated)
                await self._send_edit_menu(user, updated)
            return

        if action == "students":
            all_students = self._storage.list_users(role="student")
            if not all_students:
                await self._client.answer_callback(callback_id, notification="Нет учеников в боте")
                return
            enrolled = {s.student_id for s in lesson.students}
            if len(parts) >= 4:
                sid = int(parts[3])
                if sid in enrolled:
                    enrolled.remove(sid)
                else:
                    enrolled.add(sid)
                updated = self._storage.update_lesson(lesson_id, student_ids=list(enrolled))
                if updated:
                    lesson = updated
                await self._client.answer_callback(callback_id, notification="Состав обновлён")
            else:
                await self._client.answer_callback(callback_id)

            rows = [
                [
                    {
                        "text": f"{'☑️' if s.user_id in enrolled else '☐'} {s.name}",
                        "payload": f"edit:students:{lesson_id}:{s.user_id}",
                    }
                ]
                for s in all_students[:12]
            ]
            rows.append([{"text": "✅ Готово", "payload": f"edit:menu:{lesson_id}"}])
            await self._client.send_message(
                f"👥 Выберите учеников для занятия **«{lesson.title}»** (#{lesson_id}):",
                user_id=user.user_id,
                attachments=[inline_keyboard(rows)],
            )
            return

        if action == "field" and len(parts) >= 4:
            field_name = parts[3]
            self._wizards[user.user_id] = WizardState(
                step=f"edit_{field_name}",
                data={"lesson_id": lesson_id},
            )
            await self._client.answer_callback(callback_id)
            if field_name == "title":
                await self._client.send_message("Введите новое название занятия:", user_id=user.user_id)
            elif field_name == "datetime":
                await self._client.send_message(
                    "Введите новую дату и время (`ГГГГ-ММ-ДД ЧЧ:ММ` или `ДД.ММ.ГГГГ ЧЧ:ММ`):",
                    user_id=user.user_id,
                )
            elif field_name == "duration":
                rows = [
                    [
                        {"text": "30 мин", "payload": f"edit:dur:{lesson_id}:30"},
                        {"text": "45 мин", "payload": f"edit:dur:{lesson_id}:45"},
                        {"text": "60 мин", "payload": f"edit:dur:{lesson_id}:60"},
                        {"text": "90 мин", "payload": f"edit:dur:{lesson_id}:90"},
                    ]
                ]
                await self._client.send_message(
                    "Выберите длительность или введите число минут:",
                    user_id=user.user_id,
                    attachments=[inline_keyboard(rows)],
                )
            elif field_name == "link":
                await self._client.send_message(
                    "Отправьте новую ссылку (или `-` чтобы убрать):",
                    user_id=user.user_id,
                )
            return

        await self._client.answer_callback(callback_id, notification="Действие не распознано")

    async def _handle_cancel_lesson(self, user: User, arg: str) -> None:
        if user.role != "author":
            await self._client.send_message("Отменять занятия может только автор.", user_id=user.user_id)
            return
        try:
            lesson_id = int(arg)
        except ValueError:
            await self._client.send_message("Использование: `/cancel_lesson <id>`", user_id=user.user_id)
            return

        lesson = self._storage.cancel_lesson(lesson_id, user.user_id)
        if lesson is None:
            await self._client.send_message("Занятие не найдено или уже отменено.", user_id=user.user_id)
            return

        await self._client.send_message(
            f"🚫 Занятие **«{lesson.title}»** (#{lesson.id}) отменено.",
            user_id=user.user_id,
        )
        for st in lesson.students:
            try:
                await self._client.send_message(
                    f"🚫 Занятие **«{lesson.title}»** (#{lesson.id}) отменено преподавателем.",
                    user_id=st.student_id,
                )
            except MaxApiError as exc:
                logger.warning("Failed to notify student %s about cancellation: %s", st.student_id, exc)

    async def _handle_remind_test(self, user: User, arg: str) -> None:
        if user.role != "author":
            await self._client.send_message("Команда доступна только автору занятий.", user_id=user.user_id)
            return
        try:
            lesson_id = int(arg)
        except ValueError:
            await self._client.send_message("Использование: `/remind_test <id>`", user_id=user.user_id)
            return

        lesson = self._storage.get_lesson(lesson_id)
        if lesson is None or lesson.author_id != user.user_id:
            await self._client.send_message("Занятие не найдено.", user_id=user.user_id)
            return

        sent, failed = await send_lesson_reminder(self._client, lesson, 0, self._tz)
        await self._client.send_message(
            f"📨 Тестовое напоминание отправлено (успешно: {sent}, ошибок: {failed}).",
            user_id=user.user_id,
        )
