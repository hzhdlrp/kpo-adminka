import concurrent.futures
import contextlib
import http.client
import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        app.DATA = Path(self.temp.name)
        app.DB = app.DATA / 'test.sqlite3'
        app.CONFIG = {'public_url': 'http://localhost', 'bot_username': 'fake_test_bot', 'admin_username': 'owner'}
        app.init_db()
        with contextlib.closing(app.connect()) as c, c:
            for uid, role in [(1, 'admin'), (2, 'teacher'), (3, 'student'), (4, 'student')]:
                c.execute('INSERT INTO users(id,username,name,role,chat_id) VALUES(?,?,?,?,?)', (uid, 'user'+str(uid), 'Person '+str(uid), role, uid))
                c.execute('INSERT INTO sessions VALUES(?,?,?)', (app.digest('session'+str(uid)), uid, int(time.time())+1000))
        self.server = app.Server(('127.0.0.1', 0), app.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.ts = (int(time.time()) // 60 + 300) * 60

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.server.pool.shutdown(wait=True)
        self.thread.join()
        self.temp.cleanup()

    def request(self, path, data=None, uid=None, cookie=None, origin='http://localhost'):
        conn = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        headers = {}
        if uid:
            headers['Cookie'] = 'session=session'+str(uid)
        if cookie:
            headers['Cookie'] = cookie
        if data is not None:
            headers.update({'Content-Type': 'application/json', 'Origin': origin})
        conn.request('GET' if data is None else 'POST', path, json.dumps(data) if data is not None else None, headers)
        response = conn.getresponse()
        status, cookies = response.status, response.getheader('Set-Cookie')
        result = json.loads(response.read())
        conn.close()
        return status, result, cookies

    def create(self, ts=None, min_hours=0, uid=2, groups=None):
        payload = {'starts': [ts or self.ts], 'min_hours': min_hours}
        if groups is not None:
            payload['groups'] = groups
        return self.request('/api/slots/create', payload, uid)

    def slots(self, uid=None):
        return self.request('/api/slots?from='+str(self.ts-86400)+'&to='+str(self.ts+7*86400), uid=uid)[1]['slots']

    def book(self, slot, uid=3):
        return self.request('/api/slots/book', {'id': slot, 'repository': 'https://github.com/student/homework', 'full_name': 'Иванов Иван Иванович'}, uid)

    def test_permissions_and_origin(self):
        self.assertEqual(self.create(uid=3)[0], 403)
        self.assertEqual(self.request('/api/slots/create', {'starts':[self.ts],'min_hours':0})[0], 401)
        self.assertEqual(self.request('/api/logout', {}, uid=2, origin='https://evil.example')[0], 403)
        self.assertEqual(self.request('/api/users', uid=2)[0], 404)
        self.assertEqual(self.request('/api/users/role', {'id':3,'role':'teacher'}, uid=2)[0], 403)

    def test_group_metadata_validation_and_slots_contract(self):
        valid = ['251-1', '258-2']
        self.assertEqual(self.create(groups=valid)[0], 200)
        self.assertEqual(self.slots()[0]['groups'], valid)
        self.create(self.ts + 1200)
        self.assertEqual(self.slots()[1]['groups'], [])
        for invalid in ('251-1', ['250-1'], ['259-2'], ['251-3'], ['251-1', '251-1'], [1]):
            status, _, _ = self.request('/api/slots/create', {'starts':[self.ts+2400], 'min_hours':0, 'groups':invalid}, uid=2)
            self.assertEqual(status, 400)
        # Group-specific slots use a self-declared group; universal slots need none.
        slot = self.slots()[0]['id']
        payload = {'id':slot, 'repository':'https://github.com/student/homework', 'full_name':'Иванов Иван Иванович'}
        self.assertEqual(self.request('/api/slots/book', payload, uid=3)[0], 400)
        payload['group'] = '250-1'
        self.assertEqual(self.request('/api/slots/book', payload, uid=3)[0], 400)
        payload['group'] = '251-1'
        self.assertEqual(self.request('/api/slots/book', payload, uid=3)[0], 200)

    def test_change_groups_keeps_occupied_booking_and_checks_permissions(self):
        self.create()
        slot_id = self.slots()[0]['id']
        self.assertEqual(self.book(slot_id)[0], 200)
        with contextlib.closing(app.connect()) as c, c:
            c.execute("UPDATE users SET role='teacher' WHERE id=4")
        before = self.slots(uid=2)[0]
        payload = {'id': slot_id, 'groups': ['251-1', '258-2']}
        self.assertEqual(self.request('/api/slots/groups', payload, uid=3)[0], 403)
        self.assertEqual(self.request('/api/slots/groups', payload, uid=4)[0], 403)
        self.assertEqual(self.request('/api/slots/groups', {**payload, 'groups': ['259-1']}, uid=2)[0], 400)
        self.assertEqual(self.request('/api/slots/groups', payload, uid=2)[0], 200)
        after = self.slots(uid=2)[0]
        self.assertEqual(after.pop('groups'), payload['groups'])
        before.pop('groups')
        self.assertEqual(after, before)
        self.assertEqual(self.request('/api/slots/groups', {**payload, 'groups': []}, uid=1)[0], 200)
        self.assertEqual(self.slots(uid=2)[0]['groups'], [])

    def test_booking_is_private_and_enqueues_notifications(self):
        self.assertEqual(self.create()[0], 200)
        slot = self.slots()[0]['id']
        self.assertEqual(self.book(slot)[0], 200)
        public = self.slots()[0]
        self.assertTrue(public['occupied'])
        for uid in (None, 4):
            for field in ('student_name', 'student_username', 'repository', 'student_id', 'full_name'):
                self.assertNotIn(field, self.slots(uid)[0])
        for uid in (1, 2, 3):
            self.assertEqual(self.slots(uid)[0]['student_username'], 'user3')
            self.assertEqual(self.slots(uid)[0]['full_name'], 'Иванов Иван Иванович')
        with contextlib.closing(app.connect()) as c:
            notifications = c.execute('SELECT * FROM outbox ORDER BY id').fetchall()
            self.assertEqual(len(notifications), 2)
            self.assertIn('@user3', notifications[0]['text'])
            self.assertIn('https://github.com/student/homework', notifications[0]['text'])

    def test_concurrent_booking_only_one_succeeds(self):
        self.create()
        slot = self.slots()[0]['id']
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda uid: self.book(slot, uid)[0], [3, 4]))
        self.assertEqual(sorted(results), [200, 409])
        with contextlib.closing(app.connect()) as c:
            self.assertEqual(c.execute('SELECT count(*) FROM outbox').fetchone()[0], 2)

    def test_cutoff_enforced_on_server(self):
        self.create(min_hours=6)
        self.assertEqual(self.book(self.slots()[0]['id'])[0], 409)
        self.assertTrue(self.slots()[0]['closed'])

    def test_overlapping_slots_rollback_whole_batch(self):
        self.create()
        self.assertEqual(self.create(self.ts+600)[0], 409)
        status, _, _ = self.request('/api/slots/create', {'starts':[self.ts+2400,self.ts+600], 'min_hours':0}, uid=2)
        self.assertEqual(status, 409)
        self.assertEqual(len(self.slots()), 1)
        self.assertEqual(self.create(self.ts+1200)[0], 200)

    def test_student_cannot_double_book_or_book_self(self):
        self.create()
        self.create(self.ts, uid=1)
        slots = self.slots()
        self.assertEqual(self.book(slots[0]['id'])[0], 200)
        self.assertEqual(self.book(slots[1]['id'])[0], 409)
        own = next(s for s in slots if s['teacher_id']==2)
        self.assertEqual(self.book(own['id'], uid=2)[0], 400)

    def test_cancel_and_delete_ownership(self):
        self.create()
        slot = self.slots()[0]['id']
        self.book(slot)
        self.assertEqual(self.request('/api/slots/delete', {'id':slot}, uid=2)[0], 409)
        self.assertEqual(self.request('/api/slots/cancel', {'id':slot}, uid=4)[0], 403)
        self.assertEqual(self.request('/api/slots/cancel', {'id':slot}, uid=3)[0], 200)
        self.assertFalse(self.slots()[0]['occupied'])
        self.assertEqual(self.request('/api/slots/delete', {'id':slot}, uid=3)[0], 403)
        self.assertEqual(self.request('/api/slots/delete', {'id':slot}, uid=2)[0], 200)

    def test_role_assignment_and_demotion_guard(self):
        self.assertEqual(self.request('/api/users/role', {'id':3,'role':'teacher'}, uid=1)[0], 200)
        self.assertEqual(self.create(uid=3)[0], 200)
        self.assertEqual(self.request('/api/users/role', {'id':3,'role':'student'}, uid=1)[0], 409)
        self.assertEqual(self.request('/api/users/role', {'id':1,'role':'student'}, uid=1)[0], 400)

    def test_bad_repository_is_rejected(self):
        self.create()
        slot = self.slots()[0]['id']
        for repo in ('javascript:alert(1)', 'http://example.com/repo', 'https://github.com', 'https://user:secret@example.com/repo', 'https://example.com/repo\nx'):
            self.assertEqual(self.request('/api/slots/book', {'id':slot,'repository':repo,'full_name':'Иванов Иван Иванович'}, uid=3)[0], 400)

    def test_full_name_required_for_new_booking(self):
        self.create()
        slot = self.slots()[0]['id']
        for name in (None, '', 'Иван', 'Иванов 123', 'Иванов\nИван', '<script> alert'):
            payload = {'id':slot,'repository':'https://github.com/student/homework'}
            if name is not None:
                payload['full_name'] = name
            self.assertEqual(self.request('/api/slots/book', payload, uid=3)[0], 400)
        self.assertFalse(self.slots()[0]['occupied'])

    def test_legacy_booking_can_be_completed_without_losing_any_booking_fields(self):
        self.create()
        self.create(self.ts+1200)
        slots = self.slots()
        self.book(slots[0]['id'], uid=3)
        self.book(slots[1]['id'], uid=4)
        columns = 'id,teacher_id,starts,min_hours,student_id,repository,booked_at'
        with contextlib.closing(app.connect()) as c, c:
            c.execute('UPDATE slots SET full_name=NULL')
            before = [tuple(r) for r in c.execute('SELECT '+columns+' FROM slots ORDER BY id')]
        self.assertEqual(self.request('/api/profile/name', {'full_name':'Петров Пётр'}, uid=3)[0], 200)
        with contextlib.closing(app.connect()) as c:
            after = [tuple(r) for r in c.execute('SELECT '+columns+' FROM slots ORDER BY id')]
            self.assertEqual(before, after)
            self.assertEqual(c.execute('SELECT full_name FROM slots WHERE student_id=3').fetchone()[0], 'Петров Пётр')
            self.assertIsNone(c.execute('SELECT full_name FROM slots WHERE student_id=4').fetchone()[0])

    def test_reminder_is_once_and_telegram_reply_preserves_booking(self):
        self.create()
        self.book(self.slots()[0]['id'])
        with contextlib.closing(app.connect()) as c, c:
            c.execute('UPDATE slots SET full_name=NULL')
            before = tuple(c.execute('SELECT id,teacher_id,starts,min_hours,student_id,repository,booked_at FROM slots').fetchone())
            self.assertEqual(len(app.request_missing_names(c, int(time.time()))), 1)
            self.assertEqual(app.request_missing_names(c, int(time.time())), [])
        sender = {'id':3,'username':'user3','first_name':'Telegram name'}
        app.process_update({'update_id':30,'message':{'text':'/start','from':sender,'chat':{'id':3,'type':'private'}}})
        with contextlib.closing(app.connect()) as c:
            self.assertEqual(c.execute('SELECT awaiting_full_name FROM users WHERE id=3').fetchone()[0], 1)
        app.process_update({'update_id':31,'message':{'text':'Сидоров Сидор Сидорович','from':sender,'chat':{'id':3,'type':'private'}}})
        with contextlib.closing(app.connect()) as c:
            self.assertEqual(before, tuple(c.execute('SELECT id,teacher_id,starts,min_hours,student_id,repository,booked_at FROM slots').fetchone()))
            self.assertEqual(c.execute('SELECT full_name FROM slots').fetchone()[0], 'Сидоров Сидор Сидорович')
            self.assertEqual(c.execute('SELECT awaiting_full_name FROM users WHERE id=3').fetchone()[0], 0)
        app.process_update({'update_id':32,'message':{'text':'/start','from':sender,'chat':{'id':3,'type':'private'}}})
        self.assertEqual(self.request('/api/me', uid=3)[1]['user']['full_name'], 'Сидоров Сидор Сидорович')

    def test_login_requires_telegram_confirmation_is_single_use(self):
        status, result, cookie = self.request('/api/auth/start', {})
        self.assertEqual(status, 200)
        cookie = cookie.split(';')[0]
        challenge = result['url'].split('start=')[1]
        self.assertEqual(self.request('/api/auth/check', {}, cookie=cookie)[1], {'ready':False})
        sender = {'id':123,'username':'owner','first_name':'Owner'}
        app.process_update({'update_id':1,'message':{'text':'/start '+challenge,'from':sender,'chat':{'id':123,'type':'private'}}})
        self.assertEqual(self.request('/api/auth/check', {}, cookie=cookie)[1], {'ready':False})
        with patch.object(app, 'tg', return_value=True):
            app.process_update({'update_id':2,'callback_query':{'id':'cb','data':'login:'+challenge,'from':sender,'message':{'chat':{'id':123,'type':'private'}}}})
        status, result, session = self.request('/api/auth/check', {}, cookie=cookie)
        self.assertEqual(result, {'ready':True})
        self.assertIn('HttpOnly', session)
        user = self.request('/api/me', cookie=session.split(';')[0])[1]['user']
        self.assertEqual(user['id'], 123)
        self.assertEqual(user['role'], 'admin')
        self.assertFalse(self.request('/api/auth/check', {}, cookie=cookie)[1]['ready'])
        # A later account taking the same username cannot acquire admin rights.
        app.process_update({'update_id':3,'message':{'text':'/start','from':{'id':124,'username':'owner','first_name':'Other'},'chat':{'id':124,'type':'private'}}})
        with contextlib.closing(app.connect()) as c:
            self.assertEqual(c.execute('SELECT role FROM users WHERE id=124').fetchone()[0], 'student')

    def test_confirmation_from_other_account_is_ignored(self):
        _, result, cookie = self.request('/api/auth/start', {})
        challenge = result['url'].split('start=')[1]
        app.process_update({'update_id':10,'message':{'text':'/start '+challenge,'from':{'id':123,'first_name':'A'},'chat':{'id':123,'type':'private'}}})
        with patch.object(app, 'tg', return_value=True):
            app.process_update({'update_id':11,'callback_query':{'id':'cb','data':'login:'+challenge,'from':{'id':124,'first_name':'B'},'message':{'chat':{'id':124,'type':'private'}}}})
        self.assertFalse(self.request('/api/auth/check', {}, cookie=cookie.split(';')[0])[1]['ready'])


