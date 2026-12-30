"""Private, offline summaries. No login credentials, names, QR data or raw responses."""
import json
import re
import time
import uuid
from contextlib import closing, contextmanager
from datetime import date, timedelta

from booking_core import PAY_STATUS_TEXT, LABELS
from recovery import STATE_DIR, fingerprint, normalize_day, MATCHED, UNMATCHED, UNCERTAIN

DB = STATE_DIR / 'history.sqlite3'
NOTES = set(PAY_STATUS_TEXT.values()) | {
    '无法完整核对账号订单，未提交', '该账号今天已有订单，未提交', '格子已不可用或费用有变，未提交',
    '无法复查最新场地，未提交', MATCHED, UNMATCHED, UNCERTAIN, '登录未通过，未提交', '该时段格子已使用，无可用替代', '未收到明确的下单结果，请在学校系统核对',
    '缺少订单号，请在学校系统核对', '未取得匹配的订单详情，请重新核验',
    '无法识别订单状态', '无法确认原订单，未重复提交，请到学校系统核对', '该账号今日已有其他订单，已跳过'
}


def owner(user):
    return fingerprint(['court-history', user]) if user else ''


def quarter(field):
    m = re.search(r'(\d+)-([1-4])\s*$', str(field))
    return (m.group(1).zfill(2), m.group(2)) if m else ('', '')


def complete(rows, target):
    actual = {(quarter(r['field']), r['begin'], r['end']) for r in rows if r['status'] == 'confirmed'}
    wanted = {(quarter(field), begin, end) for _, field, begin, end in target}
    return (len(wanted) == 8 and actual == wanted
            and len({c for (c, q), b, e in actual if c}) == 1
            and len({b for _, b, _ in actual}) == 2
            and len({e for _, _, e in actual} & {b for _, b, _ in actual}) == 1)


def safe_result(row):
    status = row.get('status', 'unknown')
    status = status if status in LABELS else 'unknown'
    detail = row.get('msg')
    if detail not in NOTES:
        detail = '下单失败' if status == 'failed' and not row.get('oid') else LABELS[status]
    return dict(i=row['i'], owner=owner(row.get('acct')), field=row['field'], begin=row['begin'],
                end=row['end'], status=status, note=detail, oid=str(row.get('oid') or ''),
                ts=row.get('ts') or '', bill=str((row.get('voucher') or {}).get('BillNo') or ''))


