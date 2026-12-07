#!/usr/bin/env python3
"""Run an isolated, offline demo of the defense booking app.

Usage: DEMO_ORIGIN=http://127.0.0.1:8097 python3 demo.py --host 0.0.0.0 --port 8097
The demo database lives in a temporary directory and is deleted on exit.
"""
import argparse
import contextlib
import datetime as dt
import json
import os
import tempfile
import time
from pathlib import Path

import app


class DemoHandler(app.Handler):
    def api(self, c, path, post, data):
        if path == '/api/demo/login' and post:
            role = data.get('role')
            if role not in ('student', 'teacher', 'admin'):
                raise app.APIError(400, 'Выберите демо-профиль')
            row = c.execute('SELECT id FROM users WHERE role=? ORDER BY id LIMIT 1', (role,)).fetchone()
            if not row:
                raise app.APIError(404, 'Демо-профиль не найден')
            token = app.secrets.token_urlsafe(32)
            with c:
                c.execute('INSERT INTO sessions VALUES(?,?,?)', (app.digest(token), row['id'], int(time.time()) + 86400))
            return self.send(200, {'ok': True}, self.set_cookie('session', token, 86400))
        return super().api(c, path, post, data)

    def handle_request(self, post):
        # Add a visible demo login switcher while reusing the normal app UI.
        if not post and self.path.split('?', 1)[0] == '/':
            html = (app.ROOT / 'static' / 'index.html').read_text()
            html = html.replace('</head>', '<link rel="stylesheet" href="/demo.css"></head>')
            html = html.replace('</main>', '''<aside id="demo-panel">
<strong>Демо-вход</strong><div class="demo-actions">
<button data-role="student">Студент</button><button data-role="teacher">Ассистент</button><button data-role="admin">Администратор</button></div>
<small>Изолированные тестовые данные · без Telegram</small></aside>
<script src="/demo.js" defer></script></main>''')
            return self.send(200, html.encode(), mime='text/html; charset=utf-8')
        if not post and self.path.split('?', 1)[0] == '/demo.js':
            script = '''document.querySelectorAll('#demo-panel [data-role]').forEach(button=>button.onclick=async()=>{button.disabled=true;try{const r=await fetch('/api/demo/login',{method:'POST',headers:{'Content-Type':'application/json','Origin':location.origin},body:JSON.stringify({role:button.dataset.role})});if(!r.ok)throw new Error('Не удалось войти');location.reload()}catch(e){alert(e.message);button.disabled=false}});'''
            return self.send(200, script.encode(), mime='text/javascript; charset=utf-8')
        if not post and self.path.split('?', 1)[0] == '/demo.css':
            css = b'''#demo-panel{position:fixed;right:16px;bottom:16px;z-index:5;background:#fff;border:1px solid #d8d6d0;border-radius:12px;padding:12px;box-shadow:0 4px 24px #0002;font:14px system-ui}#demo-panel .demo-actions{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap}#demo-panel button{cursor:pointer;border:1px solid #d8d6d0;border-radius:7px;background:#f5f4f0;padding:7px 9px}#demo-panel button:hover{background:#e8e5de}#demo-panel small{display:block;margin-top:6px;color:#666}@media(max-width:600px){#demo-panel{left:10px;right:10px;bottom:10px}#demo-panel .demo-actions{justify-content:space-between}}'''
            return self.send(200, css, mime='text/css; charset=utf-8')
        # The production login route could only yield a Telegram URL. Refuse it in demo.
        if post and self.path.split('?', 1)[0] == '/api/auth/start':
            return self.send(400, {'error': 'Используйте кнопки демо-входа внизу страницы'})
        return super().handle_request(post)


def seed():
    app.init_db()
    now = dt.datetime.now(app.TZ)
    today = now.date()
    with contextlib.closing(app.connect()) as c, c:
        c.execute('INSERT INTO users(id,username,name,role,chat_id,full_name) VALUES(1,?,?,\'admin\',NULL,?)',
                  ('demo_admin', 'Демо-администратор', 'Администратор Демонстрационный'))
        c.execute('INSERT INTO users(id,username,name,role,chat_id,full_name) VALUES(2,?,?,\'teacher\',NULL,?)',
                  ('demo_teacher', 'Анна Ассистент', 'Анна Ассистентова'))
        c.execute('INSERT INTO users(id,username,name,role,chat_id,full_name) VALUES(3,?,?,\'student\',NULL,?)',
                  ('demo_student', 'Студент демо', 'Студент Демонстрационный'))
        # Show upcoming slots this week, including open, booked, and group-limited examples.
        starts = []
        first = now.replace(second=0, microsecond=0) + dt.timedelta(hours=3)
        for offset in (0, 20, 40, 60, 80):
            starts.append(int((first + dt.timedelta(minutes=offset)).timestamp()))
        if first.date() != today:
            # Keep one closed example on today's selected calendar day.
            past = dt.datetime.combine(today, dt.time(9), app.TZ)
            c.execute('INSERT INTO slots(teacher_id,starts,min_hours) VALUES(2,?,24)', (int(past.timestamp()),))
        c.execute('INSERT INTO slots(teacher_id,starts,min_hours,student_id,repository,booked_at,full_name,groups) VALUES(2,?,?,NULL,NULL,NULL,NULL,?)',
                  (starts[0], 0, json.dumps([])))
        c.execute('INSERT INTO slots(teacher_id,starts,min_hours,student_id,repository,booked_at,full_name,groups) VALUES(2,?,?,?,?,?,?,?)',
                  (starts[1], 0, 3, 'https://github.com/demo/student-homework', int(time.time()), 'Иванов Иван Иванович', json.dumps(['251-1'])))
        for ts, groups in ((starts[2], ['251-1', '251-2']), (starts[3], []), (starts[4], ['251-2'])):
            c.execute('INSERT INTO slots(teacher_id,starts,min_hours,groups) VALUES(2,?,?,?)', (ts, 1, json.dumps(groups)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default=os.environ.get('DEMO_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.environ.get('PORT', '8098')))
    args = parser.parse_args()
    app.DATA = Path(tempfile.mkdtemp(prefix='defense-booking-demo-'))
    app.DB = app.DATA / 'booking.sqlite3'
    app.CONFIG = {'public_url': os.environ.get('DEMO_ORIGIN', f'http://127.0.0.1:{args.port}'),
                  'bot_username': 'offline_demo_bot', 'admin_username': 'demo_admin'}
    seed()
    server = app.Server((args.host, args.port), DemoHandler)
    print(f'Offline demo listening at {app.CONFIG["public_url"]} (temporary data: {app.DATA})', flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        server.pool.shutdown(wait=True)
        app.STOP.set()
        import shutil
        shutil.rmtree(app.DATA, ignore_errors=True)


if __name__ == '__main__':
    main()
