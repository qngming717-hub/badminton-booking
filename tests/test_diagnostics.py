"""Offline regression cases for connectivity, order logging and read-only reconciliation."""
import copy
import json
import unittest
import urllib.error
from unittest.mock import Mock, patch

import gui
import booking_core as core
import recovery
from test_phase1 import USERS, COOKIES, ASSIGN, cell


class Diagnostics(unittest.TestCase):
    def setUp(self):
        state = copy.deepcopy(gui.STATE)
        state.update(accounts=USERS, cookies=COOKIES[:], _record=None)
        state['job'].update(target={'assign': ASSIGN}, logs=[], results=[])
        for p in (patch.object(gui, 'STATE', state), patch.object(gui, 'HISTORY', None),
                  patch.object(gui, '_VOUCHER_CACHE', {}), patch.object(gui, 'pay_order'),
                  patch.object(gui, 'submit_order'), patch('urllib.request.urlopen'),
                  patch('urllib.request.build_opener')):
            p.start()
            self.addCleanup(p.stop)

    def test_network_signals(self):
        import diagnostics as d
        for status, url, body, ok, reason in (
                (302, '/Views/User/User.html', '', True, '可达'),
                (302, 'http://gateway/eportal/?secret', '', False, '认证'),
                (200, '', '<title>校园网认证</title>', False, '认证'),
                (511, '', '', False, '认证'),
                (503, '', '', False, '场馆'),
                (302, 'http://outside/Views/User/User.html', '', False, '异常')):
            ready, msg = d.classify(gui.BASE, status, url, body)
            self.assertEqual(ready, ok)
            self.assertIn(reason, msg)
            self.assertNotIn('secret', msg)
        self.assertIn('Wi-Fi', d.unreachable(False))
        self.assertIn('场馆', d.unreachable(True))
        self.assertIn('无法判断', d.unreachable(None))

    def test_error_redaction(self):
        for error, expected in (
            ({'type': -2, 'code': 429, 'message': '操作频繁 123456789 cookie=secret',
              '_http_status': 200}, ('HTTP 200', '429', '-2', '频繁')),
            (urllib.error.HTTPError('secret', 503, 'secret', {}, None), ('HTTP 503',)),
            (TimeoutError('secret'), ('超时',)),
            ({'type': 1, 'resultdata': None}, ('缺少订单号',))):
            logs, fallback, pay = [], Mock(), Mock()
            submit = Mock(side_effect=error) if isinstance(error, Exception) else Mock(return_value=error)
            r = core.attempt(5, 'secret', 'secret', cell(5), set(), submit, fallback, pay, logs.append)
            self.assertEqual(r['status'], 'unknown')
            fallback.assert_not_called()
            pay.assert_not_called()
            for value in expected + ('ms', '账号6'):
                self.assertIn(value, str(logs))
            self.assertNotRegex(str(logs), 'secret|123456789')

    def test_snapshot_and_readonly(self):
        day = gui.time.strftime('%Y-%m-%d')
        order = dict(cell(5), OID='a', PayStatus='1', OrderDate=day.replace('-', '/'))
        row = dict(i=6, acct='demo5', field=order['FieldName'], begin='19:30', end='20:30',
                   oid=None, status='unknown', ok=False, msg='')
        gui.STATE['job']['results'] = [row]
        def query(path, ck, timeout):
            self.assertEqual(ck, 'c5')
            return json.dumps({'datatable': [order]} if 'GetFieldOrder?' in path else [order]), None
        with patch.object(gui, 'api_get', side_effect=query):
            gui.verify_results()
        result = gui.STATE['job']['results'][0]
        self.assertTrue(result['ok'])
        self.assertIn('匹配', recovery.unpack(recovery.pack(result), USERS)['msg'])
        gui.submit_order.assert_not_called()
        gui.pay_order.assert_not_called()

    def test_list_with_only_payment_dates(self):
        orders = [{'OID': 'today', 'PayTime': '2026/12/30 07:46:10'},
                  {'OID': 'old', 'PayTime': '2026/12/28 07:46:10'}]
        def query(path, ck, timeout):
            if 'GetFieldOrder?' in path:
                return json.dumps({'datatable': orders, 'totalnum': 1}), None
            if path.endswith('today'):
                return json.dumps([dict(cell(5), OID='today', OrderDate='2026/12/30', PayStatus=1)]), None
            raise TimeoutError('old detail unavailable')
        row = dict(field=cell(5)['FieldName'], begin='19:30', end='20:30', status='unknown')
        read = Mock(side_effect=query)
        recovery.recheck(row, 'c5', '2026-12-30', read)
        self.assertEqual(row['status'], 'confirmed')
        self.assertEqual(read.call_count, 2)

    def test_totalnum_counts_pages_not_rows(self):
        pages = [[{'OID': 'old1'}, {'OID': 'old2'}], [{'OID': 'new'}]]
        def query(path, cookie, timeout):
            page = 0 if 'PageNum=1&' in path else 1
            return json.dumps({'datatable': pages[page], 'totalnum': 2}), None
        self.assertEqual(recovery.read_orders('c5', query, True), pages[0] + pages[1])
        pages[1] = pages[0]
        self.assertIsNone(recovery.read_orders('c5', query, True))

    def test_absence_vs_uncertain(self):
        day = gui.time.strftime('%Y-%m-%d')
        order = dict(cell(5), OID='a', PayStatus='1', OrderDate=day)
        for data, state in (({'datatable': [], 'totalnum': 0}, 'unmatched'),
                            ({'datatable': [], 'success': False}, 'unknown'),
                            ({'datatable': [], 'totalnum': 2}, 'unknown'),
                            ({'datatable': [dict(order, EndTime='21:30')]}, 'unmatched'),
                            ({'datatable': [dict(order, OrderDate='2020-01-01')]}, 'unmatched'),
                            ({'datatable': [order, dict(order, OID='b')]}, 'unknown'),
                            (None, 'unknown')):
            def query(path, ck, timeout):
                if data is None:
                    raise TimeoutError()
                return json.dumps(data if 'GetFieldOrder?' in path else data['datatable']), None
            row = dict(i=6, acct='demo5', field=order['FieldName'], begin='19:30', end='20:30',
                       oid=None, status='unknown', ok=False, msg='')
            gui.STATE['job']['results'] = [row]
            with patch.object(gui, 'api_get', side_effect=query):
                gui.verify_results()
            result = gui.STATE['job']['results'][0]
            self.assertEqual(result['status'], state)
            self.assertFalse(result['oid'])
            self.assertTrue(result['msg'])


if __name__ == '__main__':
    unittest.main()