class MigrationTest(unittest.TestCase):
    def test_additive_migration_preserves_original_rows_and_is_repeatable(self):
        previous_data, previous_db = app.DATA, app.DB
        try:
            with tempfile.TemporaryDirectory() as temp:
                app.DATA = Path(temp)
                app.DB = app.DATA / 'old.sqlite3'
                with contextlib.closing(sqlite3.connect(app.DB)) as c, c:
                    c.executescript('''
                    CREATE TABLE users(id INTEGER PRIMARY KEY,username TEXT NOT NULL,name TEXT NOT NULL,role TEXT NOT NULL DEFAULT 'student',chat_id INTEGER);
                    CREATE TABLE slots(id INTEGER PRIMARY KEY,teacher_id INTEGER NOT NULL REFERENCES users(id),starts INTEGER NOT NULL,min_hours REAL NOT NULL,student_id INTEGER REFERENCES users(id),repository TEXT,booked_at INTEGER,UNIQUE(teacher_id,starts));
                    INSERT INTO users VALUES(1,'teacher','Teacher','teacher',1),(2,'student','Student','student',2);
                    INSERT INTO slots VALUES(7,1,2000000000,3,2,'https://github.com/student/repo',1900000000);
                    ''')
                    old_users = c.execute('SELECT * FROM users').fetchall()
                    old_slots = c.execute('SELECT * FROM slots').fetchall()
                app.init_db()
                app.init_db()
                with contextlib.closing(sqlite3.connect(app.DB)) as c:
                    self.assertEqual(old_users, c.execute('SELECT id,username,name,role,chat_id FROM users').fetchall())
                    self.assertEqual(old_slots, c.execute('SELECT id,teacher_id,starts,min_hours,student_id,repository,booked_at FROM slots').fetchall())
                    self.assertIsNone(c.execute('SELECT full_name FROM slots').fetchone()[0])
                    self.assertEqual(c.execute('SELECT groups FROM slots').fetchone()[0], '[]')
        finally:
            app.DATA, app.DB = previous_data, previous_db


if __name__ == '__main__':
    unittest.main()
