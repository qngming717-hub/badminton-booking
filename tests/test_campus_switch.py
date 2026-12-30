"""Offline tests for switching campus (科学羽毛球 / 东风羽毛球)."""
import copy
import http.client
import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import gui


class CampusSwitchTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.campus_file = pathlib.Path(directory.name) / 'campus.json'
        self.accounts = pathlib.Path(directory.name) / 'accounts.txt'
        config = patch.multiple(gui, STATE=copy.deepcopy(gui.STATE),
                                CAMPUS_FILE=self.campus_file,
                                ACCOUNTS_FILE=self.accounts,
                                FIELD_TYPE_NO='03',
                                start_login_thread=lambda: True)
        config.start()
        self.addCleanup(config.stop)
        gui.save_accounts([{'user': '001', 'pw': 'dummy-one'}])
        gui.load_accounts_to_state()
        server = gui.ThreadingHTTPServer((gui.HOST, 0), gui.Handler)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)

    def req(self, method, path, body=None):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            headers = {}
            data = None
            if body is not None:
                data = json.dumps(body)
                headers['Content-Type'] = 'application/json'
            conn.request(method, path, data, headers)
            resp = conn.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 200)
            return json.loads(raw)
        finally:
            conn.close()

    def test_switch_valid_persists_and_clears_grid(self):
        gui.STATE['grid'] = {'fetched_epoch': 1, 'courts': [], 'rows': []}
        data = self.req('POST', '/api/campus', {'field_type_no': '13'})
        self.assertTrue(data['ok'])
        self.assertEqual(data['field_type_no'], '13')
        self.assertEqual(data['campus_label'], '东风羽毛球')
        self.assertEqual(gui.FIELD_TYPE_NO, '13')
        self.assertIsNone(gui.STATE['grid'])
        saved = json.loads(self.campus_file.read_text(encoding='utf-8'))
        self.assertEqual(saved, {'field_type_no': '13'})

    def test_switch_invalid_rejected(self):
        data = self.req('POST', '/api/campus', {'field_type_no': '99'})
        self.assertFalse(data['ok'])
        self.assertEqual(gui.FIELD_TYPE_NO, '03')
        self.assertFalse(self.campus_file.exists())

    def test_switch_same_campus_ok(self):
        data = self.req('POST', '/api/campus', {'field_type_no': '03'})
        self.assertTrue(data['ok'])
        self.assertEqual(data['field_type_no'], '03')

    def test_switch_blocked_during_job(self):
        gui.STATE['job'] = copy.deepcopy(gui.STATE['job'])
        gui.STATE['job']['state'] = 'running'
        data = self.req('POST', '/api/campus', {'field_type_no': '13'})
        self.assertFalse(data['ok'])
        self.assertEqual(gui.FIELD_TYPE_NO, '03')

    def test_state_exposes_campus_options(self):
        data = self.req('GET', '/api/state')
        self.assertEqual(data['field_type_no'], '03')
        self.assertEqual(data['campus_label'], '科学羽毛球')
        self.assertEqual([o['value'] for o in data['campus_options']], ['03', '13'])

    def test_load_campus_choice_reads_file(self):
        self.campus_file.write_text('{"field_type_no": "13"}', encoding='utf-8')
        gui.load_campus_choice()
        self.assertEqual(gui.FIELD_TYPE_NO, '13')
        self.assertEqual(gui.campus_label(), '东风羽毛球')
        self.campus_file.write_text('{"field_type_no": "bad"}', encoding='utf-8')
        gui.load_campus_choice()
        self.assertEqual(gui.FIELD_TYPE_NO, '03')


if __name__ == '__main__':
    unittest.main()
