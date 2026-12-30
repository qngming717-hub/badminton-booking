"""Offline tests for archival, statistics, privacy and same-day reconciliation."""
import copy
import http.client
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

import court_history
import gui
import recovery
from test_phase1 import USERS, ASSIGN, cell

TODAY = time.strftime('%Y-%m-%d')
TARGET = [(i+1, c['FieldName'], c['BeginTime'], c['EndTime']) for i, c in ASSIGN]


def example_rows():
    return [dict(i=i+1, acct=USERS[i]['user'], field=c['FieldName'], begin=c['BeginTime'],
                 end=c['EndTime'], oid='demo-oid-%d' % i, status='confirmed', msg='支付成功', ts='07:01:00')
            for i, c in ASSIGN]


def ticket(i):
    return dict(cell(i), acct_index=i+1, acct=USERS[i]['user'], OrderDate=TODAY.replace('-', '/'),
                OID='demo-oid-%d' % i, PayStatus='1', PayTime=TODAY+' 07:01:00', BillNo='testbill',
                MemberName='PRIVATE-NAME', ewm_url='PRIVATE-QR')


class HistoryTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.path = Path(d.name) / 'db.sqlite3'
        self.db = court_history.History(self.path)
        self.rows = example_rows()

    def test_recheck_updates_same_task_and_complete_rate(self):
        for status in ['pending','confirmed']:
            self.rows[7]['status'] = status
            self.db.record('r', TODAY, '自动计划', TARGET, self.rows)
            data = self.db.view(TODAY, USERS)
            self.assertEqual(data['metrics']['total'], 1)
            self.assertEqual(data['metrics']['filled'], int(status == 'confirmed'))
        self.db.record('other', TODAY, '手动预约', TARGET, self.rows[:2], True)
        self.assertEqual(self.db.view(TODAY, USERS)['metrics']['total'], 1)

    def test_full_count_split_groups_or_duplicate_not_full(self):
        for field in ('羽毛球09-1', '羽毛球05-2'):
            self.rows[0]['field'] = field
            self.assertFalse(court_history.complete(self.rows, TARGET))
        self.rows = example_rows()
        self.rows[0]['begin']='17:30'
        self.assertFalse(court_history.complete(self.rows, TARGET))

    def test_repeated_tickets_and_reopen(self):
        self.db.vouchers([ticket(1), ticket(1), ticket(3)])
        self.db.vouchers([ticket(1)])
        d = court_history.History(self.path).view(TODAY, USERS)
        self.assertEqual(len(d['extras']), 2)
        self.assertEqual(d['metrics']['total'], 0)
        self.db.record('k', TODAY, '自动计划', TARGET, self.rows)
        d = self.db.view(TODAY, USERS)
        self.assertEqual(d['extras'], [])
        self.assertEqual(d['runs'][0]['rows'][1]['bill'], 'testbill')

    def test_account_mapping_never_falls_back_after_delete(self):
        self.db.vouchers([ticket(1)])
        self.assertEqual(self.db.view(TODAY, USERS[::-1])['extras'][0]['current'], 7)
        self.assertIsNone(self.db.view(TODAY, USERS[2:])['extras'][0]['current'])

    def test_no_credentials_personal_data_or_raw_replies(self):
        self.rows[0]['msg'] = 'PRIVATE-REPLY'
        self.rows[0]['pw'] = 'PRIVATE-PASS'
        self.db.vouchers([ticket(1)])
        self.db.record('key', TODAY, '手动预约', TARGET, self.rows)
        self.db.event('login', '登录失败', 1, USERS[0]['user'])
        for data in (self.path.read_bytes(), json.dumps(self.db.view(TODAY, USERS)).encode()):
            for val in (b'PRIVATE-', b'demo0', b'ewm_url', b'cookies'):
                self.assertNotIn(val,data)

    def test_failure_details_and_events(self):
        self.rows[1].update(status='failed', msg='支付失败')
        self.db.record('a', TODAY, '自动计划', TARGET, self.rows)
        for _ in range(2):
            self.db.event('login', '登录失败', 1, USERS[0]['user'])
        self.db.event('network', '校园网不可达')
        result = self.db.view(TODAY, USERS)
        self.assertEqual(result['runs'][0]['rows'][1]['note'], '支付失败')
        self.assertEqual(len(result['events']), 3)
        self.assertEqual(result['metrics']['login'][0]['count'], 2)

    def test_history_failure_does_not_break_checkpoint_or_completion(self):
        state = copy.deepcopy(gui.STATE)
        record = recovery.new_record(ASSIGN,USERS,'07:01',30,{'assign':TARGET},None,time.time())
        state['_record'] = record
        bad = Mock()
        bad.job.side_effect=OSError('full')
        with patch.multiple(gui, HISTORY=bad, STATE=state, HISTORY_ERROR=False), \
                patch.object(recovery, 'RECORD', self.path.parent / 'state.json'):
            gui.finish_job('测试',self.rows)
            self.assertTrue(gui.HISTORY_ERROR)
            self.assertTrue(recovery.read()['finished'])
            self.assertEqual(state['job']['state'],'done')

    def test_history_route_is_local(self):
        self.db.vouchers([ticket(3)])
        server = gui.ThreadingHTTPServer((gui.HOST, 0),gui.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.object(gui,'HISTORY',self.db), patch.object(gui,'api_get') as remote:
            for day, expected in [(TODAY,200),('invalid',400),('2020-01-01',200)]:
                client = http.client.HTTPConnection(*server.server_address,timeout=3)
                client.request('GET','/api/history?day='+day)
                res = client.getresponse()
                self.assertEqual(res.status, expected)
                data = json.loads(res.read())
                self.assertEqual(len(data.get('extras',[])),int(day==TODAY))
                client.close()
            remote.assert_not_called()

    def test_slash_dates_reconcile(self):
        def api(path, ck, timeout):
            return json.dumps({'datatable':[ticket(1)]} if 'GetFieldOrder' in path else [ticket(1)]),None
        row = self.rows[1]
        row['oid'] = None
        self.assertEqual(recovery.lookup(row,'test',TODAY,api),'found')
        self.assertEqual(row['oid'],ticket(1)['OID'])
        self.assertEqual(recovery.normalize_day('2026/1/9 07:01:00'),'2026-01-09')

    def test_terminal_archive(self):
        self.db.terminal(ASSIGN,self.rows)
        self.assertEqual(self.db.view(TODAY,USERS)['runs'][0]['source'],'终端预约')


if __name__ == '__main__':
    unittest.main()
