from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from src.config import parse_reminder_minutes, parse_ssl_verify, parse_timezone
from src.handlers import UpdateHandler
from src.max_client import MaxClient
from src.scheduler import dispatch_due_reminders
from src.storage import Storage


class MockMaxTransport(httpx.AsyncBaseTransport):
    """Captures outgoing MAX Bot API requests for assertions."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict, dict | None]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else None
        params = dict(request.url.params)
        self.requests.append((request.method, request.url.path, params, body))

        if request.url.path == "/me":
            return httpx.Response(200, json={"user_id": 999, "name": "MaxReminderBot"})
        return httpx.Response(200, json={"ok": True})


@pytest.mark.anyio
async def test_scheduler_sends_to_students_and_author_once() -> None:
    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    storage.upsert_user(1, "Анна (Преподаватель)", role="author")
    storage.upsert_user(2, "Иван", role="student")
    storage.upsert_user(3, "Мария", role="student")

    now = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    lesson = storage.create_lesson(
        title="Алгебра",
        author_id=1,
        starts_at=now + timedelta(minutes=30),
        duration_minutes=60,
        student_ids=[2, 3],
        reminder_offsets_minutes=[60, 15],
        meeting_link="https://meet.example.com/algebra",
        now_utc=now,
    )

    # 60-min reminder was in the past relative to `now`, so only 15-min reminder is scheduled.
    assert len(storage.get_due_reminders(now)) == 0

    async with MaxClient("test-token", transport=transport) as client:
        # Advance time to 15 minutes before lesson
        due_time = now + timedelta(minutes=16)
        dispatched = await dispatch_due_reminders(storage, client, tz, now_utc=due_time)
        assert dispatched == 1

        # Second run at same time must NOT re-send
        dispatched_again = await dispatch_due_reminders(storage, client, tz, now_utc=due_time)
        assert dispatched_again == 0

    msg_requests = [r for r in transport.requests if r[0] == "POST" and r[1] == "/messages"]
    # 2 students + 1 author = 3 messages
    assert len(msg_requests) == 3

    recipients = {int(r[2]["user_id"]): r[3]["text"] for r in msg_requests}
    assert 2 in recipients and "Напоминание о занятии" in recipients[2]
    assert 3 in recipients and "Напоминание о занятии" in recipients[3]
    assert 1 in recipients and "Напоминание автору занятия" in recipients[1]
    assert "Иван" in recipients[1] and "Мария" in recipients[1]
    assert f"#{lesson.id}" in recipients[1]

    storage.close()


@pytest.mark.anyio
async def test_command_flow_wizard_and_rsvp_notifies_author() -> None:
    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    async with MaxClient("test-token", transport=transport) as client:
        handler = UpdateHandler(storage, client, tz, [60, 15])

        # Student registers via /start
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {
                    "sender": {"user_id": 20, "name": "Олег"},
                    "body": {"text": "/start"},
                },
            }
        )
        # Author registers and switches role (now requires password)
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {
                    "sender": {"user_id": 10, "name": "Елена"},
                    "body": {"text": "/role author"},
                },
            }
        )
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {
                    "sender": {"user_id": 10, "name": "Елена"},
                    "body": {"text": "dsn83zs199"},
                },
            }
        )

        # Author creates a lesson in one line (far in future)
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {
                    "sender": {"user_id": 10, "name": "Елена"},
                    "body": {
                        "text": "/add_lesson Физика | 2027-01-10 18:00 | 90 | all | https://meet.example.com/phys"
                    },
                },
            }
        )

        lessons = storage.list_lessons_for_user(10, role="author")
        assert len(lessons) == 1
        lesson_id = lessons[0].id
        assert [s.student_id for s in lessons[0].students] == [20]

        # Student clicks "Приду"
        transport.requests.clear()
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {
                    "callback_id": "cb-1",
                    "user": {"user_id": 20, "name": "Олег"},
                    "payload": f"rsvp:confirm:{lesson_id}",
                },
            }
        )

        updated_lesson = storage.get_lesson(lesson_id)
        assert updated_lesson is not None
        assert updated_lesson.students[0].rsvp_status == "confirmed"

        # Verify callback answer + student confirmation + author notification
        paths = [(m, p, params) for m, p, params, _ in transport.requests]
        assert ("POST", "/answers", {"callback_id": "cb-1"}) in paths
        notified_users = [
            int(params["user_id"])
            for m, p, params, _ in transport.requests
            if m == "POST" and p == "/messages"
        ]
        assert 20 in notified_users
        assert 10 in notified_users

    storage.close()


def test_config_parsers() -> None:
    assert parse_timezone("+05:00") == timezone(timedelta(hours=5))
    assert parse_timezone("UTC") == timezone.utc
    assert parse_ssl_verify("true") is True
    assert parse_ssl_verify("false") is False
    assert parse_ssl_verify("/etc/ssl/russian.pem") == "/etc/ssl/russian.pem"
    assert parse_reminder_minutes("15, 60, 1440, 60") == [1440, 60, 15]


@pytest.mark.anyio
async def test_interactive_wizard_buttons_and_settings() -> None:
    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    async with MaxClient("test-token", transport=transport) as client:
        handler = UpdateHandler(storage, client, tz, [1440, 60, 15])
        storage.upsert_user(10, "Преподаватель", role="author")
        storage.upsert_user(20, "Ученик", role="student")

        # Toggle 30 min reminder ON via /settings callback
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {
                    "callback_id": "cb-rem",
                    "user": {"user_id": 10, "name": "Преподаватель"},
                    "payload": "rem:toggle:30",
                },
            }
        )
        assert 30 in storage.get_default_reminders([1440, 60, 15])

        # Start interactive wizard via button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {
                    "callback_id": "cb-add",
                    "user": {"user_id": 10, "name": "Преподаватель"},
                    "payload": "cmd:add_lesson",
                },
            }
        )
        # Step 1: title
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {"sender": {"user_id": 10, "name": "Преподаватель"}, "body": {"text": "Английский"}},
            }
        )
        # Step 2: date button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-d", "user": {"user_id": 10, "name": "Преподаватель"}, "payload": "wiz:date:2027-02-15"},
            }
        )
        # Step 3: time button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-t", "user": {"user_id": 10, "name": "Преподаватель"}, "payload": "wiz:time:19:00"},
            }
        )
        # Step 4: duration button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-dur", "user": {"user_id": 10, "name": "Преподаватель"}, "payload": "wiz:dur:45"},
            }
        )
        # Step 5: all students button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-s", "user": {"user_id": 10, "name": "Преподаватель"}, "payload": "wiz:stu:all"},
            }
        )
        # Step 6: skip link button
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-l", "user": {"user_id": 10, "name": "Преподаватель"}, "payload": "wiz:link:skip"},
            }
        )

        lessons = storage.list_lessons_for_user(10, role="author")
        assert len(lessons) == 1
        assert lessons[0].title == "Английский"
        assert lessons[0].duration_minutes == 45
        assert [s.student_id for s in lessons[0].students] == [20]

    storage.close()


def test_web_ui_api_endpoints() -> None:
    import asyncio
    import urllib.request
    from src.web_ui import start_web_server

    storage = Storage(":memory:")
    storage.upsert_user(1, "Автор", role="author")
    storage.upsert_user(2, "Ученик", role="student")
    tz = timezone(timedelta(hours=5))
    loop = asyncio.new_event_loop()
    client = MaxClient("test-token", transport=MockMaxTransport())
    server = start_web_server(
        storage=storage,
        client=client,
        loop=loop,
        tz=tz,
        fallback_reminders=[60, 15],
        host="127.0.0.1",
        port=0,
    )
    port = server.server_address[1]
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "Расписание и напоминания" in html

        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/lessons",
            data=json.dumps(
                {
                    "author_id": 1,
                    "title": "Химия",
                    "starts_local": "2027-03-01 16:00",
                    "duration_minutes": 60,
                    "student_ids": [2],
                    "reminder_offsets_minutes": [120, 15],
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            created = json.loads(resp.read().decode("utf-8"))
            assert created["title"] == "Химия"
            assert len(created["reminders"]) == 2
    finally:
        server.shutdown()
        server.server_close()
        loop.close()
        storage.close()


@pytest.mark.anyio
async def test_edit_lesson_menu_and_students_toggle() -> None:
    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    async with MaxClient("test-token", transport=transport) as client:
        handler = UpdateHandler(storage, client, tz, [60, 15])
        storage.upsert_user(10, "Автор", role="author")
        storage.upsert_user(20, "Анна", role="student")
        storage.upsert_user(21, "Борис", role="student")

        lesson = storage.create_lesson(
            title="История",
            author_id=10,
            starts_at=datetime(2027, 4, 1, 12, 0, tzinfo=timezone.utc),
            duration_minutes=60,
            student_ids=[20],
            reminder_offsets_minutes=[60, 15],
        )

        # Open edit menu & change duration to 90 min
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-1", "user": {"user_id": 10, "name": "Автор"}, "payload": f"edit:dur:{lesson.id}:90"},
            }
        )
        # Toggle student 21 ON
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-2", "user": {"user_id": 10, "name": "Автор"}, "payload": f"edit:students:{lesson.id}:21"},
            }
        )

        updated = storage.get_lesson(lesson.id)
        assert updated is not None
        assert updated.duration_minutes == 90
        assert {s.student_id for s in updated.students} == {20, 21}

    storage.close()


@pytest.mark.anyio
async def test_miniapp_client_key_sync_add_edit_delete() -> None:
    import base64

    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    async with MaxClient("test-token", transport=transport) as client:
        handler = UpdateHandler(storage, client, tz, [60, 15])
        storage.upsert_user(10, "Автор", role="author")
        payload_obj = {
            "c": "1796089999",
            "t": "Биология",
            "d": "2027-05-01 18:00",
            "m": 60,
            "r": [60, 15],
            "s": "all",
        }
        b64 = base64.urlsafe_b64encode(json.dumps(payload_obj).encode()).decode().rstrip("=")

        await handler.handle_update(
            {
                "update_type": "bot_started",
                "user": {"user_id": 10, "name": "Автор"},
                "payload": f"add_{b64}",
            }
        )
        lessons = storage.list_lessons_for_user(10, role="author")
        assert len(lessons) == 1
        assert lessons[0].title == "Биология"

        # Delete from Mini App via del_<client_key>
        await handler.handle_update(
            {
                "update_type": "bot_started",
                "user": {"user_id": 10, "name": "Автор"},
                "payload": "del_1796089999",
            }
        )
        assert storage.list_lessons_for_user(10, role="author") == []

    storage.close()


@pytest.mark.anyio
async def test_author_password_and_student_fullname_sync() -> None:
    storage = Storage(":memory:")
    transport = MockMaxTransport()
    tz = timezone(timedelta(hours=5))

    async with MaxClient("test-token", transport=transport) as client:
        handler = UpdateHandler(storage, client, tz, [60, 15], author_password="dsn83zs199")

        # User 10 tries to become author with wrong password first
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-a1", "user": {"user_id": 10, "name": "Препод"}, "payload": "role:author"},
            }
        )
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {"sender": {"user_id": 10, "name": "Препод"}, "body": {"text": "wrongpass"}},
            }
        )
        assert storage.get_user(10).role == "student"

        # Now enters correct password
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {"sender": {"user_id": 10, "name": "Препод"}, "body": {"text": "dsn83zs199"}},
            }
        )
        assert storage.get_user(10).role == "author"

        # User 20 chooses student and enters Имя и Фамилию
        await handler.handle_update(
            {
                "update_type": "message_callback",
                "callback": {"callback_id": "cb-s1", "user": {"user_id": 20, "name": "user20"}, "payload": "role:student"},
            }
        )
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {"sender": {"user_id": 20, "name": "user20"}, "body": {"text": "Иван Петров"}},
            }
        )
        assert storage.get_user(20).name == "Иван Петров"

        # Subsequent message with MAX nickname does NOT overwrite custom Имя и Фамилия
        await handler.handle_update(
            {
                "update_type": "message_created",
                "message": {"sender": {"user_id": 20, "name": "user20"}, "body": {"text": "/lessons"}},
            }
        )
        assert storage.get_user(20).name == "Иван Петров"

        # Mini App sync URL contains encoded student list
        url = handler._miniapp_students_url()
        assert "startapp=stu_" in url

    storage.close()
