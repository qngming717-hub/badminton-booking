"""Durable records for the locally managed web booking task."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import urllib.parse
import uuid

from booking_core import apply_order_detail, set_status, verify_order

STATE_DIR = Path.home() / '.local' / 'state' / 'court-web'
RECORD = STATE_DIR / 'job.json'


def atomic_json(path, obj):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.' + path.name + '-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(obj, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        if os.name == 'posix':
            try:
                directory = os.open(str(path.parent), os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            except OSError:
                pass  # Some Android shared-storage mounts cannot fsync directories.
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def fingerprint(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def roster(accounts):
    return fingerprint([a['user'] for a in accounts[:8]])


def plan_key(plan):
    return fingerprint({k: v for k, v in plan.items() if k != 'enabled'}) if plan else None


def normalize_day(value):
    # The school returns both 2026/12/29 and 2026-12-29.
    try:
        day = str(value).strip().split(' ')[0].split('T')[0].replace('/', '-')
        return time.strftime('%Y-%m-%d', time.strptime(day, '%Y-%m-%d'))
    except ValueError:
        return ''


def new_record(assign, accounts, start_hm, gap, target, plan, now):
    day = time.strftime('%Y-%m-%d', time.localtime(now))
    start = time.mktime(time.strptime(day + ' ' + start_hm, '%Y-%m-%d %H:%M'))
    return dict(version=1, history_id=uuid.uuid4().hex, day=day, roster=roster(accounts), plan=plan_key(plan),
                assign=assign, target=target, gap=gap, start_hm=start_hm,
                deadline=max(start, now) + (len(assign) - 1) * gap + 600,
                rows=[], used=[], inflight=None, last=0, cancelled=False,
                finished=False, summary='', saved=now)


def save(record):
    if record is not None:
        record['saved'] = time.time()
        atomic_json(RECORD, record)


def read():
    if not RECORD.exists():
        return None
    r = json.loads(RECORD.read_text(encoding='utf-8'))
    numbers = [i + 1 for i, item in r['assign']]
    count = len(r['rows'])
    if r.get('single') or r.get('combo'):
        size_ok = len(numbers) == 1 if r.get('single') else 2 <= len(numbers) <= 8
        if (not size_ok or r.get('plan') or len(set(numbers)) != len(numbers)
                or any(type(i) is not int or not 1 <= i <= 8 for i in numbers)
                or numbers != [x[0] for x in r['target']['assign']]):
            raise ValueError('invalid manual selection')
    elif numbers not in (list(range(1, 9)), list(range(1, 5))):
        raise ValueError('invalid assignment')
    if (r.get('version') != 1 or count > len(numbers)
            or [row['i'] for row in r['rows']] != numbers[:count]
            or (r['inflight'] and (count == len(numbers) or r['inflight']['i'] != numbers[count]))):
        raise ValueError('invalid record')
    return r


def pack(row):
    # Exclude usernames, free-form API replies, credentials, logs and voucher data.
    return {k: row.get(k) for k in ('i', 'field', 'begin', 'end', 'oid', 'ts', 'status', 'ok', 'matched')}


def unpack(row, accounts):
    msg = '来自本机进度记录'
    if row.get('matched'):
        msg = MATCHED
    elif row.get('status') == 'unmatched':
        msg = UNMATCHED
    return dict(row, acct=accounts[row['i'] - 1]['user'], msg=msg)


def can_resume(record, accounts, now):
    return (not record['finished'] and not record['cancelled'] and roster(accounts) == record['roster']
            and record['day'] == time.strftime('%Y-%m-%d', time.localtime(now))
            and now <= record['deadline'])


MATCHED = '按当日场地和时段匹配，无法确定是否为原提交'
UNMATCHED = '该账号当日未查到匹配订单，可稍后重新核验'
UNCERTAIN = '订单查询不完整或有冲突，请稍后核验或查看学校系统'


def can_verify(row):
    return bool(row.get('oid')) or row.get('status') in ('unknown', 'unmatched')


def recheck(row, cookie, day, api_get):
    if not can_verify(row):
        return
    row.pop('check_note', None)
    result = lookup(row, cookie, day, api_get, strict=True)
    if result == 'uncertain':
        set_status(row, 'unknown', row.pop('check_note', UNCERTAIN))
    elif result in ('absent', 'occupied'):
        set_status(row, 'unmatched', UNMATCHED)
    elif row.get('matched') and row['status'] == 'confirmed':
        row['msg'] = MATCHED


def read_orders(cookie, api_get, strict):
    # The school returns totalnum as the page count, not the number of bookings.
    orders = {}
    pages = None
    for page in range(1, 9):
        path = '/Field/GetFieldOrder?PageNum=%d&PageSize=50&Condition=' % page
        body, _ = api_get(path, cookie, timeout=6)
        data = json.loads(body)
        if data.get('success') in (False, 'false') or str(data.get('code')) not in ('None', '0', '1', '200'):
            return None
        rows = data['datatable']
        total = int(data['totalnum']) if 'totalnum' in data else None
        if page == 1:
            pages = total
        elif total != pages:
            return None
        if not rows:
            if page == 1 and (rows is None or rows == []) and total == 0:
                return []
            if rows == [] and total is None and (page > 1 or not strict):
                return list(orders.values())
            return None
        if not isinstance(rows, list) or (pages is not None and pages < page):
            return None
        for order in rows:
            oid = str(order.get('OID') or '')
            if not oid or oid in orders:
                return None
            orders[oid] = order
        if page == pages or (pages is None and len(rows) < 50):
            return list(orders.values())
    return None


def day_details(orders, cookie, day, api_get):
    """Yield only validated same-day order details. Missing data is not a free account."""
    for order in orders:
        date = normalize_day(order.get('OrderDate'))
        # This service books same-day slots. Old paid rows may only expose PayTime.
        # Payment time filters candidates but cannot confirm the reservation date.
        candidate = date or normalize_day(order.get('PayTime'))
        if candidate and candidate != day:
            continue
        oid = str(order['OID'])
        raw, _ = api_get('/Field/GetFieldPayInfo?OID=' + urllib.parse.quote(oid, safe=''),
                         cookie, timeout=6)
        details = [d for d in json.loads(raw) if str(d.get('OID')) == oid]
        if len(details) != 1:
            raise ValueError('订单详情缺失或重复')
        detail = details[0]
        order_day = normalize_day(detail.get('OrderDate') or date)
        if not order_day or (date and date != order_day):
            raise ValueError('预约日期不明确')
        if order_day != day:
            continue
        if not all(detail.get(k) for k in ('FieldName', 'BeginTime', 'EndTime')):
            raise ValueError('缺少场地或时段信息')
        yield detail


def lookup(row, cookie, day, api_get, strict=False):
    """Read-only reconciliation. Never submit or pay on an ambiguous response."""
    if row.get('oid'):
        verify_order(row, cookie, api_get)
        return 'found'
    if not cookie or not day:
        return 'uncertain'
    stage = '订单列表'
    def incomplete(note):
        if strict:
            row['check_note'] = note + '，请稍后核验或查看学校系统'
        return 'uncertain'
    try:
        orders = read_orders(cookie, api_get, strict)
        if orders is None:
            return incomplete('订单列表异常或分页不完整')
        matches = []
        occupied = False
        stage = '订单详情'
        for detail in day_details(orders, cookie, day, api_get):
            if (detail['FieldName'] == row['field']
                    and str(detail['BeginTime'])[:5] == row['begin'][:5]
                    and str(detail['EndTime'])[:5] == row['end'][:5]):
                matches.append(detail)
            elif str(detail.get('PayStatus')) not in ('2', '3', '4', '101'):
                occupied = True
        if len(matches) > 1:
            return incomplete('存在多笔匹配订单')
        if matches:
            row.update(oid=str(matches[0]['OID']), matched=True)
            apply_order_detail(row, matches[0])
            return 'found'
        return 'occupied' if occupied else 'absent'
    except TimeoutError:
        return incomplete(stage + '查询超时')
    except Exception:
        return incomplete(stage + '查询失败')


def reconcile(row, cookie, day, api_get, attempted):
    found = lookup(row, cookie, day, api_get)
    if found == 'found':
        return row
    if attempted or found == 'uncertain':
        set_status(row, 'unknown', '无法确认原订单，未重复提交，请到学校系统核对')
    elif found == 'occupied':
        set_status(row, 'failed', '该账号今日已有其他订单，已跳过')
    else:
        return None
    return row
