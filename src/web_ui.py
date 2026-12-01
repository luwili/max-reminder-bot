from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import datetime, timezone, tzinfo
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from src.formatting import RSVP_LABELS, format_offset
from src.max_client import MaxClient
from src.scheduler import send_lesson_reminder
from src.storage import Lesson, Storage

logger = logging.getLogger(__name__)

HTML_PAGE = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MAX Бот — Панель расписания и напоминаний</title>
  <script src="https://st.max.ru/js/max-web-app.js"></script>
  <style>
    :root {
      --bg: #0f172a;
      --card: #1e293b;
      --card-2: #263349;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #3b82f6;
      --accent-hover: #2563eb;
      --ok: #22c55e;
      --warn: #f59e0b;
      --danger: #ef4444;
      --radius: 14px;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    .container {
      max-width: 1120px;
      margin: 0 auto;
      padding: 24px 16px 60px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      margin-bottom: 24px;
    }
    h1 { font-size: 1.5rem; margin: 0; }
    .subtitle { color: var(--muted); font-size: 0.92rem; }
    .grid {
      display: grid;
      grid-template-columns: 1.1fr 0.9fr;
      gap: 20px;
      align-items: start;
    }
    @media (max-width: 860px) { .grid { grid-template-columns: 1fr; } }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 20px;
      margin-bottom: 20px;
    }
    .card h2 {
      margin: 0 0 14px;
      font-size: 1.12rem;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    label {
      display: block;
      font-size: 0.85rem;
      color: var(--muted);
      margin-bottom: 6px;
      margin-top: 12px;
    }
    input[type="text"], input[type="date"], input[type="time"], input[type="number"], select {
      width: 100%;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text);
      font-size: 0.95rem;
    }
    .row-2 {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 12px;
    }
    .chips {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 8px;
    }
    .chip {
      border: 1px solid var(--border);
      background: var(--card-2);
      color: var(--text);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.85rem;
      cursor: pointer;
      user-select: none;
      transition: 0.15s;
    }
    .chip:hover { border-color: var(--accent); }
    .chip.active {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
      font-weight: 600;
    }
    .btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 10px 16px;
      border-radius: 10px;
      border: none;
      font-size: 0.92rem;
      font-weight: 600;
      cursor: pointer;
      transition: 0.15s;
    }
    .btn-primary { background: var(--accent); color: #fff; }
    .btn-primary:hover { background: var(--accent-hover); }
    .btn-secondary { background: var(--card-2); color: var(--text); border: 1px solid var(--border); }
    .btn-danger { background: rgba(239,68,68,0.16); color: #fca5a5; border: 1px solid rgba(239,68,68,0.35); }
    .btn-sm { padding: 6px 10px; font-size: 0.82rem; border-radius: 8px; }
    .lesson-item {
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 14px;
      margin-bottom: 12px;
    }
    .lesson-head {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
    }
    .lesson-title { font-weight: 700; font-size: 1rem; }
    .lesson-meta { color: var(--muted); font-size: 0.86rem; margin-top: 4px; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.78rem;
      background: rgba(59,130,246,0.18);
      color: #93c5fd;
      margin-right: 6px;
      margin-top: 4px;
    }
    .badge.sent { background: rgba(34,197,94,0.18); color: #86efac; }
    .actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
    .toast {
      position: fixed;
      right: 20px;
      bottom: 20px;
      background: #0b1220;
      border: 1px solid var(--accent);
      color: var(--text);
      padding: 12px 16px;
      border-radius: 12px;
      box-shadow: 0 10px 30px rgba(0,0,0,0.4);
      display: none;
      z-index: 100;
    }
    .student-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-height: 180px;
      overflow-y: auto;
      padding: 8px;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
    }
    .student-row {
      display: flex;
      align-items: center;
      gap: 8px;
      font-size: 0.9rem;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div>
        <h1>🔔 MAX Бот — Расписание и напоминания</h1>
        <div class="subtitle">Графическая панель управления занятиями, временем и уведомлениями в MAX</div>
      </div>
      <button class="btn btn-secondary" onclick="loadState()">🔄 Обновить</button>
    </header>

    <div class="grid">
      <div>
        <div class="card">
          <h2>➕ Новое занятие</h2>
          <label>Название занятия</label>
          <input type="text" id="lessonTitle" placeholder="Например: Алгебра — подготовка к ЕГЭ" />

          <label>Автор занятия (преподаватель)</label>
          <select id="authorSelect"></select>

          <div class="row-2">
            <div>
              <label>Дата</label>
              <input type="date" id="lessonDate" />
            </div>
            <div>
              <label>Время</label>
              <input type="time" id="lessonTime" value="18:00" />
            </div>
          </div>

          <div class="chips" id="timeChips">
            <span class="chip" onclick="setTime('10:00')">10:00</span>
            <span class="chip" onclick="setTime('12:00')">12:00</span>
            <span class="chip" onclick="setTime('14:00')">14:00</span>
            <span class="chip" onclick="setTime('16:00')">16:00</span>
            <span class="chip active" onclick="setTime('18:00')">18:00</span>
            <span class="chip" onclick="setTime('19:00')">19:00</span>
            <span class="chip" onclick="setTime('20:00')">20:00</span>
            <span class="chip" onclick="setTime('21:00')">21:00</span>
          </div>

          <label>Длительность (минуты)</label>
          <div class="chips" id="durChips">
            <span class="chip" onclick="setDuration(30)">30 мин</span>
            <span class="chip" onclick="setDuration(45)">45 мин</span>
            <span class="chip active" onclick="setDuration(60)">60 мин</span>
            <span class="chip" onclick="setDuration(90)">90 мин</span>
            <span class="chip" onclick="setDuration(120)">120 мин</span>
          </div>
          <input type="number" id="lessonDuration" value="60" min="5" style="margin-top:8px" />

          <label>За сколько напоминать (ученикам и автору)</label>
          <div class="chips" id="lessonReminderChips"></div>
          <div class="row-2" style="margin-top:8px">
            <input type="number" id="customReminderMin" placeholder="Свой интервал (мин), напр. 45" min="1" />
            <button class="btn btn-secondary" type="button" onclick="addCustomReminder()">+ Добавить интервал</button>
          </div>

          <label>Ученики</label>
          <div class="student-list" id="studentCheckboxes"></div>
          <div class="actions" style="margin-top:8px">
            <button class="btn btn-secondary btn-sm" type="button" onclick="toggleAllStudents(true)">Выбрать всех</button>
            <button class="btn btn-secondary btn-sm" type="button" onclick="toggleAllStudents(false)">Снять выбор</button>
          </div>

          <label>Ссылка на занятие (необязательно)</label>
          <input type="text" id="lessonLink" placeholder="https://..." />

          <div class="actions" style="margin-top:16px">
            <button class="btn btn-primary" onclick="createLesson()">✅ Создать занятие и запланировать напоминания</button>
          </div>
        </div>
      </div>

      <div>
        <div class="card">
          <h2>⚙️ Настройки напоминаний по умолчанию</h2>
          <div class="subtitle" style="margin-bottom:10px">Используются при создании занятий через чат MAX</div>
          <div class="chips" id="defaultReminderChips"></div>
          <div class="actions" style="margin-top:14px">
            <button class="btn btn-primary btn-sm" onclick="saveDefaultSettings()">💾 Сохранить настройки</button>
          </div>
        </div>

        <div class="card">
          <h2>📅 Предстоящие занятия</h2>
          <div id="lessonsList">Загрузка...</div>
        </div>

        <div class="card">
          <h2>👥 Пользователи в боте</h2>
          <div id="usersList">Загрузка...</div>
        </div>
      </div>
    </div>
  </div>
  <div class="toast" id="toast"></div>

  <script>
    const PRESETS = [
      { min: 1440, label: 'За 24 часа' },
      { min: 120, label: 'За 2 часа' },
      { min: 60, label: 'За 1 час' },
      { min: 30, label: 'За 30 мин' },
      { min: 15, label: 'За 15 мин' },
      { min: 5, label: 'За 5 мин' },
    ];
    let state = { users: [], lessons: [], default_reminders: [1440, 60, 15] };
    let selectedLessonReminders = new Set([1440, 60, 15]);
    let selectedDefaultReminders = new Set([1440, 60, 15]);

    function showToast(msg) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.style.display = 'block';
      setTimeout(() => { el.style.display = 'none'; }, 3500);
    }

    function setDefaultDate() {
      const dateInput = document.getElementById('lessonDate');
      if (!dateInput.value) {
        const now = new Date();
        dateInput.value = now.toISOString().slice(0, 10);
      }
    }

    function setTime(val) {
      document.getElementById('lessonTime').value = val;
      document.querySelectorAll('#timeChips .chip').forEach(c => {
        c.classList.toggle('active', c.textContent === val);
      });
    }

    function setDuration(val) {
      document.getElementById('lessonDuration').value = val;
      document.querySelectorAll('#durChips .chip').forEach(c => {
        c.classList.toggle('active', c.textContent.startsWith(String(val) + ' '));
      });
    }

    function renderReminderChips(containerId, activeSet, onToggle) {
      const el = document.getElementById(containerId);
      el.innerHTML = '';
      const allMins = new Set([...PRESETS.map(p => p.min), ...activeSet]);
      [...allMins].sort((a, b) => b - a).forEach(min => {
        const preset = PRESETS.find(p => p.min === min);
        const label = preset ? preset.label : `За ${min} мин`;
        const chip = document.createElement('span');
        chip.className = 'chip' + (activeSet.has(min) ? ' active' : '');
        chip.textContent = label;
        chip.onclick = () => {
          if (activeSet.has(min)) activeSet.delete(min);
          else activeSet.add(min);
          onToggle();
        };
        el.appendChild(chip);
      });
    }

    function addCustomReminder() {
      const inp = document.getElementById('customReminderMin');
      const val = parseInt(inp.value, 10);
      if (!val || val < 1) return;
      selectedLessonReminders.add(val);
      inp.value = '';
      renderReminderChips('lessonReminderChips', selectedLessonReminders, () =>
        renderReminderChips('lessonReminderChips', selectedLessonReminders, () => {})
      );
      renderAllChips();
    }

    function renderAllChips() {
      renderReminderChips('lessonReminderChips', selectedLessonReminders, renderAllChips);
      renderReminderChips('defaultReminderChips', selectedDefaultReminders, renderAllChips);
    }

    function toggleAllStudents(checked) {
      document.querySelectorAll('.stu-cb').forEach(cb => { cb.checked = checked; });
    }

    async function loadState() {
      const res = await fetch('/api/state');
      state = await res.json();
      selectedDefaultReminders = new Set(state.default_reminders);
      selectedLessonReminders = new Set(state.default_reminders);
      renderAllChips();
      renderUsersAndSelects();
      renderLessons();
      setDefaultDate();
    }

    function renderUsersAndSelects() {
      const authors = state.users.filter(u => u.role === 'author');
      const students = state.users.filter(u => u.role === 'student');

      const authorSel = document.getElementById('authorSelect');
      authorSel.innerHTML = '';
      if (authors.length === 0) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = 'Нет авторов (выберите роль в боте /role author)';
        authorSel.appendChild(opt);
      } else {
        authors.forEach(a => {
          const opt = document.createElement('option');
          opt.value = a.user_id;
          opt.textContent = `${a.name} (ID: ${a.user_id})`;
          authorSel.appendChild(opt);
        });
      }

      const stuBox = document.getElementById('studentCheckboxes');
      stuBox.innerHTML = '';
      if (students.length === 0) {
        stuBox.innerHTML = '<div class="subtitle">Ученики появятся после нажатия /start в боте</div>';
      } else {
        students.forEach(s => {
          const row = document.createElement('label');
          row.className = 'student-row';
          row.style.margin = '0';
          row.innerHTML = `<input type="checkbox" class="stu-cb" value="${s.user_id}" checked /> <span>${s.name} (ID: ${s.user_id})</span>`;
          stuBox.appendChild(row);
        });
      }

      const usersList = document.getElementById('usersList');
      if (state.users.length === 0) {
        usersList.innerHTML = '<div class="subtitle">Пользователей пока нет</div>';
      } else {
        usersList.innerHTML = state.users.map(u => `
          <div class="lesson-item" style="display:flex;justify-content:space-between;align-items:center;padding:10px 12px;">
            <div>
              <strong>${u.name}</strong> <span class="subtitle">(ID: ${u.user_id})</span><br/>
              <span class="badge">${u.role === 'author' ? '👨‍🏫 Автор' : '🎓 Ученик'}</span>
            </div>
            <button class="btn btn-secondary btn-sm" onclick="switchRole(${u.user_id}, '${u.role === 'author' ? 'student' : 'author'}')">
              Сделать ${u.role === 'author' ? 'учеником' : 'автором'}
            </button>
          </div>
        `).join('');
      }
    }

    function renderLessons() {
      const box = document.getElementById('lessonsList');
      if (state.lessons.length === 0) {
        box.innerHTML = '<div class="subtitle">Предстоящих занятий пока нет</div>';
        return;
      }
      box.innerHTML = state.lessons.map(l => {
        const rems = l.reminders.map(r =>
          `<span class="badge ${r.sent_at ? 'sent' : ''}">${r.offset_label} ${r.sent_at ? '✓' : ''}</span>`
        ).join('');
        const stus = l.students.map(s =>
          `<div>• ${s.name} — ${s.rsvp_label}</div>`
        ).join('') || '<div class="subtitle">Ученики не назначены</div>';
        return `
          <div class="lesson-item">
            <div class="lesson-head">
              <div>
                <div class="lesson-title">#${l.id} ${l.title}</div>
                <div class="lesson-meta">🕒 ${l.starts_local} · ${l.duration_minutes} мин · 👨‍🏫 ${l.author_name}</div>
              </div>
            </div>
            <div style="margin-top:6px">${rems}</div>
            <div style="margin-top:8px;font-size:0.88rem">${stus}</div>
            <div class="actions">
              <button class="btn btn-primary btn-sm" onclick="remindNow(${l.id})">📨 Напомнить сейчас</button>
              <button class="btn btn-secondary btn-sm" onclick="reschedulePrompt(${l.id}, '${l.date_iso}', '${l.time_iso}')">🕒 Перенести время</button>
              <button class="btn btn-danger btn-sm" onclick="cancelLesson(${l.id})">🚫 Отменить</button>
            </div>
          </div>
        `;
      }).join('');
    }

    async function createLesson() {
      const authorId = parseInt(document.getElementById('authorSelect').value, 10);
      const title = document.getElementById('lessonTitle').value.trim();
      const date = document.getElementById('lessonDate').value;
      const time = document.getElementById('lessonTime').value;
      const duration = parseInt(document.getElementById('lessonDuration').value, 10) || 60;
      const link = document.getElementById('lessonLink').value.trim() || null;
      const studentIds = [...document.querySelectorAll('.stu-cb:checked')].map(cb => parseInt(cb.value, 10));
      const offsets = [...selectedLessonReminders];

      if (!authorId) return showToast('Выберите автора занятия');
      if (!title) return showToast('Введите название занятия');
      if (!date || !time) return showToast('Укажите дату и время');

      const res = await fetch('/api/lessons', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          author_id: authorId,
          title,
          starts_local: `${date} ${time}`,
          duration_minutes: duration,
          student_ids: studentIds,
          reminder_offsets_minutes: offsets,
          meeting_link: link,
        }),
      });
      const data = await res.json();
      if (!res.ok) return showToast('Ошибка: ' + (data.error || res.status));
      document.getElementById('lessonTitle').value = '';
      showToast('Занятие создано и напоминания запланированы!');
      await loadState();
    }

    async function saveDefaultSettings() {
      const res = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ default_reminders: [...selectedDefaultReminders] }),
      });
      if (res.ok) {
        showToast('Настройки напоминаний сохранены');
        await loadState();
      }
    }

    async function remindNow(lessonId) {
      const res = await fetch(`/api/lessons/${lessonId}/remind`, { method: 'POST' });
      const data = await res.json();
      showToast(`Отправлено сообщений: ${data.sent}, ошибок: ${data.failed}`);
      await loadState();
    }

    async function reschedulePrompt(lessonId, curDate, curTime) {
      const next = prompt('Введите новую дату и время (ГГГГ-ММ-ДД ЧЧ:ММ):', `${curDate} ${curTime}`);
      if (!next) return;
      const res = await fetch(`/api/lessons/${lessonId}/reschedule`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ starts_local: next }),
      });
      const data = await res.json();
      if (!res.ok) return showToast('Ошибка: ' + (data.error || res.status));
      showToast('Время занятия обновлено!');
      await loadState();
    }

    async function cancelLesson(lessonId) {
      if (!confirm(`Отменить занятие #${lessonId}?`)) return;
      await fetch(`/api/lessons/${lessonId}/cancel`, { method: 'POST' });
      showToast('Занятие отменено');
      await loadState();
    }

    async function switchRole(userId, role) {
      await fetch(`/api/users/${userId}/role`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ role }),
      });
      showToast('Роль обновлена');
      await loadState();
    }

    async function initMaxWebApp() {
      try {
        if (window.WebApp) {
          window.WebApp.ready();
          const u = window.WebApp.initDataUnsafe && window.WebApp.initDataUnsafe.user;
          if (u && u.id) {
            const name = [u.first_name, u.last_name].filter(Boolean).join(' ') || u.username || ('User ' + u.id);
            await fetch('/api/webapp/auth', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ user_id: u.id, name, username: u.username || null }),
            });
          }
        }
      } catch (e) {
        console.warn('MAX WebApp init skipped:', e);
      }
      await loadState();
    }

    initMaxWebApp();
  </script>
