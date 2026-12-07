#!/usr/bin/env python3
"""Small self-hosted defense scheduler. Python 3.11+, standard library only."""
import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import http.cookies
import json
import logging
import os
import re
import secrets
import signal
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('DATA_DIR', str(ROOT / 'data')))
DB = DATA / 'booking.sqlite3'
CONFIG = {}
STOP = threading.Event()
TZ = ZoneInfo('Europe/Moscow')
LOG = logging.getLogger('defenses')


def connect():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    return c


def init_db():
    DATA.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(connect()) as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT NOT NULL,
          name TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'student', chat_id INTEGER);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS logins(browser TEXT PRIMARY KEY, challenge TEXT UNIQUE NOT NULL,
          expires INTEGER NOT NULL, user_id INTEGER REFERENCES users(id), approved INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS slots(id INTEGER PRIMARY KEY, teacher_id INTEGER NOT NULL REFERENCES users(id),
          starts INTEGER NOT NULL, min_hours REAL NOT NULL, student_id INTEGER REFERENCES users(id),
          repository TEXT, booked_at INTEGER, UNIQUE(teacher_id, starts));
        CREATE INDEX IF NOT EXISTS slots_starts ON slots(starts);
        CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, text TEXT NOT NULL,
          markup TEXT, attempts INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0);
        ''')
        # Additive, repeatable migration: never recreate or replace existing rows.
        if 'full_name' not in {r['name'] for r in c.execute('PRAGMA table_info(slots)')}:
            c.execute('ALTER TABLE slots ADD COLUMN full_name TEXT')
        # Existing slots remain available to every group.
        if 'groups' not in {r['name'] for r in c.execute('PRAGMA table_info(slots)')}:
            c.execute("ALTER TABLE slots ADD COLUMN groups TEXT NOT NULL DEFAULT '[]'")
        user_columns = {r['name'] for r in c.execute('PRAGMA table_info(users)')}
        if 'full_name' not in user_columns:
            c.execute('ALTER TABLE users ADD COLUMN full_name TEXT')
        if 'awaiting_full_name' not in user_columns:
            c.execute('ALTER TABLE users ADD COLUMN awaiting_full_name INTEGER NOT NULL DEFAULT 0')
        c.commit()


def tg(method, payload=None):
    req = urllib.request.Request('https://api.telegram.org/bot' + CONFIG['bot_token'] + '/' + method,
        data=json.dumps(payload or {}).encode(), headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=35) as r:
        result = json.load(r)
    if not result.get('ok'):
        raise RuntimeError('Telegram request failed')
    return result['result']


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def enqueue(c, chat, text, markup=None):
    if chat:
        return c.execute('INSERT INTO outbox(chat_id,text,markup) VALUES(?,?,?)', (chat, text, json.dumps(markup) if markup else None)).lastrowid


def validate_full_name(value):
    if not isinstance(value, str) or any(unicodedata.category(ch).startswith('C') for ch in value):
        raise APIError(400, 'Укажите ФИО: фамилию, имя и отчество, если оно есть')
    value = ' '.join(value.split())
    if not 3 <= len(value) <= 150 or len(value.split()) < 2 or not all(
        unicodedata.category(ch)[0] in ('L', 'M') or ch in " -'’‐‑." for ch in value
    ) or any(not any(ch.isalpha() for ch in part) for part in value.split()):
        raise APIError(400, 'Укажите ФИО: фамилию, имя и отчество, если оно есть (до 150 символов)')
    return value


def save_full_name(c, uid, full_name):
    """Fill missing booking names without changing ownership, time or repository."""
    c.execute('UPDATE users SET full_name=?,awaiting_full_name=0 WHERE id=?', (full_name, uid))
    c.execute("UPDATE slots SET full_name=? WHERE student_id=? AND (full_name IS NULL OR trim(full_name)='')", (full_name, uid))


def request_missing_names(c, now):
    """Explicit one-off rollout operation; one durable reminder per existing student."""
    reminders = []
    users = c.execute("SELECT DISTINCT u.id,u.chat_id FROM slots s JOIN users u ON u.id=s.student_id WHERE s.student_id IS NOT NULL AND s.starts+1200>? AND (s.full_name IS NULL OR trim(s.full_name)='')", (now,)).fetchall()
    for user in users:
        key = 'full_name_request_v1:' + str(user['id'])
        if not user['chat_id'] or c.execute('SELECT 1 FROM settings WHERE key=?', (key,)).fetchone():
            continue
        message_id = enqueue(c, user['chat_id'],
            'Вы уже записаны на защиту домашней работы. Ваша запись и выбранное время сохранены.\n\nПожалуйста, ответьте на это сообщение вашим ФИО: фамилия, имя и отчество (если есть). Мы добавим его к вашей записи. Повторно записываться не нужно.\n\nТакже можно указать ФИО на сайте в своей записи: ' + CONFIG['public_url'],
            {'force_reply': True, 'input_field_placeholder': 'Фамилия Имя Отчество', 'selective': True})
        c.execute('UPDATE users SET awaiting_full_name=1 WHERE id=?', (user['id'],))
        c.execute('INSERT INTO settings(key,value) VALUES(?,?)', (key, str(message_id)))
        reminders.append(message_id)
    return reminders


def slot_time(ts):
    return dt.datetime.fromtimestamp(ts, TZ).strftime('%d.%m.%Y в %H:%M МСК')


def process_update(update):
    """Idempotent updates: DB changes and offset advance are committed together."""
    with contextlib.closing(connect()) as c, c:
        msg = update.get('message', {})
        callback = update.get('callback_query', {})
        if callback:
            msg = callback.get('message', {})
            sender = callback.get('from', {})
        else:
            sender = msg.get('from', {})
        if msg.get('chat', {}).get('type') == 'private' and not sender.get('is_bot') and sender.get('id'):
            uid = sender['id']
            username = sender.get('username', '')
            name = ' '.join(filter(None, [sender.get('first_name'), sender.get('last_name')]))[:150]
            c.execute('INSERT INTO users(id,username,name,chat_id) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name,chat_id=excluded.chat_id',
                      (uid, username, name, uid))
            if username.lower() == CONFIG.get('admin_username', '').lstrip('@').lower():
                claimed = c.execute("SELECT value FROM settings WHERE key='admin_claimed'").fetchone()
                if not claimed:
                    c.execute("UPDATE users SET role='admin' WHERE id=?", (uid,))
                    c.execute("INSERT INTO settings VALUES('admin_claimed',?)", (str(uid),))
            text = msg.get('text', '')
            if callback and callback.get('data', '').startswith('login:'):
                challenge = callback['data'][6:]
                row = c.execute('SELECT * FROM logins WHERE challenge=? AND expires>?', (challenge, int(time.time()))).fetchone()
                if row and row['user_id'] == uid and not row['approved']:
                    c.execute('UPDATE logins SET approved=1 WHERE challenge=?', (challenge,))
                    enqueue(c, uid, 'Вход подтверждён. Вернитесь в браузер — сайт откроется автоматически.')
            elif text.startswith('/start '):
                challenge = text.split(' ', 1)[1].strip()
                row = c.execute('SELECT * FROM logins WHERE challenge=? AND expires>? AND user_id IS NULL', (challenge, int(time.time()))).fetchone()
                if row:
                    c.execute('UPDATE logins SET user_id=? WHERE challenge=?', (uid, challenge))
                    enqueue(c, uid, 'Подтвердите вход на ' + CONFIG['public_url'] + '\nКод в браузере: ' + challenge[-6:].upper() + '\nПодтверждайте только вход, который начали сами.',
                        {'inline_keyboard': [[{'text': 'Подтвердить вход', 'callback_data': 'login:' + challenge}]]})
                else:
                    enqueue(c, uid, 'Ссылка входа истекла или уже использована. Начните вход заново на сайте: ' + CONFIG['public_url'])
            elif text.startswith('/start') or text.startswith('/help'):
                enqueue(c, uid, 'Запись на защиту домашних работ: ' + CONFIG['public_url'] + '\nДля входа нажмите «Войти через Telegram» на сайте. Здесь будут уведомления о записях и отменах.\nЧтобы указать ФИО для существующей записи, отправьте /fio Фамилия Имя Отчество.')
            elif not callback:
                awaiting = c.execute('SELECT awaiting_full_name FROM users WHERE id=?', (uid,)).fetchone()[0]
                is_name_command = text == '/fio' or text.startswith('/fio ')
                if is_name_command or (awaiting and text and not text.startswith('/')):
                    value = text[4:].strip() if is_name_command else text
                    try:
                        full_name = validate_full_name(value)
                    except APIError as exc:
                        c.execute('UPDATE users SET awaiting_full_name=1 WHERE id=?', (uid,))
                        enqueue(c, uid, exc.message + '. Отправьте ФИО одним сообщением. Запись за вами сохранена.')
                    else:
                        save_full_name(c, uid, full_name)
                        enqueue(c, uid, 'Спасибо! ФИО сохранено: ' + full_name + '.\nВаша запись и время защиты сохранены.\n' + CONFIG['public_url'])
        c.execute("INSERT INTO settings VALUES('telegram_offset',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(update['update_id'] + 1),))
    if callback:
        tg('answerCallbackQuery', {'callback_query_id': callback['id']})


def bot_loop():
    verified = False
    while not STOP.is_set():
        try:
            if not verified:
                me = tg('getMe')
                if me['username'] != CONFIG['bot_username']:
                    raise RuntimeError('Configured bot username does not match token')
                if tg('getWebhookInfo').get('url'):
                    LOG.error('Bot has an existing webhook; polling disabled until it is removed by its owner')
                    STOP.wait(60)
                    continue
                verified = True
            with contextlib.closing(connect()) as c:
                row = c.execute("SELECT value FROM settings WHERE key='telegram_offset'").fetchone()
                offset = int(row['value']) if row else 0
            for update in tg('getUpdates', {'offset': offset, 'timeout': 20, 'allowed_updates': ['message', 'callback_query']}):
                process_update(update)
        except Exception as exc:
            LOG.warning('Telegram polling error: %s', type(exc).__name__)
            STOP.wait(5)


def notifications_loop():
    last_cleanup = 0
    while not STOP.wait(2):
        try:
            now = int(time.time())
            with contextlib.closing(connect()) as c, c:
                if now - last_cleanup > 3600:
                    c.execute('DELETE FROM logins WHERE expires<?', (now,))
                    c.execute('DELETE FROM sessions WHERE expires<?', (now,))
                    last_cleanup = now
                rows = c.execute('SELECT * FROM outbox WHERE next_try<=? ORDER BY id LIMIT 10', (now,)).fetchall()
            for row in rows:
                try:
                    payload = {'chat_id': row['chat_id'], 'text': row['text'], 'link_preview_options': {'is_disabled': True}}
                    if row['markup']:
                        payload['reply_markup'] = json.loads(row['markup'])
                    tg('sendMessage', payload)
                except Exception as exc:
                    with contextlib.closing(connect()) as c, c:
                        c.execute('UPDATE outbox SET attempts=attempts+1,next_try=? WHERE id=?',
                            (now + min(3600, 15 * 2 ** min(row['attempts'], 8)), row['id']))
                    LOG.warning('Notification retry %s: %s', row['id'], type(exc).__name__)
                else:
                    with contextlib.closing(connect()) as c, c:
                        c.execute('DELETE FROM outbox WHERE id=?', (row['id'],))
        except Exception as exc:
            LOG.warning('Notification worker error: %s', type(exc).__name__)


class APIError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message


GROUPS = tuple(f'{year}-{semester}' for year in range(251, 259) for semester in (1, 2))


def validate_groups(value):
    if (not isinstance(value, list) or len(value) > len(GROUPS)
            or any(not isinstance(group, str) or group not in GROUPS for group in value)
            or len(value) != len(set(value))):
        raise APIError(400, 'Выберите корректные группы')
    return value


class Handler(BaseHTTPRequestHandler):
    server_version = 'Defenses'
    timeout = 15

    def log_message(self, fmt, *args):
        # Never log cookie, bot challenge, query strings, or request bodies.
        LOG.info('%s %s', self.command, self.path.split('?')[0])

    def send(self, status, value, cookie=None, mime='application/json; charset=utf-8'):
        body = json.dumps(value, ensure_ascii=False).encode() if mime.startswith('application/json') else value
        self.send_response(status)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store' if mime.startswith('application/json') else 'no-cache')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'same-origin')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header('Set-Cookie', cookie)
        self.end_headers()
        self.wfile.write(body)

    def cookie(self, name):
        jar = http.cookies.SimpleCookie()
        try:
            jar.load(self.headers.get('Cookie', ''))
        except http.cookies.CookieError:
            return ''
        return jar[name].value if name in jar else ''

    def set_cookie(self, name, value, age):
        secure = '; Secure' if CONFIG['public_url'].startswith('https://') else ''
        return f'{name}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={age}{secure}'

    def user(self, c, required=True):
        row = c.execute('SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?',
                        (digest(self.cookie('session')), int(time.time()))).fetchone()
        if not row and required:
            raise APIError(401, 'Войдите через Telegram')
        return dict(row) if row else None

    def do_GET(self):
        self.handle_request(False)

    def do_POST(self):
        self.handle_request(True)

    def handle_request(self, post):
        try:
            path = urllib.parse.urlsplit(self.path).path
            if not post and path in ('/', '/app.js', '/style.css'):
                name, mime = {'/': ('index.html', 'text/html; charset=utf-8'), '/app.js': ('app.js', 'text/javascript; charset=utf-8'), '/style.css': ('style.css', 'text/css; charset=utf-8')}[path]
                return self.send(200, (ROOT / 'static' / name).read_bytes(), mime=mime)
            data = {}
            if post:
                # All writes require same origin. This also covers login/logout CSRF.
                if self.headers.get('Origin') != CONFIG['public_url']:
                    raise APIError(403, 'Недопустимый источник запроса')
                length = int(self.headers.get('Content-Length', '0'))
                if not 0 < length <= 8192:
                    raise APIError(413, 'Недопустимый размер запроса')
                if not self.headers.get('Content-Type', '').startswith('application/json'):
                    raise APIError(415, 'Ожидается JSON')
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError()
            with contextlib.closing(connect()) as c:
                return self.api(c, path, post, data)
        except APIError as exc:
            self.send(exc.status, {'error': exc.message})
        except (ValueError, TypeError, KeyError, OverflowError):
            self.send(400, {'error': 'Проверьте введённые данные'})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            LOG.exception('Request failed')
            self.send(500, {'error': 'Не удалось выполнить запрос. Попробуйте ещё раз.'})

    def api(self, c, path, post, data):
        now = int(time.time())
        if path == '/api/health' and not post:
            c.execute('SELECT 1').fetchone()
            return self.send(200, {'ok': True})
        if path == '/api/auth/start' and post:
            with c:
                # Short-lived records; bound anonymous allocation globally.
                c.execute('DELETE FROM logins WHERE expires<?', (now,))
                if c.execute('SELECT count(*) FROM logins').fetchone()[0] >= 500:
                    raise APIError(429, 'Слишком много попыток входа. Попробуйте позже.')
                browser, challenge = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
                c.execute('INSERT INTO logins(browser,challenge,expires) VALUES(?,?,?)', (digest(browser), challenge, now + 600))
            return self.send(200, {'url': f"https://t.me/{CONFIG['bot_username']}?start={challenge}", 'code': challenge[-6:].upper()}, self.set_cookie('login', browser, 600))
        if path == '/api/auth/check' and post:
            with c:
                c.execute('BEGIN IMMEDIATE')
                row = c.execute('SELECT * FROM logins WHERE browser=? AND expires>?', (digest(self.cookie('login')), now)).fetchone()
                if not row or not row['approved']:
                    return self.send(200, {'ready': False})
                token = secrets.token_urlsafe(32)
                c.execute('INSERT INTO sessions VALUES(?,?,?)', (digest(token), row['user_id'], now + 30 * 86400))
                c.execute('DELETE FROM logins WHERE browser=?', (row['browser'],))
            return self.send(200, {'ready': True}, self.set_cookie('session', token, 30 * 86400))
        if path == '/api/logout' and post:
            with c:
                c.execute('DELETE FROM sessions WHERE token=?', (digest(self.cookie('session')),))
            return self.send(200, {'ok': True}, self.set_cookie('session', '', 0))
        user = self.user(c, required=False)
        if path == '/api/me' and not post:
            return self.send(200, {'user': user, 'timezone': 'Europe/Moscow', 'slot_minutes': 20})
        if path == '/api/slots' and not post:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            start = int(params.get('from', [now - 86400])[0])
            end = int(params.get('to', [now + 31 * 86400])[0])
            if end <= start or end - start > 93 * 86400:
                raise APIError(400, 'Выберите период до 93 дней')
            rows = c.execute('SELECT s.*,t.name teacher_name,t.username teacher_username,u.name student_name,u.username student_username FROM slots s JOIN users t ON t.id=s.teacher_id LEFT JOIN users u ON u.id=s.student_id WHERE s.starts>=? AND s.starts<? ORDER BY s.starts,t.name', (start, end)).fetchall()
            result = []
            for r in rows:
                item = {k: r[k] for k in ('id', 'teacher_id', 'starts', 'min_hours', 'teacher_name', 'teacher_username')}
                item['groups'] = json.loads(r['groups'])
                item['occupied'] = r['student_id'] is not None
                item['mine'] = bool(user and r['student_id'] == user['id'])
                item['closed'] = now >= r['starts'] - r['min_hours'] * 3600
                if user and (user['role'] == 'admin' or user['id'] in (r['teacher_id'], r['student_id'])):
                    item.update({k: r[k] for k in ('student_id', 'student_name', 'student_username', 'repository', 'full_name')})
                result.append(item)
            teachers = [dict(r) for r in c.execute("SELECT id,name,username FROM users WHERE role IN ('teacher','admin') ORDER BY name")]
            return self.send(200, {'slots': result, 'teachers': teachers, 'now': now})
        if not user:
            raise APIError(401, 'Войдите через Telegram')
        if path == '/api/profile/name' and post:
            full_name = validate_full_name(data.get('full_name'))
            with c:
                c.execute('BEGIN IMMEDIATE')
                save_full_name(c, user['id'], full_name)
            return self.send(200, {'ok': True, 'full_name': full_name})
        if path == '/api/slots/create' and post:
            if user['role'] not in ('teacher', 'admin'):
                raise APIError(403, 'Только для ассистентов')
            starts = data['starts']
            hours = float(data['min_hours'])
            groups = validate_groups(data.get('groups', []))
            if not isinstance(starts, list) or not 1 <= len(starts) <= 36 or not 0 <= hours <= 720:
                raise APIError(400, 'Допустимо до 36 слотов и от 0 до 720 часов до начала')
            starts = [int(s) for s in starts]
            if len(set(starts)) != len(starts) or any(s <= now or s > now + 366 * 86400 or s % 60 for s in starts):
                raise APIError(400, 'Выберите время в будущем, не дальше одного года')
            with c:
                c.execute('BEGIN IMMEDIATE')
                for ts in starts:
                    overlap = c.execute('SELECT 1 FROM slots WHERE teacher_id=? AND starts<? AND starts+1200>?', (user['id'], ts + 1200, ts)).fetchone()
                    if overlap:
                        raise APIError(409, 'Есть пересечение с существующим слотом. Ничего не добавлено.')
                    c.execute('INSERT INTO slots(teacher_id,starts,min_hours,groups) VALUES(?,?,?,?)', (user['id'], ts, hours, json.dumps(groups)))
            return self.send(200, {'ok': True, 'count': len(starts)})
        if path == '/api/slots/groups' and post:
            groups = validate_groups(data.get('groups'))
            with c:
                c.execute('BEGIN IMMEDIATE')
                slot = c.execute('SELECT teacher_id FROM slots WHERE id=?', (int(data['id']),)).fetchone()
                if not slot:
                    raise APIError(404, 'Слот не найден')
                if user['role'] != 'admin' and (user['role'] != 'teacher' or slot['teacher_id'] != user['id']):
                    raise APIError(403, 'Это чужой слот')
                c.execute('UPDATE slots SET groups=? WHERE id=?', (json.dumps(groups), int(data['id'])))
            return self.send(200, {'ok': True})
        if path == '/api/slots/book' and post:
            full_name = validate_full_name(data.get('full_name'))
            repo = str(data['repository']).strip()
            parsed = urllib.parse.urlsplit(repo)
            if not (1 < len(repo) <= 1000 and parsed.scheme == 'https' and parsed.hostname and '.' in parsed.hostname and parsed.path.strip('/') and not parsed.username and not parsed.password) or any(ord(ch) < 33 for ch in repo):
                raise APIError(400, 'Укажите HTTPS-ссылку на репозиторий, например https://github.com/user/repo')
            with c:
                c.execute('BEGIN IMMEDIATE')
                now = int(time.time())
                slot = c.execute('SELECT s.*,u.chat_id,u.name teacher_name FROM slots s JOIN users u ON u.id=s.teacher_id WHERE s.id=?', (int(data['id']),)).fetchone()
                if not slot:
                    raise APIError(404, 'Слот не найден')
                if slot['teacher_id'] == user['id']:
                    raise APIError(400, 'Нельзя записаться к себе')
                if slot['student_id'] or now >= slot['starts'] - slot['min_hours'] * 3600:
                    raise APIError(409, 'Слот занят или запись уже закрыта')
                allowed_groups = json.loads(slot['groups'])
                if allowed_groups and data.get('group') not in allowed_groups:
                    raise APIError(400, 'Выберите группу, для которой открыт слот')
                conflict = c.execute('SELECT 1 FROM slots WHERE (student_id=? OR teacher_id=?) AND starts<? AND starts+1200>?', (user['id'], user['id'], slot['starts'] + 1200, slot['starts'])).fetchone()
                if conflict:
                    raise APIError(409, 'У вас уже есть запись или слот в это время')
                c.execute('UPDATE slots SET student_id=?,repository=?,booked_at=?,full_name=? WHERE id=?', (user['id'], repo, now, full_name, slot['id']))
                save_full_name(c, user['id'], full_name)
                nick = '@' + user['username'] if user['username'] else 'Telegram ID ' + str(user['id'])
                enqueue(c, slot['chat_id'], f"Новая запись на защиту\n{slot_time(slot['starts'])}–{dt.datetime.fromtimestamp(slot['starts']+1200,TZ).strftime('%H:%M')}\nФИО: {full_name}\nTelegram: {user['name']} ({nick})\nРепозиторий: {repo}\n{CONFIG['public_url']}")
                enqueue(c, user['chat_id'], f"Вы записаны на защиту\n{slot_time(slot['starts'])}\nАссистент: {slot['teacher_name']}\nРепозиторий: {repo}\n{CONFIG['public_url']}")
            return self.send(200, {'ok': True})
        if path in ('/api/slots/cancel', '/api/slots/delete') and post:
            with c:
                c.execute('BEGIN IMMEDIATE')
                slot = c.execute('SELECT s.*,t.chat_id teacher_chat,u.chat_id student_chat FROM slots s JOIN users t ON t.id=s.teacher_id LEFT JOIN users u ON u.id=s.student_id WHERE s.id=?', (int(data['id']),)).fetchone()
                if not slot:
                    raise APIError(404, 'Слот не найден')
                managing = user['role'] == 'admin' or user['id'] == slot['teacher_id']
                if path.endswith('delete'):
                    if not managing:
                        raise APIError(403, 'Это чужой слот')
                    if slot['student_id']:
                        raise APIError(409, 'Сначала отмените запись студента')
                    c.execute('DELETE FROM slots WHERE id=?', (slot['id'],))
                else:
                    if not slot['student_id'] or not (managing or user['id'] == slot['student_id']):
                        raise APIError(403, 'Нет доступа к этой записи')
                    if slot['starts'] <= now and not managing:
                        raise APIError(400, 'Защита уже началась; свяжитесь с ассистентом')
                    enqueue(c, slot['teacher_chat'], f"Запись на {slot_time(slot['starts'])} отменена пользователем {user['name']}.\n{CONFIG['public_url']}")
                    enqueue(c, slot['student_chat'], f"Ваша запись на {slot_time(slot['starts'])} отменена.\n{CONFIG['public_url']}")
                    c.execute('UPDATE slots SET student_id=NULL,repository=NULL,booked_at=NULL,full_name=NULL WHERE id=?', (slot['id'],))
            return self.send(200, {'ok': True})
        if path == '/api/users' and not post and user['role'] == 'admin':
            return self.send(200, {'users': [dict(r) for r in c.execute('SELECT id,name,username,role FROM users ORDER BY name LIMIT 2000')]})
        if path == '/api/users/role' and post:
            if user['role'] != 'admin':
                raise APIError(403, 'Только для администратора')
            role = data['role']
            if role not in ('student', 'teacher'):
                raise APIError(400, 'Недопустимая роль')
            with c:
                c.execute('BEGIN IMMEDIATE')
                target = c.execute('SELECT * FROM users WHERE id=?', (int(data['id']),)).fetchone()
                if not target or target['role'] == 'admin':
                    raise APIError(400, 'Нельзя изменить роль этого пользователя')
                if role == 'student' and c.execute('SELECT 1 FROM slots WHERE teacher_id=? AND starts+1200>?', (target['id'], now)).fetchone():
                    raise APIError(409, 'Сначала удалите будущие слоты ассистента')
                c.execute('UPDATE users SET role=? WHERE id=?', (role, target['id']))
                enqueue(c, target['chat_id'], ('Вам открыт доступ ассистента. ' if role == 'teacher' else 'Теперь у вас роль студента. ') + CONFIG['public_url'])
            return self.send(200, {'ok': True})
        raise APIError(404, 'Не найдено')


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    # Bound the number of threads even under slow connections.
    def __init__(self, *args, **kwargs):
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=16)
        self.capacity = threading.BoundedSemaphore(32)
        super().__init__(*args, **kwargs)

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            self.shutdown_request(request)
            return
        self.pool.submit(self.run_request, request, address)

    def run_request(self, request, address):
        try:
            self.process_request_thread(request, address)
        finally:
            self.capacity.release()


def main():
    global CONFIG
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    CONFIG = json.loads(Path(os.environ.get('CONFIG_FILE', '/etc/defense-booking.json')).read_text())
    init_db()
    # The website starts even when Telegram is temporarily unreachable.
    # Bot identity and webhook ownership are checked by the polling worker.
    if not re.fullmatch(r'[A-Za-z0-9_]{5,32}', CONFIG['bot_username']):
        raise RuntimeError('Invalid bot username')
    threading.Thread(target=bot_loop, daemon=True).start()
    threading.Thread(target=notifications_loop, daemon=True).start()
    server = Server(('127.0.0.1', int(os.environ.get('PORT', '8097'))), Handler)
    def stop(*_):
        STOP.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    LOG.info('Listening on loopback port %s', server.server_port)
    server.serve_forever(poll_interval=0.5)
    server.server_close()
    server.pool.shutdown(wait=True)


if __name__ == '__main__':
    main()