class History:
    def __init__(self, path=DB):
        self.path = path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connection() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS runs(
              id TEXT PRIMARY KEY, day TEXT NOT NULL, stamp INTEGER NOT NULL,
              source TEXT NOT NULL, target TEXT NOT NULL, rows TEXT NOT NULL,
              filled INTEGER NOT NULL, cancelled INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS runs_day ON runs(day);
            CREATE TABLE IF NOT EXISTS vouchers(
              oid TEXT PRIMARY KEY, day TEXT NOT NULL, data TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS voucher_day ON vouchers(day);
            CREATE TABLE IF NOT EXISTS events(
              stamp INTEGER NOT NULL, day TEXT NOT NULL, kind TEXT NOT NULL,
              label TEXT NOT NULL, num INTEGER, owner TEXT);
            CREATE INDEX IF NOT EXISTS event_day ON events(day);
            """)

    @contextmanager
    def connection(self):
        import sqlite3
        with closing(sqlite3.connect(str(self.path), timeout=1.5)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def record(self, key, day, source, target, rows, cancelled=False):
        safe = [safe_result(r) for r in rows]
        with self.connection() as db:
            db.execute("""INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET rows=excluded.rows,
                    filled=excluded.filled,cancelled=excluded.cancelled""",
                       (key, day, int(time.time()), source, json.dumps(target), json.dumps(safe),
                        int(complete(safe, target)), int(cancelled)))

    def job(self, record, rows):
        key = record.get('history_id') or fingerprint([record['roster'], record['deadline'], record['target']])
        source = '单账号预约' if record.get('single') else ('自动计划' if record['plan'] else '手动预约')
        if record.get('combo'):
            source = '自由组合'
        self.record(key, record['day'], source,
                    record['target']['assign'], rows, record['cancelled'])

    def terminal(self, assign, rows):
        target = [(i + 1, it['FieldName'], it['BeginTime'], it['EndTime']) for i, it in assign]
        self.record(uuid.uuid4().hex, date.today().isoformat(), '终端预约', target, rows)

    def vouchers(self, vouchers):
        values = []
        for v in vouchers:
            day = normalize_day(v.get('OrderDate'))
            if not day or not v.get('OID') or str(v.get('PayStatus')) not in ('1', '5'):
                continue
            row = dict(i=v['acct_index'], owner=owner(v['acct']), oid=str(v['OID']),
                       bill=str(v.get('BillNo') or ''), field=str(v.get('FieldName') or ''),
                       begin=str(v.get('BeginTime') or '')[:5], end=str(v.get('EndTime') or '')[:5],
                       status='confirmed', note=PAY_STATUS_TEXT[str(v['PayStatus'])],
                       ts=str(v.get('PayTime') or '')[11:19])
            values.append((row['oid'], day, json.dumps(row)))
        if values:
            with self.connection() as db:
                db.executemany('INSERT OR REPLACE INTO vouchers VALUES(?,?,?)', values)

    def event(self, kind, label, num=None, user=None):
        with self.connection() as db:
            db.execute('INSERT INTO events VALUES(?,?,?,?,?,?)',
                       (int(time.time()), date.today().isoformat(), kind, label, num, owner(user)))

    def view(self, day, accounts):
        day = date.fromisoformat(day).isoformat() if day else date.today().isoformat()
        since = (date.today() - timedelta(days=29)).isoformat()
        positions = {owner(a['user']): i for i, a in enumerate(accounts, 1)}

        def public(row):
            row['current'] = positions.get(row.pop('owner', ''))
            return row

        with self.connection() as db:
            days = [r[0] for r in db.execute("""SELECT day FROM runs UNION SELECT day FROM vouchers
                UNION SELECT day FROM events ORDER BY day DESC""")]
            metrics = dict(db.execute("""SELECT COUNT(*) AS total, COALESCE(SUM(filled),0) AS filled
                FROM runs WHERE day>=? AND cancelled=0 AND source NOT IN ('单账号预约','自由组合')""", (since,)).fetchone())
            metrics['login'] = [public(dict(r)) for r in db.execute("""SELECT owner,MAX(num) AS i,
                COUNT(*) AS count FROM events WHERE day>=? AND kind='login'
                GROUP BY owner ORDER BY count DESC LIMIT 8""", (since,))]
            runs, known = [], set()
            for run in db.execute('SELECT * FROM runs WHERE day=? ORDER BY stamp DESC,rowid DESC', (day,)):
                rows = [public(r) for r in json.loads(run['rows'])]
                known.update(r['oid'] for r in rows if r['oid'])
                runs.append(dict(source=run['source'], stamp=run['stamp'], target=json.loads(run['target']),
                                 rows=rows, filled=bool(run['filled']), cancelled=bool(run['cancelled'])))
            extras = []
            for v in db.execute('SELECT * FROM vouchers WHERE day=? ORDER BY oid', (day,)):
                detail = json.loads(v['data'])
                if v['oid'] not in known:
                    extras.append(public(detail))
                else:
                    for run in runs:
                        for row in run['rows']:
                            if row['oid'] == v['oid'] and row['current'] == positions.get(detail['owner']):
                                row['bill'] = detail['bill']
            events = [dict(r) for r in db.execute(
                'SELECT stamp,kind,label,num FROM events WHERE day=? ORDER BY stamp DESC,rowid DESC', (day,))]
        return dict(day=day, days=days, metrics=metrics, runs=runs, extras=extras, events=events)