</body>
</html>
"""


def _serialize_lesson(storage: Storage, lesson: Lesson, tz: tzinfo) -> dict[str, Any]:
    local_dt = lesson.starts_at.astimezone(tz)
    reminders = storage.get_lesson_reminders(lesson.id)
    return {
        "id": lesson.id,
        "title": lesson.title,
        "author_id": lesson.author_id,
        "author_name": lesson.author_name,
        "starts_local": local_dt.strftime("%d.%m.%Y %H:%M"),
        "date_iso": local_dt.strftime("%Y-%m-%d"),
        "time_iso": local_dt.strftime("%H:%M"),
        "duration_minutes": lesson.duration_minutes,
        "meeting_link": lesson.meeting_link,
        "students": [
            {
                "student_id": s.student_id,
                "name": s.name,
                "rsvp_status": s.rsvp_status,
                "rsvp_label": RSVP_LABELS.get(s.rsvp_status, s.rsvp_status),
            }
            for s in lesson.students
        ],
        "reminders": [
            {
                "id": r["id"],
                "offset_minutes": r["offset_minutes"],
                "offset_label": format_offset(r["offset_minutes"]),
                "sent_at": r["sent_at"],
            }
            for r in reminders
        ],
    }


def start_web_server(
    *,
    storage: Storage,
    client: MaxClient,
    loop: asyncio.AbstractEventLoop,
    tz: tzinfo,
    fallback_reminders: list[int],
    host: str = "127.0.0.1",
    port: int = 8080,
) -> ThreadingHTTPServer:
    """Start the local graphical Web UI server in a daemon thread."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            logger.debug("WebUI: " + format, *args)

        def _send_json(self, status: int, payload: Any) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/":
                raw = HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/state":
                users = [
                    {"user_id": u.user_id, "name": u.name, "username": u.username, "role": u.role}
                    for u in storage.list_users()
                ]
                lessons = [
                    _serialize_lesson(storage, l, tz)
                    for l in storage.list_all_scheduled_lessons()
                ]
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "users": users,
                        "lessons": lessons,
                        "default_reminders": storage.get_default_reminders(fallback_reminders),
                    },
                )
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                if path == "/api/webapp/auth":
                    body = self._read_json()
                    uid = int(body["user_id"])
                    name = str(body.get("name") or f"User {uid}")
                    username = body.get("username")
                    existing = storage.get_user(uid)
                    role = existing.role if existing else ("author" if not storage.list_users(role="author") else "student")
                    user = storage.upsert_user(uid, name, username, role=role)
                    self._send_json(HTTPStatus.OK, {"user_id": user.user_id, "role": user.role})
                    return

                if path == "/api/settings":
                    body = self._read_json()
                    updated = storage.set_default_reminders(body.get("default_reminders") or [60, 15])
                    self._send_json(HTTPStatus.OK, {"default_reminders": updated})
                    return

                if path == "/api/lessons":
                    body = self._read_json()
                    dt = datetime.strptime(body["starts_local"].strip(), "%Y-%m-%d %H:%M")
                    starts_utc = dt.replace(tzinfo=tz).astimezone(timezone.utc)
                    lesson = storage.create_lesson(
                        title=body["title"].strip(),
                        author_id=int(body["author_id"]),
                        starts_at=starts_utc,
                        duration_minutes=max(5, int(body.get("duration_minutes", 60))),
                        student_ids=[int(x) for x in body.get("student_ids", [])],
                        reminder_offsets_minutes=[
                            int(x) for x in body.get("reminder_offsets_minutes", fallback_reminders)
                        ],
                        meeting_link=body.get("meeting_link"),
                    )
                    self._send_json(HTTPStatus.OK, _serialize_lesson(storage, lesson, tz))
                    return

                parts = [p for p in path.split("/") if p]
                if len(parts) == 4 and parts[0] == "api" and parts[1] == "lessons":
                    lesson_id = int(parts[2])
                    action = parts[3]
                    if action == "remind":
                        lesson = storage.get_lesson(lesson_id)
                        if lesson is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Lesson not found"})
                            return
                        fut = asyncio.run_coroutine_threadsafe(
                            send_lesson_reminder(client, lesson, 0, tz), loop
                        )
                        sent, failed = fut.result(timeout=15)
                        self._send_json(HTTPStatus.OK, {"sent": sent, "failed": failed})
                        return

                    if action == "reschedule":
                        body = self._read_json()
                        dt = datetime.strptime(body["starts_local"].strip(), "%Y-%m-%d %H:%M")
                        starts_utc = dt.replace(tzinfo=tz).astimezone(timezone.utc)
                        updated = storage.update_lesson(lesson_id, starts_at=starts_utc)
                        if updated is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Lesson not found"})
                            return
                        self._send_json(HTTPStatus.OK, _serialize_lesson(storage, updated, tz))
                        return

                    if action == "cancel":
                        lesson = storage.get_lesson(lesson_id)
                        if lesson is None:
                            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Lesson not found"})
                            return
                        storage.cancel_lesson(lesson_id, lesson.author_id)
                        self._send_json(HTTPStatus.OK, {"ok": True})
                        return

                if len(parts) == 4 and parts[0] == "api" and parts[1] == "users" and parts[3] == "role":
                    user_id = int(parts[2])
                    body = self._read_json()
                    user = storage.get_user(user_id)
                    if user is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": "User not found"})
                        return
                    storage.upsert_user(user.user_id, user.name, user.username, role=body["role"])
                    self._send_json(HTTPStatus.OK, {"ok": True})
                    return

                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    server = ThreadingHTTPServer((host, port), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Graphical Web UI running at http://%s:%d", host, port)
    return server
