"""Offline combinations, including nonconsecutive numbers and interrupted jobs."""
import copy
import itertools
import json
import time
import unittest
from unittest.mock import patch

import gui
import recovery
import test_single
from test_phase1 import USERS, COOKIES, cell


class Combo(unittest.TestCase):
    def setUp(self):
        self.items = [dict(cell(i), FinalPrice='0.00', FieldTypeNo='test') for i in range(8)]
        self.items[1].update(FieldName='羽毛球03-2',FieldNo='03-2')
        test_single.Single.setUp(self)
        self.state.update(cookies=COOKIES[:], logged=[True]*8)
        self.orders = {}
        self.selection = [dict(i=i,user=USERS[i-1]['user'],field=it['FieldName'],
                               begin=it['BeginTime'],end=it['EndTime'])
                          for i,it in zip([8,2,5,1,7,4,6,3],self.items)]
        self.body = dict(assign=self.selection[:3], fetched_epoch=self.state['grid']['fetched_epoch'], gap=1)
        self.tick = itertools.count(int(time.time()), 1)

    def grid(self, ck):
        slots = {}
        for it in self.items:
            slots.setdefault(it['BeginTime'], dict(begin=it['BeginTime'],end=it['EndTime'],tp=1,fields={})
                             )['fields'][it['FieldName']]=it
        return list(slots), slots

    def query(self, path, cookie, timeout):
        rows = self.orders.get(cookie, [])
        if 'GetFieldOrder?' in path:
            return json.dumps(dict(datatable=rows, totalnum=int(bool(rows)))),None
        return json.dumps(rows),None

    def submit(self, cookie, it):
        self.orders[cookie]=[dict(it, OID=cookie, OrderDate=self.day, PayStatus=1)]
        return dict(type=1,resultdata=cookie)

    def run_task(self):
        ok, msg=gui.combo_start(self.body)
        self.assertTrue(ok,msg)
        self.assertFalse(gui.combo_start(self.body)[0])
        w=self.thread.call_args.kwargs
        with patch.object(gui.time,'time',side_effect=lambda:next(self.tick)):
            w['target'](*w['args'])

    def test_any_three_order_and_history(self):
        for i in [0,2,3,5,6]:
            self.state['logged'][i]=False
            self.state['cookies'][i]=None
        self.run_task()
        self.assertEqual([c.args[0] for c in gui.submit_order.call_args_list],['c7','c1','c4'])
        self.assertEqual([c.args[1]['FieldName'] for c in gui.submit_order.call_args_list],
                         [it['FieldName'] for it in self.items[:3]])
        self.assertEqual(gui.pay_order.call_count,3)
        self.assertFalse(gui.restore_job())
        self.assertEqual([r['i'] for r in self.state['job']['results']],[8,2,5])
        self.assertIn('3 / 3',self.state['job']['summary'])
        history=self.db.view(self.day, USERS)
        self.assertEqual(history['runs'][0]['source'],'自由组合')
        self.assertEqual(history['metrics']['total'],0)
        gui.login_thread.assert_not_called()
        gui.fallback_free_cell.assert_not_called()

    def test_all_eight_mixed_hours(self):
        self.body['assign']=self.selection
        self.run_task()
        self.assertIn('8 / 8',self.state['job']['summary'])
        self.assertEqual(gui.submit_order.call_count,8)

    def test_invalid_selection(self):
        a,b,c=self.body['assign']
        for seq in ([],[a,dict(b,i=8,user='demo7')],[a,dict(a,i=2,user='demo1')],
                    [a,dict(b,user='demo2')],[a,dict(b,begin='wrong')],self.selection+[b],[a,None]):
            self.assertFalse(gui.combo_start(dict(self.body,assign=seq))[0])
        self.assertFalse(gui.combo_start(dict(self.body,gap=-1))[0])
        self.assertFalse(gui.combo_start(dict(self.body,fetched_epoch=0))[0])
        self.state['logged'][1]=False
        self.assertFalse(gui.combo_start(self.body)[0])
        self.thread.assert_not_called()
        gui.submit_order.assert_not_called()

    def test_skip_unavailable_or_already_booked(self):
        self.orders['c7']=[dict(self.items[5],OID='existing',OrderDate=self.day,PayStatus=1)]
        self.items[1]['FieldState']='1'
        self.run_task()
        self.assertEqual([c.args[0] for c in gui.submit_order.call_args_list],['c4'])
        gui.pay_order.assert_called_once()
        gui.fallback_free_cell.assert_not_called()

    def test_crash_keeps_order_without_replay(self):
        def crash(cookie,it):
            if cookie=='c1':
                raise SystemExit
            return self.submit(cookie,it)
        gui.submit_order.side_effect=crash
        with self.assertRaises(SystemExit):
            self.run_task()
        self.thread.reset_mock()
        self.assertFalse(gui.restore_job())
        self.thread.assert_not_called()
        rec=recovery.read()
        self.assertTrue(rec['finished'])
        self.assertEqual([r['i'] for r in rec['rows']],[8,2])
        self.assertEqual(gui.submit_order.call_count,2)
        self.assertEqual(gui.pay_order.call_count,1)


if __name__ == '__main__':
    unittest.main()
