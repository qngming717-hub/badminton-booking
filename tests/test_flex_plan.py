"""Offline tests for flexible 1-or-2 target auto-booking plans."""
import copy
import http.client
import json
import pathlib
import tempfile
import threading
import unittest
from unittest.mock import patch

import gui
import recovery


def make_grid(free_map):
    """Build grid with 13 hours (08:30..21:30). free_map: {(slot_idx, court): free_count}."""
    rows = []
    for s in range(13):
        h = 8 + s
        begin = '%02d:30' % h
        end = '%02d:30' % (h + 1)
        cells = {}
        free = {}
        for ci in range(1, 10):
            c = '%02d' % ci
            n = free_map.get((s, c), 0)
            free[c] = n
            cells[c] = [
                {
                    'q': q,
                    'avail': q <= n,
                    'FieldNo': 'YMQ%03d' % ((ci - 1) * 4 + q),
                    'FieldName': '羽毛球%s-%d' % (c, q),
                    'BeginTime': begin,
                    'EndTime': end,
                    'FieldTypeNo': '03',
                    'FinalPrice': '0.00',
                }
                for q in range(1, 5)
            ]
        rows.append({'begin': begin, 'end': end, 'tp': 0 if s < 3 else 1 if s < 9 else 2, 'free': free, 'cells': cells})
    return {'fetched_epoch': 1000.0, 'courts': ['%02d' % i for i in range(1, 10)], 'rows': rows, 'field_type_no': '03'}


class FlexPlanTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.plan_path = pathlib.Path(directory.name) / 'plan.json'
        self.record_path = pathlib.Path(directory.name) / 'job.json'
        state = copy.deepcopy(gui.STATE)
        state['accounts'] = [{'user': 'u%d' % i, 'pw': 'p%d' % i} for i in range(1, 9)]
        state['cookies'] = ['ck%d' % i for i in range(1, 9)]
        state['logged'] = [True] * 8
        p = patch.multiple(
            gui,
            STATE=state,
            PLAN_FILE=str(self.plan_path),
            HISTORY=None,
            start_login_thread=lambda *a, **kw: True,
        )
        p.start()
        self.addCleanup(p.stop)
        rp = patch.object(recovery, 'RECORD', self.record_path)
        rp.start()
        self.addCleanup(rp.stop)
        server = gui.ThreadingHTTPServer((gui.HOST, 0), gui.Handler)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)

    def post_plan(self, payload):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            conn.request('POST', '/api/plan', json.dumps(payload), {'Content-Type': 'application/json'})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read())
        finally:
            conn.close()

    def test_save_single_slot_plan_including_last_hour_and_resolve(self):
        res = self.post_plan({
            'enabled': True, 'date': '2026-12-31',
            'targets': [{'court': '05', 'slot': 12}],  # 20:30-21:30
            'alt_court': False, 'alt_slot': False, 'gap': 30, 'start_time': '07:01',
        })
        self.assertTrue(res['ok'])
        plan = res['plan']
        self.assertEqual(plan['targets'], [{'court': '05', 'slot': 12}])
        self.assertFalse(gui.plan_is_consecutive_pair(gui.plan_targets(plan)))

        grid = make_grid({(12, '05'): 4})
        assign, desc = gui._plan_flexible_assign(plan, grid)
        self.assertEqual(len(assign), 4)
        self.assertEqual([i for i, _ in assign], [0, 1, 2, 3])
        self.assertIn('羽毛球05 场 20:30-21:30', desc)

        # Verify recovery accepts durable 4-account plan record
        import time
        rec = recovery.new_record(assign, gui.STATE['accounts'], '07:01', 30,
                                  {'court': None, 'start': None, 'desc': desc, 'allow_other': False,
                                   'assign': [(i + 1, it['FieldName'], it['BeginTime'], it['EndTime']) for i, it in assign]},
                                  plan, time.time())
        recovery.save(rec)
        loaded = recovery.read()
        self.assertEqual(len(loaded['assign']), 4)

    def test_save_two_nonconsecutive_different_courts_and_fallback(self):
        res = self.post_plan({
            'enabled': True, 'date': '2026-12-31',
            'targets': [{'court': '08', 'slot': 11}, {'court': '03', 'slot': 9}],
            'alt_court': True, 'alt_slot': False, 'gap': 20, 'start_time': '07:01',
        })
        self.assertTrue(res['ok'])
        plan = res['plan']
        # Sorted by (slot, court)
        self.assertEqual(plan['targets'], [{'court': '03', 'slot': 9}, {'court': '08', 'slot': 11}])

        # 03 at slot 9 is full; alt_court falls back to 01 at slot 9; 08 at slot 11 is free
        grid = make_grid({(9, '01'): 4, (11, '08'): 4})
        assign, desc = gui._plan_flexible_assign(plan, grid)
        self.assertEqual(len(assign), 8)
        self.assertEqual([i for i, _ in assign], list(range(8)))
        self.assertEqual(assign[0][1]['FieldName'], '羽毛球01-1')
        self.assertEqual(assign[4][1]['FieldName'], '羽毛球08-1')
        self.assertIn('羽毛球01 场 17:30-18:30 + 羽毛球08 场 19:30-20:30', desc)

    def test_reject_invalid_targets(self):
        for bad in ([], [{'court': '05', 'slot': 10}, {'court': '05', 'slot': 10}],
                    [{'court': '01', 'slot': 1}, {'court': '02', 'slot': 2}, {'court': '03', 'slot': 3}],
                    [{'court': '05', 'slot': 13}]):
            res = self.post_plan({'enabled': True, 'date': '2026-12-31', 'targets': bad})
            self.assertFalse(res['ok'])


if __name__ == '__main__':
    unittest.main()
