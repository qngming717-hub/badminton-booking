"""Run only this file. Uses temporary accounts and no campus connections."""
import copy
import http.client
import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import gui


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = pathlib.Path(directory.name) / 'accounts.txt'
        config = patch.multiple(gui, STATE=copy.deepcopy(gui.STATE),
                                ACCOUNTS_FILE=self.path, start_login_thread=lambda: True)
        config.start()
        self.addCleanup(config.stop)
        self.original = [{'user': '001', 'pw': 'dummy-one'}, {'user': '002', 'pw': 'dummy-two'}]
        gui.save_accounts(self.original)
        gui.load_accounts_to_state()
        self.assertEqual(gui.HOST, '127.0.0.1')
        server = gui.ThreadingHTTPServer((gui.HOST, 0), gui.Handler)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)

    def request(self, rows=None):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            if rows is None:
                conn.request('GET', '/api/state')
            else:
                conn.request('POST', '/api/accounts', json.dumps({'accounts': rows}))
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            raw = response.read()
            self.assertNotIn(b'dummy-', raw)
            return json.loads(raw)
        finally:
            conn.close()

    def test_state_only_returns_public_fields(self):
        gui.STATE['cookies'] = ['dummy-cookie', None]
        self.assertEqual(self.request()['accounts'], [
            {'user': '001', 'logged': False}, {'user': '002', 'logged': False}])

    def test_blank_or_missing_keeps_password_by_user(self):
        self.assertTrue(self.request([{'user': '002'}, {'user': '001', 'pw': ''}])['ok'])
        self.assertEqual(gui.parse_accounts(self.path), self.original[::-1])

    def test_delete_update_and_add(self):
        rows = [{'user': '002', 'pw': 'dummy-new'}, {'user': '003', 'pw': 'dummy-add'}]
        self.assertTrue(self.request(rows)['ok'])
        self.assertEqual(gui.parse_accounts(self.path), rows)
        self.request()

    def test_invalid_batch_preserves_file_and_state(self):
        before = self.path.read_bytes()
        for rows in ([], [{'user': '003'}], [{'user': '001'}, {'user': '002', 'pw': None}],
                     [{'user': '001'}, {'user': '001'}], [{'user': '', 'pw': 'dummy-x'}]):
            self.assertFalse(self.request(rows)['ok'])
            self.assertEqual(self.path.read_bytes(), before)
            self.assertEqual(gui.STATE['accounts'], self.original)

    def test_busy_preserves_accounts(self):
        for key, flag, value in [('login', 'running', True), ('job', 'state', 'waiting'),
                                 ('job', 'state', 'running')]:
            with patch.dict(gui.STATE[key], {flag: value}):
                self.assertFalse(self.request([{'user': '002'}])['ok'])
                self.assertEqual(gui.parse_accounts(self.path), self.original)

    def test_login_error_does_not_echo_details(self):
        with patch.object(gui, 'campus_ready', return_value=(True, '')), \
                patch.object(gui, 'cas_login', side_effect=RuntimeError('dummy-sensitive')):
            gui.login_thread()
        self.assertFalse(self.request()['login']['running'])


if __name__ == '__main__':
    unittest.main()
