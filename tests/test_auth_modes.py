import io
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from gas import create_app
from gas.db import connection
from test_app import AUTH, API_AUTH, PASSWORD, TOKEN, image_bytes


class AuthModesTest(unittest.TestCase):
    def make_app(self, mode='local', prefix='', **config):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return create_app(dict(TESTING=True, DATA_DIR=directory.name,
            AUTH_MODE=mode, APP_BASE_PATH=prefix, APP_USER='admin' if mode == 'local' else '',
            APP_PASSWORD=PASSWORD if mode == 'local' else '', UPLOAD_TOKEN=TOKEN,
            SECRET_KEY='test-secret-123456789', TODAY=date(2026, 9, 9), **config))

    def seed_tank(self, app):
        with connection(app.config['DATABASE']) as db:
            db.execute("INSERT INTO settings VALUES(1,'6520','6.57','1000','2026-01')")

    def snapshot(self, app):
        with connection(app.config['DATABASE']) as db:
            return list(db.iterdump())

    def test_startup_configuration(self):
        with patch.dict('os.environ', {}, clear=True):
            with tempfile.TemporaryDirectory() as directory:
                config = dict(TESTING=True, DATA_DIR=directory, UPLOAD_TOKEN=TOKEN,
                              SECRET_KEY='test-secret-123456789')
                with self.assertRaisesRegex(RuntimeError, 'APP_PASSWORD'):
                    create_app(config)  # Default remains local.
                self.assertEqual(create_app({**config, 'APP_PASSWORD': PASSWORD}).config['AUTH_MODE'], 'local')
                with self.assertRaisesRegex(RuntimeError, 'APP_USER'):
                    create_app({**config, 'APP_PASSWORD': PASSWORD, 'APP_USER': ''})
                with patch.dict('os.environ', AUTH_MODE='proxy'):
                    self.assertEqual(create_app(config).config['APP_PASSWORD'], '')
                for mode in ('', 'Proxy', 'disabled', None):
                    with self.subTest(mode=mode), self.assertRaisesRegex(RuntimeError, 'AUTH_MODE.*local.*proxy'):
                        create_app({**config, 'AUTH_MODE': mode})
                for mode in ('local', 'proxy'):
                    for key in ('UPLOAD_TOKEN', 'SECRET_KEY'):
                        for value in ('', 'short', None):
                            with self.subTest(mode=mode, key=key, value=value), self.assertRaisesRegex(RuntimeError, key):
                                create_app({**config, 'AUTH_MODE': mode, 'APP_PASSWORD': PASSWORD, key: value})

    def test_browser_auth_is_only_selected_by_server_configuration(self):
        spoofed = {'Remote-User': 'admin', 'X-Forwarded-User': 'admin',
                   'X-Auth-Request-User': 'admin', 'X-Forwarded-Prefix': '/other',
                   'AUTH_MODE': 'proxy'}
        for mode in ('local', 'proxy'):
            app = self.make_app(mode)
            client = app.test_client()
            for path in ('/', '/uploads', '/history', '/static/app.css'):
                with self.subTest(mode=mode, path=path):
                    response = client.get(path + '?AUTH_MODE=proxy', headers=spoofed)
                    self.assertEqual(response.status_code, 401 if mode == 'local' else 200)
                    self.assertEqual('WWW-Authenticate' in response.headers, mode == 'local')
                    self.assertNotIn('Location', response.headers)
                    response.close()
            self.assertEqual(client.get('/', headers=AUTH).status_code, 200)
            # A browser session and forwarded identity never substitute for Bearer auth.
            with client.session_transaction() as session:
                session['csrf'] = 'browser-session'
                session['user'] = 'admin'
            for headers in ({}, AUTH, spoofed):
                self.assertEqual(client.get('/api/uploads/missing', headers=headers).status_code, 401)
                self.assertEqual(client.get('/api/other', headers=headers).status_code, 401)
            self.assertEqual(client.get('/api/other', headers=API_AUTH).status_code, 404)
            if mode == 'local':
                self.assertEqual(client.get('/uploads', headers=API_AUTH).status_code, 401)

    def test_machine_upload_formats_without_session_and_with_base_path(self):
        for mode in ('local', 'proxy'):
            for prefix, stripped in (('', False), ('/utilmanager', False), ('/utilmanager', True)):
                with self.subTest(mode=mode, prefix=prefix, stripped=stripped):
                    app = self.make_app(mode, prefix)
                    self.seed_tank(app)
                    client = app.test_client()
                    incoming = '' if stripped else prefix
                    for suffix in ('', '/'):
                        with patch('gas.recognize', return_value=('3400 kWh', ['3400'], '')):
                            response = client.post(incoming + '/api/uploads' + suffix, headers=API_AUTH,
                                data={'month': '2026-08', 'image': (io.BytesIO(image_bytes()), 'display.jpg')})
                        self.assertEqual(response.status_code, 201 if not suffix else 200)
                        self.assertEqual(response.json['source_type'], 'photo')
                        self.assertTrue(response.json['review_url'].startswith(prefix + '/uploads/'))
                        self.assertNotIn('Set-Cookie', response.headers)
                    for content_type, data, query in (
                        ('text/plain; charset=utf-8', 'Gasverbrauch\n195 kWh'.encode(), {'month': '2026-08'}),
                        ('application/x-www-form-urlencoded', {'text': 'Gasverbrauch\n196 kWh', 'month': '2026-07'}, {}),
                        ('multipart/form-data', {'text': 'Gasverbrauch\n197 kWh', 'month': '2026-06'}, {}),
                    ):
                        response = client.post(incoming + '/api/uploads/text', headers=API_AUTH,
                            data=data, content_type=content_type, query_string=query)
                        self.assertEqual(response.status_code, 201)
                        self.assertEqual(response.json['source_type'], 'text')
                        self.assertTrue(response.json['review_url'].startswith(prefix + '/uploads/'))
                        self.assertNotIn('Set-Cookie', response.headers)

    def test_bad_tokens_never_parse_body_or_change_data_even_with_browser_session(self):
        for mode in ('local', 'proxy'):
            app = self.make_app(mode, '/utilmanager')
            self.seed_tank(app)
            client = app.test_client()
            client.get('/utilmanager/', headers=AUTH if mode == 'local' else {})
            before = self.snapshot(app)
            for path in ('/api/uploads', '/api/uploads/', '/api/uploads/text'):
                for authorization in (None, '', 'Bearer', 'Bearer ', 'Bearer wrong-token', AUTH['Authorization']):
                    with self.subTest(mode=mode, path=path, authorization=authorization):
                        headers = {} if authorization is None else {'Authorization': authorization}
                        with patch('flask.wrappers.Request._load_form_data', side_effect=AssertionError('body parsed')), \
                             patch('flask.wrappers.Request.get_data', side_effect=AssertionError('body read')), \
                             patch('gas.normalize_image') as normalize, patch('gas.recognize') as recognize, \
                             self.assertLogs(app.logger, level='WARNING') as logs:
                            response = client.post(path, headers=headers, data=b'private-body', content_type='text/plain')
                        self.assertEqual(response.status_code, 401)
                        self.assertIn('error', response.json)
                        self.assertNotIn('Location', response.headers)
                        self.assertNotIn('WWW-Authenticate', response.headers)
                        self.assertNotIn('X-Upload-Failure-ID', response.headers)
                        self.assertNotIn('private-body', str(logs.output))
                        self.assertNotIn(TOKEN, str(logs.output))
                        normalize.assert_not_called()
                        recognize.assert_not_called()
            self.assertEqual(self.snapshot(app), before)
            self.assertEqual(list((Path(app.config['DATA_DIR']) / 'photos').iterdir()), [])

    def test_authenticated_upload_validation_and_limits_in_both_modes(self):
        for mode in ('local', 'proxy'):
            with self.subTest(mode=mode):
                app = self.make_app(mode)
                self.seed_tank(app)
                client = app.test_client()
                with self.assertLogs(app.logger, level='WARNING') as logs, patch('gas.recognize') as recognize:
                    cases = [
                        client.post('/api/uploads/', headers=API_AUTH,
                            data={'image': (io.BytesIO(b'invalid image'), 'fake.jpg')}),
                        client.post('/api/uploads/text', headers=API_AUTH, data=b'\xff', content_type='text/plain'),
                        client.post('/api/uploads/text', headers=API_AUTH, data=b'x' * 65537, content_type='text/plain'),
                        client.post('/api/uploads/text', headers=API_AUTH, json={'text': 'unsupported format'}),
                    ]
                    app.config['MAX_CONTENT_LENGTH'] = 200
                    cases.append(client.post('/api/uploads/', headers=API_AUTH,
                        data={'image': (io.BytesIO(image_bytes()), 'display.jpg')}))
                self.assertEqual([response.status_code for response in cases], [400, 400, 413, 415, 413])
                self.assertTrue(all('error' in response.json for response in cases))
                self.assertIn('Foto konnte nicht gelesen', cases[0].json['error'])
                self.assertNotIn(TOKEN, str(logs.output))
                recognize.assert_not_called()
                with connection(app.config['DATABASE']) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM uploads').fetchone()[0], 0)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM consumption').fetchone()[0], 0)
                    failures = list(db.execute('SELECT * FROM upload_failures'))
                    self.assertEqual(len(failures), 5)
                    self.assertEqual(failures[0]['source'], 'iPhone / API')
                self.assertEqual(list((Path(app.config['DATA_DIR']) / 'photos').iterdir()), [])

    def test_browser_csrf_and_upload_remain_separate_from_machine_api(self):
        for mode in ('local', 'proxy'):
            with self.subTest(mode=mode):
                app = self.make_app(mode, '/utilmanager', SESSION_COOKIE_SECURE=True)
                self.seed_tank(app)
                client = app.test_client()
                headers = AUTH if mode == 'local' else {}
                page = client.get('/uploads/new', headers=headers)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn(TOKEN, page.text)
                self.assertNotIn(PASSWORD, page.text)
                self.assertIn('Secure', page.headers['Set-Cookie'])
                self.assertIn('HttpOnly', page.headers['Set-Cookie'])
                self.assertIn('SameSite=Strict', page.headers['Set-Cookie'])
                self.assertIn('Path=/utilmanager', page.headers['Set-Cookie'])
                csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)[1]
                before = self.snapshot(app)
                for token in ('', 'wrong'):
                    response = client.post('/setup', headers=headers, data={'csrf': token})
                    self.assertEqual(response.status_code, 400)
                self.assertEqual(self.snapshot(app), before)
                with self.assertLogs(app.logger, level='WARNING'), patch('gas.recognize') as recognize:
                    response = client.post('/uploads/new', headers=headers,
                        data={'image': (io.BytesIO(image_bytes()), 'display.jpg')})
                    self.assertEqual(response.status_code, 400)
                    recognize.assert_not_called()
                with patch('gas.recognize', return_value=('3400 kWh', ['3400'], '')):
                    response = client.post('/uploads/new', headers=headers,
                        data={'csrf': csrf, 'month': '2026-08', 'image': (io.BytesIO(image_bytes()), 'display.jpg')})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.location.startswith('/utilmanager/uploads/'))
                self.assertEqual(client.post(response.location, headers=headers,
                    data={'csrf': csrf, 'action': 'confirm', 'month': '2026-08', 'kwh': '-1'}).status_code, 400)
                self.assertEqual(client.post(response.location, headers=headers,
                    data={'csrf': csrf, 'action': 'confirm', 'month': '2026-08', 'kwh': '3400'}).status_code, 302)
                # Even the valid browser CSRF token cannot authenticate the API.
                with self.assertLogs(app.logger, level='WARNING'):
                    self.assertEqual(client.post('/api/uploads/', headers=headers, data={'csrf': csrf}).status_code, 401)
                for guide in ('iphone-shortcut', 'iphone-text-shortcut'):
                    response = client.get('/help/' + guide, headers=headers)
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn(TOKEN, response.text)


if __name__ == '__main__':
    unittest.main()
