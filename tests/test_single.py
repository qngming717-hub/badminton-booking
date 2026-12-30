"""Single-cell booking tests. Only simulated school requests and private temporary state."""
import copy
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import court_history
import gui
import recovery
from test_phase1 import USERS, COOKIES, cell


class Single(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = court_history.History(Path(tmp.name) / 'history.sqlite3')
        self.state = copy.deepcopy(gui.STATE)
        self.state.update(accounts=USERS, cookies=[None]*7 + ['c7'], logged=[False]*7+[True])
        self.day = time.strftime('%Y-%m-%d')
        self.orders = []
        self.item = dict(cell(7), FinalPrice='0.00', FieldTypeNo='test')
        self.thread = Mock()
        for p in (patch.object(recovery, 'RECORD', Path(tmp.name)/'job.json'),
                  patch.multiple(gui, STATE=self.state, HISTORY=self.db, _VOUCHER_CACHE={'data': None},
                                 api_get=Mock(side_effect=self.query), login_thread=Mock(),
                                 submit_order=Mock(side_effect=self.submit), pay_order=Mock(return_value=(True,'ok')),
                                 fallback_free_cell=Mock(), fetch_grid_raw=Mock(side_effect=self.grid)),
                  patch('urllib.request.urlopen', side_effect=AssertionError('offline')),
                  patch.object(gui.threading, 'Thread', self.thread)):
            p.start()
            self.addCleanup(p.stop)
        gui.grid_refresh()
        self.req = dict(i=8, user='demo7', field=self.item['FieldName'], begin='19:30', end='20:30',
                        fetched_epoch=self.state['grid']['fetched_epoch'])

    def grid(self, cookie):
        return ['19:30'], {'19:30': dict(begin='19:30', end='20:30', tp=2, fields={self.item['FieldName']: self.item})}

    def query(self, path, cookie, timeout):
        self.assertEqual(cookie, 'c7')
        if 'GetFieldOrder?' in path:
            return json.dumps(dict(datatable=self.orders, totalnum=int(bool(self.orders)))), None
        self.assertIn('GetFieldPayInfo?', path)
        return json.dumps(self.orders), None

    def submit(self, cookie, item):
        self.orders.append(dict(item, OID='x', OrderDate=self.day, PayStatus=1))
        return dict(type=1, resultdata='x')

    def start(self):
        ok, msg = gui.single_start(self.req)
        self.assertTrue(ok, msg)
        return self.thread.call_args.kwargs

    def run_worker(self):
        worker = self.start()
        self.assertFalse(gui.single_start(self.req)[0])
        worker['target'](*worker['args'])

    def test_last_slot_only_one_login_and_one_submission(self):
        self.db.record('prior', self.day, '手动预约', [], [])
        self.run_worker()
        gui.login_thread.assert_not_called()
        gui.submit_order.assert_called_once_with('c7', self.item)
        gui.pay_order.assert_called_once_with('c7', 'x', retries=1)
        self.assertTrue(all(call.args[1] == 'c7' for call in gui.api_get.call_args_list))
        self.assertFalse(gui.restore_job())
        self.assertEqual([(r['i'], r['ok']) for r in self.state['job']['results']], [(8, True)])
        hist = self.db.view(self.day, USERS)
        self.assertEqual(len(hist['runs']), 2)
        self.assertEqual(hist['metrics']['total'], 1)
        self.assertEqual(hist['runs'][0]['source'], '单账号预约')

    def test_changed_account_time_or_grid_blocked(self):
        for invalid in (dict(user='demo6'), dict(i=0), dict(i=1), dict(end='21:30'),
                        dict(fetched_epoch=1), dict(field='wrong'), dict(i='8')):
            self.assertFalse(gui.single_start(dict(self.req, **invalid))[0])
        gui.api_get.assert_not_called()
        self.thread.assert_not_called()

    def test_unavailable_or_changed_price_stops(self):
        for key, value in [('FinalPrice', '5.00'), ('FieldNo', 'new'), ('FieldState', '1')]:
            with patch.dict(self.item, {key:value}):
                self.assertFalse(gui.single_start(self.req)[0])
        self.thread.assert_not_called()

    def test_existing_pending_or_failed_lookup_preserves_prior_job(self):
        prior = self.state['job']
        for status in (0, 1, 5):
            self.orders = [dict(self.item, OID='x', OrderDate=self.day, PayStatus=status)]
            self.assertFalse(gui.single_start(self.req)[0])
        self.orders[0].update(FieldName='other')
        self.assertFalse(gui.single_start(self.req)[0])
        gui.api_get.side_effect = TimeoutError
        self.assertFalse(gui.single_start(self.req)[0])
        self.assertIs(self.state['job'], prior)
        self.thread.assert_not_called()

    def test_explicit_rejection_does_not_switch_field(self):
        gui.submit_order.side_effect = lambda *args: {'type': 0}
        self.run_worker()
        gui.submit_order.assert_called_once()
        gui.fallback_free_cell.assert_not_called()
        gui.pay_order.assert_not_called()

    def test_power_loss_never_resubmits(self):
        gui.submit_order.side_effect = SystemExit()
        with self.assertRaises(SystemExit):
            self.run_worker()
        self.thread.reset_mock()
        self.assertFalse(gui.restore_job())
        self.thread.assert_not_called()
        self.assertTrue(recovery.read()['finished'])
        self.assertEqual(self.state['job']['results'][0]['status'], 'unknown')
        gui.submit_order.assert_called_once()
        gui.pay_order.assert_not_called()


if __name__ == '__main__':
    unittest.main()
