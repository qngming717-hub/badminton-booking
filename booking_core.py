"""Common session, slot and result checks for the two Termux entry points."""
import json
import re
import time

import diagnostics
import urllib.error
import urllib.parse


PAY_STATUS_TEXT = {'0': '未支付', '1': '支付成功', '2': '支付失败', '3': '支付失败', '4': '已取消',
                   '5': '预订成功', '100': '退款申请中', '101': '已退款', '102': '退款取消'}
LABELS = {'confirmed': '已确认预约', 'pending': '已下单待确认', 'failed': '预约失败', 'unknown': '状态未知',
          'unmatched': '未查到匹配订单'}


def session_valid(api_get, cookie):
    """True for an authenticated order list, False for expired, None for transport errors."""
    if not cookie:
        return False
    try:
        body, _ = api_get('/Field/GetFieldOrder?PageNum=1&PageSize=8&Condition=', cookie, timeout=5)
    except urllib.error.HTTPError as exc:
        return False if exc.code in (401, 403) else None
    except Exception:
        return None
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return False if isinstance(body, str) and '<' in body else None
    if not isinstance(data, dict):
        return None
    if data.get('success') is False or str(data.get('code')) in ('401', '403'):
        return False
    rows = data.get('datatable')
    if isinstance(rows, list) and (rows or str(data.get('totalnum', '0')) == '0'):
        return True
    if 'datatable' in data and rows is None and str(data.get('totalnum')) == '0':
        return True
    return False


def check_session(api_get, login, user, password, cookie):
    valid = session_valid(api_get, cookie)
    if valid:
        return cookie, '会话有效'
    if valid is None:
        return None, '网络异常，无法核验会话'
    try:
        fresh = login(user, password)
    except Exception:
        return None, '重新登录失败'
    if session_valid(api_get, fresh):
        return fresh, '重新登录并核验成功'
    return None, '重新登录后仍无法核验'


def clock_minutes(value):
    match = re.fullmatch(r'([0-9]{1,2}):([0-5][0-9])(?::00)?', str(value))
    if not match or int(match[1]) > 23:
        return None
    return int(match[1]) * 60 + int(match[2])


def consecutive_hours(first, second):
    times = [clock_minutes(row.get(k)) for row in (first, second) for k in ('begin', 'end')]
    a, b, c, d = times
    return None not in times and b == c and b-a == d-c == 60


def slot_key(item):
    # Each task is for one day. A field is reusable in the next hour.
    return (str(item.get('FieldNo') or item['FieldName']), item['BeginTime'])


def set_status(result, status, message):
    result.update(status=status, ok=(status == 'confirmed'), msg=message)


def attempt(ai, user, cookie, item, used, submit, fallback, pay, log, checkpoint=None, diagnostic=None):
    """At most one alternative after an explicit rejection. Never retry an ambiguous order."""
    result = {'i': ai + 1, 'acct': user, 'field': item['FieldName'], 'begin': item['BeginTime'],
              'end': item['EndTime'], 'oid': None, 'pay_ok': None, 'pay_msg': ''}
    if not cookie:
        set_status(result, 'failed', '登录未通过，未提交')
        return result
    rejected = set()
    for turn in range(2):
        key = slot_key(item)
        if key in used or turn:
            other = fallback(used | rejected)
            if not other or slot_key(other) in used | rejected or other['BeginTime'] != result['begin']:
                if not turn:
                    set_status(result, 'failed', '该时段格子已使用，无可用替代')
                return result
            item = other
            key = slot_key(item)
            result.update(field=item['FieldName'], end=item['EndTime'])
            log('改约 %s %s' % (item['FieldName'], item['BeginTime']))
        if checkpoint:
            checkpoint(item, None)
        start = time.monotonic()
        response = error = None
        try:
            response = submit(cookie, item)
        except Exception as exc:
            error = exc
        code = response.get('type') if isinstance(response, dict) else None
        oid = response.get('resultdata') if str(code) == '1' else None
        valid_oid = type(oid) in (str, int) and bool(oid) and bool(str(oid).strip())
        if not valid_oid:
            line = diagnostics.order_log(ai + 1, turn + 1, response, error, time.monotonic() - start)
            log(line)
            if diagnostic:
                diagnostic(line)
        if str(code) not in ('0', '1'):
            used.add(key)
            set_status(result, 'unknown', '未收到明确的下单结果，请在学校系统核对')
            return result
        if str(code) == '1':
            used.add(key)
            if not valid_oid:
                set_status(result, 'unknown', '缺少订单号，请在学校系统核对')
                return result
            result['oid'] = str(oid)
            if checkpoint:
                checkpoint(item, result['oid'])
            log('已创建订单 %s，等待核验' % oid)
            try:
                result['pay_ok'], result['pay_msg'] = pay(cookie, result['oid'])
            except Exception:
                result['pay_ok'], result['pay_msg'] = False, '支付请求异常'
            log('支付接口反馈：%s' % result['pay_msg'])
            set_status(result, 'pending', '等待查询订单详情')
            return result
        rejected.add(key)
        set_status(result, 'failed', diagnostics.reason(response))
    return result


def apply_order_detail(result, detail):
    """Only a matching order from the server can promote a result to confirmed."""
    if not result.get('oid') or not isinstance(detail, dict) or str(detail.get('OID')) != str(result['oid']):
        set_status(result, 'unknown', '未取得匹配的订单详情，请重新核验')
        return
    status = str(detail.get('PayStatus'))
    if status in ('1', '5'):
        state = 'confirmed'
    elif status == '0':
        state = 'pending'
    elif status in ('2', '3', '4', '100', '101'):
        state = 'failed'
    else:
        state = 'unknown'
    set_status(result, state, PAY_STATUS_TEXT.get(status, '无法识别订单状态'))


def verify_order(result, cookie, api_get):
    if not result.get('oid'):
        return
    detail = None
    if cookie:
        try:
            path = '/Field/GetFieldPayInfo?OID=' + urllib.parse.quote(str(result['oid']), safe='')
            body, _ = api_get(path, cookie, timeout=5)
            rows = json.loads(body)
            if isinstance(rows, list):
                detail = next((r for r in rows if isinstance(r, dict)
                               and str(r.get('OID')) == str(result['oid'])), None)
        except Exception:
            pass
    apply_order_detail(result, detail)


def summary(results, total):
    counts = {s: sum(r['status'] == s for r in results) for s in LABELS}
    text = ('已确认 {confirmed} / {total}，待确认 {pending}，失败 {failed}，未知 {unknown}'
            .format(total=total, **counts))
    if counts['unmatched']:
        text += '，未查到匹配订单 %d' % counts['unmatched']
    if total > len(results):
        text += '，未执行 %d' % (total - len(results))
    return text
