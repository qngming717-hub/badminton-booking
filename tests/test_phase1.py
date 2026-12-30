"""Offline regression tests. Do not discover other scripts that call the campus service."""
import copy
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import book
import booking_core as core
import gui


def cell(i):
    return {'FieldName': '羽毛球05-%d' % (1 + i % 4), 'FieldNo': 'F%d' % (i % 4),
            'BeginTime': '18:30' if i < 4 else '19:30', 'EndTime': '19:30' if i < 4 else '20:30',
            'FieldState': '0', 'TimeStatus': '1', 'avail': True}


ASSIGN = [(i, cell(i)) for i in range(8)]
USERS = [{'user': 'demo%d' % i, 'pw': 'mock'} for i in range(8)]
COOKIES = ['c%d' % i for i in range(8)]


def detail(path, cookie, timeout=5):
    assert path.startswith('/Field/GetFieldPayInfo?OID=')
    assert path.endswith('o' + cookie)
    return json.dumps([{'OID': 'o' + cookie, 'PayStatus': [1, '5', 1, 1, '1', '0', '4', '99'][int(cookie[1])]}]), None


class PhaseOne(unittest.TestCase):
    def setUp(self):
        state = copy.deepcopy(gui.STATE)
        state.update(accounts=USERS, cookies=COOKIES[:], logged=[True] * 8, checked_at=time.time())
        state['job']['target'] = {'assign': ASSIGN, 'desc': 'demo'}
        for fixture in (patch.object(gui, 'STATE', state),
                        patch.object(gui, '_VOUCHER_CACHE', {'ts': 0, 'data': None}),
                        patch('urllib.request.urlopen', side_effect=AssertionError('offline')),
                        patch.object(gui, 'cas_login', side_effect=AssertionError('offline')),
                        patch.object(gui, 'sync_clock'), patch.object(gui, 'save_plan_file'),
                        patch.object(gui, 'campus_ready', return_value=(True, 'ok'))):
            fixture.start()
            self.addCleanup(fixture.stop)

    def test_full_gui_with_mixed_outcomes_and_recheck(self):
        def submit(ck, it):
            return {'type': 1, 'resultdata': 'o' + ck}
        with patch.object(gui, 'submit_order', side_effect=submit) as order, \
                patch.object(gui, 'pay_order', return_value=(True, 'accepted')) as pay, \
                patch.object(gui, 'fallback_free_cell') as fallback, patch.object(gui, 'api_get', side_effect=detail):
            gui.job_thread(ASSIGN, 0, '00:00', USERS, True)
            job = gui.STATE['job']
            self.assertEqual(job['state'], 'done')
            self.assertEqual(job['summary'], '已确认 5 / 8，待确认 1，失败 1，未知 1')
            self.assertEqual([c.args[1] for c in order.call_args_list], [cell(i) for i in range(8)])
            fallback.assert_not_called()
            self.assertEqual(sum(r['ok'] for r in job['results']), 5)
            with patch.object(gui, 'api_get', side_effect=lambda path, ck, timeout:
                              (json.dumps([{'OID': 'o' + ck, 'PayStatus': '1'}]), None)):
                gui.verify_results()
            self.assertIn('已确认 8 / 8', job['summary'])
            self.assertEqual(order.call_count, 8)
            self.assertEqual(pay.call_count, 8)
            gui.STATE['sched']['phase'] = 'running'
            gui.sched_step()
            self.assertIn(job['summary'], gui.STATE['sched']['logs'][-1])

    def test_no_duplicate_when_fallback_consumed_later_slot(self):
        submit = Mock(side_effect=[{'type': 0}, {'type': 1, 'resultdata': 'demo'}])
        used = set()
        def attempt(it):
            return core.attempt(0, 'demo', 'ck', it, used, submit, lambda exclude: cell(1),
                                lambda *args: (True, 'ok'), lambda msg: None)
        self.assertEqual(attempt(cell(0))['field'], cell(1)['FieldName'])
        self.assertEqual(attempt(cell(1))['status'], 'failed')
        self.assertEqual(submit.call_count, 2)

    def test_both_fallback_filters_respect_hour(self):
        slots = {'19:30': {'fields': {cell(i)['FieldName']: cell(i) for i in (4, 5)}}}
        with patch.object(gui, 'fetch_grid_raw', return_value=([], slots)), \
                patch.object(book, 'fetch_grid', return_value=([], slots)):
            used = {core.slot_key(cell(0)), core.slot_key(cell(5))}
            self.assertEqual(gui.fallback_free_cell('ck', '05', '19:30', used), cell(4))
            self.assertEqual(book.fallback_free_cell('ck', '05', '19:30', used=used), cell(4))

    def test_no_fallback_or_payment_when_order_outcome_is_unclear(self):
        for submit in (Mock(side_effect=TimeoutError), Mock(return_value={'type': 1}),
                       Mock(return_value={'type': -1}), Mock(return_value=[])):
            fallback, pay = Mock(), Mock()
            result = core.attempt(0, 'x', 'c', cell(0), set(), submit, fallback, pay, Mock())
            self.assertEqual(result['status'], 'unknown')
            fallback.assert_not_called()
            pay.assert_not_called()

    def test_only_matching_paid_or_confirmed_counts(self):
        result = {'oid': 'x', 'pay_ok': False}
        for code, expected in [(0, 'pending'), ('1', 'confirmed'), (5, 'confirmed'),
                               ('2', 'failed'), (3, 'failed'), (4, 'failed'), (100, 'failed'),
                               (101, 'failed'), (102, 'unknown'), (None, 'unknown')]:
            core.apply_order_detail(result, {'OID': 'x', 'PayStatus': code})
            self.assertEqual((result['status'], result['ok']), (expected, expected == 'confirmed'))
        for detail_row in (None, {'PayStatus': 1}, {'OID': 'wrong', 'PayStatus': 1}):
            core.apply_order_detail(result, detail_row)
            self.assertEqual(result['status'], 'unknown')
        core.verify_order(result, 'cookie', Mock(side_effect=TimeoutError))
        self.assertEqual(result['status'], 'unknown')

    def test_expired_cookie_only_refreshes_one_user(self):
        def probe(path, cookie, timeout):
            self.assertIn('GetFieldOrder', path)
            return ('<html>login</html>' if cookie == 'c3' else '{"datatable":[],"totalnum":0}'), None
        with patch.object(gui, 'api_get', side_effect=probe) as query, \
                patch.object(gui, 'cas_login', return_value='fresh') as login:
            gui.login_thread(validate=True)
            login.assert_called_once_with('demo3', 'mock')
            self.assertEqual(query.call_count, 9)
            self.assertEqual(gui.STATE['cookies'][3], 'fresh')
            self.assertTrue(gui.STATE['checked_at'])

    def test_network_error_never_counts_as_valid(self):
        login = Mock()
        ck, _ = core.check_session(Mock(side_effect=TimeoutError), login, 'demo', 'mock', 'old')
        self.assertIsNone(ck)
        login.assert_not_called()

    def test_invalid_response_is_not_a_valid_empty_order_list(self):
        invalid = Mock(return_value=('{"code":401,"datatable":[]}', None))
        self.assertFalse(core.session_valid(invalid, 'expired'))
        self.assertFalse(core.session_valid(Mock(return_value=('<html>login</html>', None)), 'old'))

    def test_recheck_does_not_use_another_accounts_cookie(self):
        gui.STATE['cookies'][0] = None
        self.assertIsNone(gui.cookie_for('demo0'))
        self.assertEqual(gui.cookie_for('demo1'), 'c1')
        self.assertIsNone(gui.cookie_for('removed'))

    def test_daily_validation_runs_even_with_all_green(self):
        day = datetime(2026, 12, 30)
        gui.STATE.update(plan={'enabled': True, 'date': '2026-12-30'}, checked_at=day.timestamp() - 3600)
        with patch.object(gui, 'start_login_thread', return_value=True) as start, \
                patch.object(gui, 'grid_refresh', return_value=(False, 'waiting')) as grid:
            for hh, mm in [(6, 50), (6, 58)]:
                now = day.replace(hour=hh, minute=mm).timestamp()
                with patch.object(gui.time, 'time', return_value=now):
                    gui.sched_step()
                    start.assert_called_once_with(validate=True)
                    gui.sched_step()
                    self.assertEqual(start.call_count, 1)
                    gui.STATE['checked_at'] = now
                    start.reset_mock()
            with patch.object(gui.time, 'time', return_value=day.replace(hour=7, second=2).timestamp()):
                gui.sched_step()
                start.assert_not_called()
                grid.assert_called_once()

    def test_failed_preflight_blocks_submission(self):
        gui.STATE['checked_at'] = 0
        with patch.object(gui, 'api_get', side_effect=TimeoutError), patch.object(gui, 'submit_order') as submit:
            gui.job_thread(ASSIGN, 0, '00:00', USERS)
            submit.assert_not_called()
            self.assertIn('未提交', gui.STATE['job']['summary'])

    def test_cli_summary_uses_details_after_confirmation(self):
        def voucher(oid, ck):
            return {'OID': oid, 'PayStatus': '0' if ck == 'c3' else '1'}, None
        with tempfile.TemporaryDirectory() as temp, patch('sys.argv', ['book.py']), \
                patch.multiple(book, LOG_DIR=temp, GAP_SECONDS=0, START_TIME=book.dtime(0),
                               GRID_READY_TIME=book.dtime(0), sync_clock=Mock(),
                               parse_accounts=Mock(return_value=[(a['user'], 'mock') for a in USERS]),
                               refresh_all_cookies=Mock(return_value=COOKIES[:]),
                               api_get=Mock(return_value=('{"datatable":[],"totalnum":0}', None)),
                               fetch_grid=Mock(return_value=(['a'], {'a': {}})),
                               courts_of=Mock(return_value=['05']), free_quarters=Mock(return_value=[1]),
                               show_menu=Mock(), pick_target=Mock(return_value=('05', 0, 1, ASSIGN)),
                               submit_order=lambda ck, it: ({'type': 1, 'resultdata': 'o' + ck}, None),
                               pay_order=Mock(return_value=(True, 'ok')), fetch_voucher=voucher,
                               fallback_free_cell=Mock(side_effect=AssertionError('duplicate'))), \
                redirect_stdout(io.StringIO()) as out:
            book.main()
            self.assertIn('已确认 7 / 8，待确认 1', out.getvalue())
            rows = json.loads(next(Path(temp).glob('run_*.json')).read_text(encoding='utf8'))
            self.assertFalse(rows[3]['ok'])


if __name__ == '__main__':
    unittest.main()
