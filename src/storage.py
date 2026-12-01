from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


def _to_iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class User:
    user_id: int
    name: str
    username: str | None
    role: str  # "author" | "student"


@dataclass(frozen=True)
class LessonStudent:
    student_id: int
    name: str
    username: str | None
    rsvp_status: str  # "pending" | "confirmed" | "declined"


@dataclass(frozen=True)
class Lesson:
    id: int
    title: str
    author_id: int
    author_name: str
    starts_at: datetime
    duration_minutes: int
    meeting_link: str | None
    notes: str | None
    status: str  # "scheduled" | "cancelled"
    students: list[LessonStudent]


@dataclass(frozen=True)
class DueReminder:
    reminder_id: int
    lesson_id: int
    offset_minutes: int
    remind_at: datetime
    lesson: Lesson


class Storage:
    """SQLite storage for users, lessons, RSVPs, and reminders."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT,
                role TEXT NOT NULL DEFAULT 'student',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                author_id INTEGER NOT NULL REFERENCES users(user_id),
                starts_at TEXT NOT NULL,
                duration_minutes INTEGER NOT NULL DEFAULT 60,
                meeting_link TEXT,
                notes TEXT,
                status TEXT NOT NULL DEFAULT 'scheduled',
                client_key TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS lesson_students (
                lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
                student_id INTEGER NOT NULL REFERENCES users(user_id),
                rsvp_status TEXT NOT NULL DEFAULT 'pending',
                PRIMARY KEY (lesson_id, student_id)
            );

            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
                offset_minutes INTEGER NOT NULL,
                remind_at TEXT NOT NULL,
                sent_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_reminders_due
                ON reminders (sent_at, remind_at);

            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()

    def upsert_user(
        self,
        user_id: int,
        name: str,
        username: str | None = None,
        role: str | None = None,
    ) -> User:
        now = _to_iso(datetime.now(timezone.utc))
        existing = self.get_user(user_id)
        if existing is None:
            resolved_role = role or "student"
            self._conn.execute(
                """
                INSERT INTO users (user_id, name, username, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (user_id, name, username, resolved_role, now),
            )
        else:
            resolved_role = role or existing.role
            self._conn.execute(
                """
                UPDATE users
                SET name = ?, username = ?, role = ?
                WHERE user_id = ?
                """,
                (name, username, resolved_role, user_id),
            )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()
        return User(user_id=user_id, name=name, username=username, role=resolved_role)

    def get_user(self, user_id: int) -> User | None:
        row = self._conn.execute(
            "SELECT user_id, name, username, role FROM users WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return None
        return User(
            user_id=row["user_id"],
            name=row["name"],
            username=row["username"],
            role=row["role"],
        )

    def list_users(self, role: str | None = None) -> list[User]:
        if role:
            rows = self._conn.execute(
                "SELECT user_id, name, username, role FROM users WHERE role = ? ORDER BY name",
                (role,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT user_id, name, username, role FROM users ORDER BY name"
            ).fetchall()
        return [
            User(
                user_id=r["user_id"],
                name=r["name"],
                username=r["username"],
                role=r["role"],
            )
            for r in rows
        ]

    def create_lesson(
        self,
        *,
        title: str,
        author_id: int,
        starts_at: datetime,
        duration_minutes: int,
        student_ids: list[int],
        reminder_offsets_minutes: list[int],
        meeting_link: str | None = None,
        notes: str | None = None,
        client_key: str | None = None,
        now_utc: datetime | None = None,
    ) -> Lesson:
        now = now_utc or datetime.now(timezone.utc)
        starts_utc = starts_at.astimezone(timezone.utc)
        cur = self._conn.execute(
            """
            INSERT INTO lessons (
                title, author_id, starts_at, duration_minutes, meeting_link, notes, status, client_key, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'scheduled', ?, ?)
            """,
            (
                title,
                author_id,
                _to_iso(starts_utc),
                duration_minutes,
                meeting_link,
                notes,
                client_key,
                _to_iso(now),
            ),
        )
        lesson_id = int(cur.lastrowid)

        for sid in dict.fromkeys(student_ids):
            self._conn.execute(
                """
                INSERT INTO lesson_students (lesson_id, student_id, rsvp_status)
                VALUES (?, ?, 'pending')
                """,
                (lesson_id, sid),
            )

        for offset in sorted(set(reminder_offsets_minutes), reverse=True):
            remind_at = starts_utc - timedelta(minutes=offset)
            if remind_at > now:
                self._conn.execute(
                    """
                    INSERT INTO reminders (lesson_id, offset_minutes, remind_at, sent_at)
                    VALUES (?, ?, ?, NULL)
                    """,
                    (lesson_id, offset, _to_iso(remind_at)),
                )

        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()
        lesson = self.get_lesson(lesson_id)
        assert lesson is not None
        return lesson

    def _hydrate_lesson(self, row: sqlite3.Row) -> Lesson:
        student_rows = self._conn.execute(
            """
            SELECT ls.student_id, u.name, u.username, ls.rsvp_status
            FROM lesson_students ls
            JOIN users u ON u.user_id = ls.student_id
            WHERE ls.lesson_id = ?
            ORDER BY u.name
            """,
            (row["id"],),
        ).fetchall()
        students = [
            LessonStudent(
                student_id=sr["student_id"],
                name=sr["name"],
                username=sr["username"],
                rsvp_status=sr["rsvp_status"],
            )
            for sr in student_rows
        ]
        return Lesson(
            id=row["id"],
            title=row["title"],
            author_id=row["author_id"],
            author_name=row["author_name"],
            starts_at=_from_iso(row["starts_at"]),
            duration_minutes=row["duration_minutes"],
            meeting_link=row["meeting_link"],
            notes=row["notes"],
            status=row["status"],
            students=students,
        )

    def get_lesson(self, lesson_id: int) -> Lesson | None:
        row = self._conn.execute(
            """
            SELECT l.*, u.name AS author_name
            FROM lessons l
            JOIN users u ON u.user_id = l.author_id
            WHERE l.id = ?
            """,
            (lesson_id,),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_lesson(row)

    def get_lesson_by_client_key(self, client_key: str) -> Lesson | None:
        row = self._conn.execute(
            """
            SELECT l.*, u.name AS author_name
            FROM lessons l
            JOIN users u ON u.user_id = l.author_id
            WHERE l.client_key = ?
            ORDER BY l.id DESC
            LIMIT 1
            """,
            (client_key,),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_lesson(row)

    def list_lessons_for_user(
        self,
        user_id: int,
        *,
        role: str,
        now_utc: datetime | None = None,
    ) -> list[Lesson]:
        now = now_utc or datetime.now(timezone.utc)
        cutoff = _to_iso(now - timedelta(hours=1))
        if role == "author":
            rows = self._conn.execute(
                """
                SELECT l.*, u.name AS author_name
                FROM lessons l
                JOIN users u ON u.user_id = l.author_id
                WHERE l.author_id = ? AND l.status = 'scheduled'
                ORDER BY l.starts_at ASC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT l.*, u.name AS author_name
                FROM lessons l
                JOIN users u ON u.user_id = l.author_id
                JOIN lesson_students ls ON ls.lesson_id = l.id
                WHERE ls.student_id = ? AND l.status = 'scheduled' AND l.starts_at >= ?
                ORDER BY l.starts_at ASC
                """,
                (user_id, cutoff),
            ).fetchall()
        return [self._hydrate_lesson(r) for r in rows]

    def cancel_lesson(self, lesson_id: int, author_id: int) -> Lesson | None:
        lesson = self.get_lesson(lesson_id)
        if lesson is None or lesson.author_id != author_id or lesson.status == "cancelled":
            return None
        self._conn.execute(
            "UPDATE lessons SET status = 'cancelled' WHERE id = ?",
            (lesson_id,),
        )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()
        return self.get_lesson(lesson_id)

    def set_rsvp(self, lesson_id: int, student_id: int, status: str) -> bool:
        if status not in ("confirmed", "declined", "pending"):
            raise ValueError(f"Invalid RSVP status: {status}")
        cur = self._conn.execute(
            """
            UPDATE lesson_students
            SET rsvp_status = ?
            WHERE lesson_id = ? AND student_id = ?
            """,
            (status, lesson_id, student_id),
        )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()
        return cur.rowcount > 0

    def get_due_reminders(self, now_utc: datetime | None = None) -> list[DueReminder]:
        now = now_utc or datetime.now(timezone.utc)
        rows = self._conn.execute(
            """
            SELECT r.id AS reminder_id, r.lesson_id, r.offset_minutes, r.remind_at
            FROM reminders r
            JOIN lessons l ON l.id = r.lesson_id
            WHERE r.sent_at IS NULL
              AND r.remind_at <= ?
              AND l.status = 'scheduled'
            ORDER BY r.remind_at ASC
            """,
            (_to_iso(now),),
        ).fetchall()
        result: list[DueReminder] = []
        for r in rows:
            lesson = self.get_lesson(r["lesson_id"])
            if lesson is None:
                continue
            result.append(
                DueReminder(
                    reminder_id=r["reminder_id"],
                    lesson_id=r["lesson_id"],
                    offset_minutes=r["offset_minutes"],
                    remind_at=_from_iso(r["remind_at"]),
                    lesson=lesson,
                )
            )
        return result

    def mark_reminder_sent(self, reminder_id: int, sent_at: datetime | None = None) -> None:
        ts = _to_iso(sent_at or datetime.now(timezone.utc))
        self._conn.execute(
            "UPDATE reminders SET sent_at = ? WHERE id = ?",
            (ts, reminder_id),
        )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            """
            INSERT INTO meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()

    def get_default_reminders(self, fallback: list[int]) -> list[int]:
        raw = self.get_meta("default_reminder_minutes")
        if not raw:
            return list(fallback)
        parsed = sorted({int(x) for x in raw.split(",") if x.strip()}, reverse=True)
        return parsed or list(fallback)

    def set_default_reminders(self, offsets: list[int]) -> list[int]:
        cleaned = sorted({int(x) for x in offsets if int(x) >= 0}, reverse=True)
        self.set_meta("default_reminder_minutes", ",".join(str(x) for x in cleaned))
        return cleaned

    def list_all_scheduled_lessons(self, now_utc: datetime | None = None) -> list[Lesson]:
        now = now_utc or datetime.now(timezone.utc)
        cutoff = _to_iso(now - timedelta(hours=2))
        rows = self._conn.execute(
            """
            SELECT l.*, u.name AS author_name
            FROM lessons l
            JOIN users u ON u.user_id = l.author_id
            WHERE l.status = 'scheduled' AND l.starts_at >= ?
            ORDER BY l.starts_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [self._hydrate_lesson(r) for r in rows]

    def get_lesson_reminders(self, lesson_id: int) -> list[dict]:
        rows = self._conn.execute(
            """
            SELECT id, offset_minutes, remind_at, sent_at
            FROM reminders
            WHERE lesson_id = ?
            ORDER BY offset_minutes DESC
            """,
            (lesson_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_lesson(
        self,
        lesson_id: int,
        *,
        title: str | None = None,
        starts_at: datetime | None = None,
        duration_minutes: int | None = None,
        meeting_link: str | None = None,
        student_ids: list[int] | None = None,
        reminder_offsets_minutes: list[int] | None = None,
        now_utc: datetime | None = None,
    ) -> Lesson | None:
        lesson = self.get_lesson(lesson_id)
        if lesson is None:
            return None
        now = now_utc or datetime.now(timezone.utc)
        new_title = title if title is not None else lesson.title
        new_starts = (starts_at or lesson.starts_at).astimezone(timezone.utc)
        new_duration = duration_minutes if duration_minutes is not None else lesson.duration_minutes
        new_link = meeting_link if meeting_link is not None else lesson.meeting_link

        self._conn.execute(
            """
            UPDATE lessons
            SET title = ?, starts_at = ?, duration_minutes = ?, meeting_link = ?
            WHERE id = ?
            """,
            (new_title, _to_iso(new_starts), new_duration, new_link, lesson_id),
        )

        if student_ids is not None:
            existing_rsvp = {s.student_id: s.rsvp_status for s in lesson.students}
            self._conn.execute("DELETE FROM lesson_students WHERE lesson_id = ?", (lesson_id,))
            for sid in dict.fromkeys(student_ids):
                status = existing_rsvp.get(sid, "pending")
                self._conn.execute(
                    "INSERT INTO lesson_students (lesson_id, student_id, rsvp_status) VALUES (?, ?, ?)",
                    (lesson_id, sid, status),
                )

        if reminder_offsets_minutes is not None or starts_at is not None:
            offsets = (
                reminder_offsets_minutes
                if reminder_offsets_minutes is not None
                else [r["offset_minutes"] for r in self.get_lesson_reminders(lesson_id)]
            )
            self._conn.execute("DELETE FROM reminders WHERE lesson_id = ? AND sent_at IS NULL", (lesson_id,))
            for offset in sorted(set(offsets), reverse=True):
                remind_at = new_starts - timedelta(minutes=offset)
                if remind_at > now:
                    self._conn.execute(
                        """
                        INSERT INTO reminders (lesson_id, offset_minutes, remind_at, sent_at)
                        VALUES (?, ?, ?, NULL)
                        """,
                        (lesson_id, offset, _to_iso(remind_at)),
                    )

        self._conn.commit()
        cols = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(lessons)").fetchall()
        }
        if "client_key" not in cols:
            self._conn.execute("ALTER TABLE lessons ADD COLUMN client_key TEXT")
            self._conn.commit()
        return self.get_lesson(lesson_id)
