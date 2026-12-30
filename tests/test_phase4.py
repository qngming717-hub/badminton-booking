"""Offline regressions for account status, stale grids and two-hour selections."""
import copy
import json
import time
import unittest
from unittest.mock import patch, Mock

import book
import booking_core as core
import gui
from test_phase1 import USERS, COOKIES, cell


def row(begin, end):
    return dict(begin=begin, end=end, cells={'05': [dict(cell(i), BeginTime=begin, EndTime=end)
                                                  for i in range(4)]})


class PhaseFour(unittest.TestCase):
    def setUp(self):
        self.state = copy.deepcopy(gui.STATE)
        self.state.update(accounts=USERS, cookies=COOKIES[:], logged=[True]*8)
        self.day = time.strftime('%Y-%m-%d')
        for p in (patch.object(gui, 'STATE', self.state), patch.object(gui, 'HISTORY', None),
                  patch.object(gui, 'queue_job'), patch.object(gui, 'submit_order'),
                  patch('urllib.request.urlopen', side_effect=AssertionError('offline'))):
            p.start()
            self.addCleanup(p.stop)

    def test_missing_hour_blocks_batch_and_scheduler(self):
        self.state['grid'] = {'rows': [row('16:30','17:30'), row('18:30','19:30')]}
        plan = dict(courts=['05'], slots=[8,0])
        self.assertEqual(gui._plan_candidates(plan,self.state['grid']), (None,None))
        self.assertFalse(gui.job_start('05',0,30,'07:01')[0])
        gui.queue_job.assert_not_called()

    def test_plan_uses_real_time_not_position(self):
        grid = {'rows': [row('16:30','17:30'),row('17:30','18:30')]}
        self.assertEqual(gui._plan_candidates(dict(courts=['05'],slots=[8]),grid), ('05',0))
        self.assertEqual(gui._plan_candidates(dict(courts=['05'],slots=[0]),grid), (None,None))

    def test_time_formats_and_invalid_intervals(self):
        self.assertTrue(core.consecutive_hours(row('8:30','9:30'),row('09:30:00','10:30')))
        for b,e in [('09:29','10:29'),('09:30','10:20'),('9:30:01','10:30'),('bad','bad')]:
            self.assertFalse(core.consecutive_hours(row('08:30','09:30'),row(b,e)))

    def test_cli_blocks_disconnected_rows(self):
        slots = {}
        for b,e in [('16:30','17:30'),('18:30','19:30')]:
            slots[b]=dict(begin=b,end=e,fields={it['FieldName']:it for it in row(b,e)['cells']['05']})
        with patch('builtins.input', side_effect=EOFError), patch('builtins.print'):
            with self.assertRaises(EOFError):
                book.pick_target(list(slots),slots,['05'],auto=(5,1))

    def test_wrong_grid_revision_does_not_start(self):
        self.state['grid'] = {'fetched_epoch':time.time(),'rows':[row('16:30','17:30'),row('17:30','18:30')]}
        ok,_=gui.job_start('05',0,30,'07:01', expected_epoch=1)
        self.assertFalse(ok)
        gui.queue_job.assert_not_called()

    def test_expired_grid_cannot_submit(self):
        old=time.time()-305
        self.state['grid'] = {'fetched_epoch':old,'rows':[row('16:30','17:30'),row('17:30','18:30')]}
        with patch.object(gui,'availability',return_value={'ok':True,'statuses':['available']*8}):
            ok,_=gui.job_start('05',0,30,'07:01',expected_epoch=old)
        self.assertFalse(ok)
        gui.queue_job.assert_not_called()

    def test_whole_court_requires_available_accounts(self):
        now=time.time()
        self.state['grid']={'fetched_epoch':now,'rows':[row('16:30','17:30'),row('17:30','18:30')]}
        for status in ('pending','unknown','confirmed'):
            with patch.object(gui,'availability',return_value={'ok':True,'statuses':['available']*7+[status]}):
                self.assertFalse(gui.job_start('05',0,30,'07:01',expected_epoch=now)[0])
        gui.queue_job.assert_not_called()

    def test_checks_cached_separately_and_not_exposed_in_state(self):
        with patch.object(gui,'_CHECK_CACHE',{}), patch.object(gui,'order_status',return_value='available') as check:
            first=gui.availability()
            self.assertEqual(first['statuses'],['available']*8)
            self.assertEqual(gui.availability(),first)
            self.assertEqual(check.call_count,8)
            self.assertNotIn('demo',json.dumps(first))
            self.assertNotIn('c7',json.dumps(first))
            self.state['job']['state']='running'
            self.assertFalse(gui.availability()['ok'])
            self.state['job']['state']='done'
            self.state['order_revision']=1
            gui.availability()
            self.assertEqual(check.call_count,16)

    def test_order_check_does_not_depend_on_qr_or_vouchers(self):
        def query(path, ck, timeout):
            if ck=='c1':
                raise TimeoutError()
            if ck=='c2':
                return '{"datatable":[],"totalnum":0}',None
            if ck=='c3':
                return '<html>login</html>',None
            if ck=='c4':
                return '{"datatable":[],"totalnum":2}',None
            if 'GetFieldOrder?' in path:
                return json.dumps(dict(datatable=[dict(OID=ck,PayTime=self.day)],totalnum=1)),None
            return json.dumps([dict(cell(0),OID=ck,OrderDate=self.day,
                                   PayStatus={'c0':1,'c5':0,'c6':4,'c7':99}[ck])]),None
        with patch.object(gui,'api_get',side_effect=query), patch.object(gui,'fetch_ewm_path') as qr:
            statuses=[gui.order_status(ck,self.day) for ck in COOKIES]
        self.assertEqual(statuses,['confirmed','unknown','available','unknown','unknown','pending','available','unknown'])
        qr.assert_not_called()
        gui.submit_order.assert_not_called()

    def test_sibling_grid_refresh_is_reused(self):
        # Simulate a second page waiting for the first to finish under the grid lock.
        state=self.state
        class AlreadyRefreshing:
            def __enter__(self):
                state['grid']={'fetched_epoch':time.time()+0.1,'rows':[row('16:30','17:30')]}
            def __exit__(self,*args):
                pass
        with patch.object(gui,'_GRID_LOCK',AlreadyRefreshing()), patch.object(gui,'_refresh_grid',return_value=(True,'')) as refresh:
            self.assertTrue(gui.grid_refresh()[0])
            refresh.assert_not_called()

    def test_grid_refresh_keeps_old_data_on_incomplete_response(self):
        self.state['grid']={'fetched_epoch':111}
        good=json.dumps({'resultdata':[cell(0)]})
        with patch.object(gui,'api_get',side_effect=[(good,None),('<html>',None),(good,None)]):
            self.assertFalse(gui.grid_refresh()[0])
        self.assertEqual(self.state['grid']['fetched_epoch'],111)


if __name__ == '__main__':
    unittest.main()
