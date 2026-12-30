"""Offline fault injection. No school network or real account access."""
import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import gui
import recovery
from test_phase1 import ASSIGN, COOKIES, USERS, cell


class PowerLoss(BaseException):
    pass


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'job.json'
        self.state = copy.deepcopy(gui.STATE)
        self.state.update(accounts=USERS, cookies=COOKIES[:], logged=[True] * 8, checked_at=time.time())
        self.target = dict(assign=[(i+1, it['FieldName'], it['BeginTime'], it['EndTime'])
                                   for i, it in ASSIGN], desc='demo', allow_other=False)
        self.state['job']['target'] = self.target
        self.plan = {'enabled': True, 'date': time.strftime('%Y-%m-%d'), 'revision': 15}
        self.state['plan'] = self.plan
        self.record = recovery.new_record(ASSIGN, USERS, '00:00', 0, self.target, self.plan, time.time())
        self.state['_record'] = self.record
        self.orders = {}
        self.submits, self.payments = [], []
        self.crash = ''
        for fixture in (patch.object(recovery, 'RECORD', self.path),
                        patch.multiple(gui, STATE=self.state, login_thread=Mock(), campus_ready=lambda: (True, 'ok'),
                                       api_get=self.query, submit_order=self.submit, pay_order=self.pay,
                                       PLAN_FILE=str(Path(tmp.name) / 'plan.json'),
                                       _VOUCHER_CACHE={'ts': 0, 'data': None}),
                        patch('urllib.request.urlopen', side_effect=AssertionError('offline'))):
            fixture.start()
            self.addCleanup(fixture.stop)
        recovery.save(self.record)

    def submit(self, cookie, it):
        self.submits.append(cookie)
        if cookie == 'c2' and self.crash == 'before':
            raise PowerLoss
        self.orders[cookie] = dict(it, OID='order'+cookie, OrderDate=self.record['day'], PayStatus='0')
        if cookie == 'c2' and self.crash == 'after':
            raise PowerLoss
        return {'type': 1, 'resultdata': 'order'+cookie}

    def pay(self, cookie, oid):
        self.payments.append(cookie)
        self.orders[cookie]['PayStatus'] = '1'
        if cookie == 'c2' and self.crash == 'paid':
            raise PowerLoss
        return True, 'ok'

    def query(self, path, cookie, timeout=6):
        rows = [self.orders[cookie]] if cookie in self.orders else []
        if 'GetFieldOrder?' in path:
            return json.dumps({'datatable': rows}), None
        self.assertIn('GetFieldPayInfo?', path)
        self.assertTrue(path.endswith('order'+cookie))
        return json.dumps(rows), None

    def interrupt(self, phase):
        self.crash = phase
        with self.assertRaises(PowerLoss):
            gui.job_thread(ASSIGN, 0, '00:00', USERS)
        r = recovery.read()
        self.assertEqual(len(r['rows']), 2)
        self.assertEqual(r['inflight']['i'], 3)
        self.crash = ''
        return r

    def restore(self):
        with patch.object(gui.threading, 'Thread') as thread:
            self.assertTrue(gui.restore_job())
            kwargs = thread.call_args.kwargs
            kwargs['target'](*kwargs['args'])
        self.assertFalse(self.state['health']['blocked'])
        self.assertFalse(self.plan['enabled'])
        self.assertTrue(recovery.read()['finished'])
        self.assertFalse(gui.restore_job())
        return self.state['job']['results']

    def test_loss_before_response_no_order_never_replays(self):
        self.interrupt('before')
        rows = self.restore()
        self.assertEqual(rows[2]['status'], 'unknown')
        self.assertEqual(self.submits, COOKIES)
        self.assertNotIn('c2', self.payments)

    def test_loss_after_order_before_oid_queries_and_leaves_unpaid(self):
        self.interrupt('after')
        rows = self.restore()
        self.assertEqual(rows[2]['oid'], 'orderc2')
        self.assertEqual(rows[2]['status'], 'pending')
        self.assertEqual(self.submits, COOKIES)
        self.assertNotIn('c2', self.payments)

    def test_loss_after_payment_no_double_charge(self):
        r = self.interrupt('paid')
        self.assertEqual(r['inflight']['oid'], 'orderc2')
        rows = self.restore()
        self.assertTrue(all(row['ok'] for row in rows))
        self.assertEqual(self.submits, COOKIES)
        self.assertEqual(self.payments, COOKIES)
        raw = self.path.read_text(encoding='utf-8')
        for secret in ('mock', 'demo0', 'cookies', 'password', 'pay_msg', 'logs'):
            self.assertNotIn(secret, raw)

    def test_existing_order_for_unstarted_user_is_not_submitted(self):
        self.orders['c5'] = dict(cell(5), OID='orderc5', OrderDate=self.record['day'], PayStatus='5')
        rows = self.restore()
        self.assertTrue(rows[5]['ok'])
        self.assertNotIn('c5', self.submits)

    def test_cancelled_and_expired_never_submit(self):
        for field, value in [('cancelled', True), ('deadline', 1), ('day', '2000-01-01')]:
            r = dict(self.record, **{field: value})
            self.assertFalse(recovery.can_resume(r, USERS, time.time()))
        self.record['cancelled'] = True
        recovery.save(self.record)
        self.restore()
        self.assertFalse(self.submits)

    def test_changed_accounts_block_replay(self):
        self.state['accounts'] = USERS[::-1]
        self.assertFalse(gui.restore_job())
        self.assertFalse(self.plan['enabled'])
        self.assertFalse(self.submits)

    def test_new_plan_is_not_disabled_by_old_record(self):
        self.plan['revision'] += 1
        self.record['finished'] = True
        recovery.save(self.record)
        self.assertFalse(gui.restore_job())
        self.assertTrue(self.plan['enabled'])

    def test_failed_progress_write_blocks_order_and_preserves_last_record(self):
        before = self.path.read_bytes()
        with patch.object(os, 'replace', side_effect=OSError('full')):
            gui.run_guarded(gui.job_thread, ASSIGN, 0, '00:00', USERS)
        self.assertTrue(self.state['health']['blocked'])
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse(self.submits)

    def test_bad_file_cannot_restart_submission(self):
        self.path.write_text('{', encoding='utf-8')
        with self.assertRaises(ValueError):
            gui.restore_job()
        self.assertFalse(self.submits)

    def test_network_failure_is_not_proof_of_absence(self):
        with patch.object(gui, 'api_get', side_effect=TimeoutError):
            rows = self.restore()
        self.assertTrue(all(r['status'] == 'unknown' for r in rows))
        self.assertEqual(len(rows), 8)
        self.assertFalse(self.submits)

    def test_health_no_account_data_or_remote_requests(self):
        self.state['health']['heartbeat'] = time.monotonic() - 160
        status = gui.health_snapshot()
        self.assertFalse(status['ok'])
        self.assertNotIn('demo', json.dumps(status))
        self.assertNotIn('cookies', status)

    def test_queue_is_durable_before_thread_runs(self):
        self.state['grid'] = {'rows': [{'begin': cell(i)['BeginTime'], 'end': cell(i)['EndTime'],
                                        'cells': {'05': [cell(k) for k in range(i, i + 4)]}}
                                       for i in (0, 4)]}
        with patch.object(gui.threading, 'Thread'):
            ok, _ = gui.job_start('05', 0, 30, '07:01', plan=self.plan)
        self.assertTrue(ok)
        queued = recovery.read()
        self.assertEqual(queued['plan'], recovery.plan_key(self.plan))
        self.assertEqual(queued['rows'], [])
        self.assertEqual(queued['gap'], 30)
        self.assertEqual(queued['assign'][7], [7, cell(7)])
        self.assertFalse(self.submits)

    def test_boot_request_consumed_once_and_unrelated_entry_kept(self):
        folder = self.path.parent
        boot = folder / '.termux' / 'boot' / '90-court-web'
        request = folder / 'web-boot.request'
        with patch.object(gui.web_guard, 'BOOT_FILE', boot), patch.dict(os.environ, {
                'PREFIX': '/data/data/com.termux/files/usr'}):
            request.write_text('install-court-web-boot', encoding='utf8')
            gui.web_guard.setup_if_requested(folder / 'gui.py')
            self.assertFalse(request.exists())
            self.assertIn(' --boot', boot.read_text(encoding='utf8'))
            self.assertNotIn(b'\r', boot.read_bytes())
            boot.write_text('custom', encoding='utf8')
            gui.web_guard.setup_if_requested(folder / 'gui.py')
            with self.assertRaises(RuntimeError):
                gui.web_guard.install_boot(folder / 'gui.py')
            self.assertEqual(boot.read_text(), 'custom')


if __name__ == '__main__':
    unittest.main()
