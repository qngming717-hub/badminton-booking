#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cgyy 羽毛球预约 本地网页图形界面（支持 Windows / macOS / Linux / Android Termux，仅标准库）
用法（进入项目目录运行）:
    python gui.py
然后在浏览器打开:  http://127.0.0.1:8000
"""
import campus_login
import diagnostics
from booking_core import (PAY_STATUS_TEXT, LABELS, attempt, check_session, slot_key,
                          summary, clock_minutes, consecutive_hours)

import recovery
import court_history
import web_guard
import base64
import http.cookiejar
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = '127.0.0.1'
PORT = 8000
DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(DIR, 'accounts.txt')
CAMPUS_NET_FILE = os.path.join(DIR, 'campus_net.json')
CAMPUS_LOGIN_COOLDOWN = 120
PLAN_FILE = os.path.join(DIR, 'plan.json')
UI_FILE = os.path.join(DIR, 'ui.html')
BASE = 'http://cgyy.zzuli.edu.cn'
UA = ('Mozilla/5.0 (Linux; Android 14; Mobile) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 '
      'Mobile Safari/537.36')
VENUE_NO = '001'
FIELD_TYPE_NO = '03'  # 03=科学羽毛球 13=东风羽毛球
CAMPUS_FILE = os.path.join(DIR, 'campus.json')
CAMPUS_OPTIONS = [('03', '科学羽毛球'), ('13', '东风羽毛球')]

HISTORY = None
HISTORY_ERROR = False
HISTORY_REV = 0


def archive(method, *args):
    # Archive errors must never interrupt a booking or its recovery checkpoint.
    global HISTORY_ERROR, HISTORY_REV
    if HISTORY is None:
        return
    try:
        getattr(HISTORY, method)(*args)
        HISTORY_REV += 1
    except Exception:
        HISTORY_ERROR = True
        HISTORY_REV += 1


LOCK = threading.RLock()
STATE = {
    'accounts': [],          # [{'user':..,'pw':..}]
    'cookies': [],           # aligned
    'logged': [],            # aligned
    'login': {'running': False, 'logs': []},
    'offset': 0.0,
    '_record': None,
    'health': {'start': time.time(), 'heartbeat': time.monotonic(), 'network': None,
               'net_time': None, 'sync': None, 'notice': '', 'blocked': False},
    'campus_net': {'cfg': campus_login.default_config(), 'running': False, 'last_attempt': 0.0,
                   'last_ok': None, 'last_msg': '', 'auth_blocked': False, 'logs': []},
    'checked_at': 0.0,  # 最近一次所有预约账号通过会话核验的服务器时间
    'checked_at_4': 0.0,  # 最近一次前 4 个账号通过会话核验的服务器时间（单小时计划用）
    'grid': None,
    'job': {'state': 'idle', 'logs': [], 'results': [], 'target': None,
            'start_ts': None, 'cancel': False},
    'plan': None,
    'sched': {'state': 'off', 'logs': [], 'phase': ''},
}


# ---------------- 账号 ----------------
def parse_accounts(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, encoding='utf-8-sig') as f:
        lines = f.readlines()
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = re.search(r'账号\s*\d+\s*[:：]\s*(\S+)\s+密码\s*[:：]\s*(\S+)', line)
        if m:
            out.append({'user': m.group(1), 'pw': m.group(2)})
        else:
            parts = re.split(r'[,，\t]+', line)
            if len(parts) >= 2:
                out.append({'user': parts[0].strip(), 'pw': parts[1].strip()})
    return out


def merge_accounts(rows, existing):
    """密码留空时只沿用同一学号的密码，整批校验成功后才允许写入。"""
    if not isinstance(rows, list) or not rows:
        raise ValueError('至少保留一个账号')
    saved = {a['user']: a['pw'] for a in existing}
    seen = set()
    result = []
    for i, row in enumerate(rows, 1):
        if (not isinstance(row, dict) or not isinstance(row.get('user'), str)
                or not isinstance(row.get('pw', ''), str)):
            raise ValueError('第 %d 行账号格式错误' % i)
        user = row['user'].strip()
        pw = row.get('pw', '').strip()
        if not user or re.search(r'\s', user) or re.search(r'\s', pw):
            raise ValueError('第 %d 行请填写学号，学号和密码中不能包含空白字符' % i)
        if user in seen:
            raise ValueError('第 %d 行学号重复' % i)
        seen.add(user)
        pw = pw or saved.get(user)
        if not pw:
            raise ValueError('第 %d 行为新学号，请填写密码' % i)
        result.append({'user': user, 'pw': pw})
    return result


def save_accounts(accs):
    with open(ACCOUNTS_FILE, 'w', encoding='utf-8') as f:
        for i, a in enumerate(accs, 1):
            f.write('账号%d:%s  密码:%s\n' % (i, a['user'], a['pw']))


def load_accounts_to_state():
    accs = parse_accounts(ACCOUNTS_FILE)
    with LOCK:
        STATE['accounts'] = accs
        STATE['checked_at'] = 0.0
        STATE['checked_at_4'] = 0.0
        STATE['cookies'] = [None] * len(accs)
        STATE['logged'] = [False] * len(accs)
        STATE['grid'] = None


def campus_label(field_type_no=None):
    val = str(FIELD_TYPE_NO if field_type_no is None else field_type_no)
    return dict(CAMPUS_OPTIONS).get(val, '')


def load_campus_choice():
    global FIELD_TYPE_NO
    val = '03'
    try:
        with open(CAMPUS_FILE, encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            v = str(raw.get('field_type_no') or '').strip()
            if v in dict(CAMPUS_OPTIONS):
                val = v
    except Exception:
        pass
    FIELD_TYPE_NO = val


def save_campus_choice(val):
    try:
        recovery.atomic_json(CAMPUS_FILE, {'field_type_no': val})
        return True
    except Exception:
        return False


def switch_campus(val):
    """切换校区（03=科学羽毛球 / 13=东风羽毛球），清空当前余位表并持久化。"""
    global FIELD_TYPE_NO
    val = str(val or '').strip()
    if val not in dict(CAMPUS_OPTIONS):
        return False, '校区参数无效'
    with LOCK:
        if STATE['job']['state'] in ('waiting', 'running'):
            return False, '当前有预约任务进行中，不能切换校区'
        if STATE['login']['running']:
            return False, '正在登录账号，请稍后再切换校区'
        if STATE['sched'].get('state') in ('running', 'waiting_grid', 'logging_in'):
            return False, '自动预约流程进行中，不能切换校区'
        if val == FIELD_TYPE_NO:
            return True, '当前已是' + campus_label(val)
        FIELD_TYPE_NO = val
        STATE['grid'] = None
        STATE['grid_invalid'] = False
        try:
            _CHECK_CACHE.clear()
        except Exception:
            pass
        try:
            _VOUCHER_CACHE['ts'] = 0.0
        except Exception:
            pass
    if not save_campus_choice(val):
        with LOCK:
            STATE['health']['notice'] = '校区设置保存失败，重启后会恢复默认'
    return True, '已切换到' + campus_label(val)


_CAMPUS_LOCK = threading.Lock()


def load_campus_config_to_state():
    cfg = campus_login.load_config(CAMPUS_NET_FILE)
    with LOCK:
        cn = STATE.setdefault('campus_net', {'cfg': campus_login.default_config(), 'running': False,
                                             'last_attempt': 0.0, 'last_ok': None, 'last_msg': '',
                                             'auth_blocked': False, 'logs': []})
        cn['cfg'] = cfg
        cn['auth_blocked'] = False


def campus_net_log(msg):
    line = time.strftime('%H:%M:%S ') + msg
    with LOCK:
        cn = STATE.setdefault('campus_net', {'cfg': campus_login.default_config(), 'running': False,
                                             'last_attempt': 0.0, 'last_ok': None, 'last_msg': '',
                                             'auth_blocked': False, 'logs': []})
        cn['logs'].append(line)
        cn['logs'] = cn['logs'][-100:]


def try_campus_login(manual=False, force=False):
    if not _CAMPUS_LOCK.acquire(blocking=False):
        return {'ok': False, 'state': 'busy', 'msg': '校园网认证正在进行中…', 'venue_ready': False}
    try:
        with LOCK:
            cn = STATE.setdefault('campus_net', {'cfg': campus_login.default_config(), 'running': False,
                                                 'last_attempt': 0.0, 'last_ok': None, 'last_msg': '',
                                                 'auth_blocked': False, 'logs': []})
            cfg = dict(cn['cfg'])
            if not cfg.get('user') or not cfg.get('pw'):
                return {'ok': False, 'state': 'unconfigured', 'msg': '请先填写并保存校园网账号和密码',
                        'venue_ready': False}
            if not manual:
                if not cfg.get('auto_login'):
                    return {'ok': False, 'state': 'disabled', 'msg': '未开启校园网自动认证',
                            'venue_ready': False}
                if cn.get('auth_blocked'):
                    return {'ok': False, 'state': 'auth_blocked',
                            'msg': '此前校园网账号或密码错误，已暂停自动重试', 'venue_ready': False}
                if time.monotonic() - cn.get('last_attempt', 0.0) < CAMPUS_LOGIN_COOLDOWN:
                    return {'ok': False, 'state': 'cooldown', 'msg': '距离上次自动认证时间较短，稍后再试',
                            'venue_ready': False}
            cn['running'] = True
            cn['last_attempt'] = time.monotonic()
        tag = '手动' if manual else '自动'
        campus_net_log('开始%s校园网认证…' % tag)
        try:
            res = campus_login.campus_login(cfg, force=force)
        except Exception as exc:
            res = {'ok': False, 'state': 'error', 'fatal_auth': False,
                   'msg': '校园网认证异常（%s）' % type(exc).__name__, 'venue_ready': False}
        with LOCK:
            cn['running'] = False
            cn['last_ok'] = bool(res.get('ok'))
            cn['last_msg'] = res.get('msg', '')
            if res.get('fatal_auth'):
                cn['auth_blocked'] = True
            elif res.get('ok'):
                cn['auth_blocked'] = False
        campus_net_log('%s认证结果：%s' % (tag, res.get('msg', '')))
        if res.get('state') != 'already_online':
            archive('event', 'network', '校园网%s认证%s' % (tag, '成功' if res.get('ok') else '失败'))
        campus_ready()
        return {
            'ok': bool(res.get('ok')),
            'state': res.get('state', ''),
            'msg': res.get('msg', ''),
            'venue_ready': bool(res.get('venue_ready')),
        }
    finally:
        _CAMPUS_LOCK.release()


def ensure_campus_ready(allow_auto_login=True):
    ready, message = campus_ready()
    if ready or not allow_auto_login:
        return ready, message
    with LOCK:
        cn = STATE.get('campus_net') or {}
        cfg = cn.get('cfg') or {}
        should_try = (bool(cfg.get('auto_login')) and bool(cfg.get('user')) and bool(cfg.get('pw'))
                      and not cn.get('auth_blocked') and not cn.get('running')
                      and time.monotonic() - cn.get('last_attempt', 0.0) >= CAMPUS_LOGIN_COOLDOWN)
    if should_try:
        res = try_campus_login(manual=False, force=False)
        if res.get('ok'):
            return campus_ready()
    return ready, message


# ---------------- CAS / HTTP ----------------
def new_opener():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [('User-Agent', UA)]
    return op, cj


def cookie_header(cj, host_filter='zzuli'):
    return '; '.join('%s=%s' % (c.name, c.value) for c in cj if host_filter in c.domain)


def cas_login(user, pw):
    op, cj = new_opener()
    resp = op.open('http://cgyy.zzuli.edu.cn/User/UserChoose?LoginType=1', timeout=20)
    cas_url = resp.geturl()
    html = resp.read().decode('utf-8', 'replace')
    fm = re.search(r'<form[^>]*id="fm1"[^>]*action="([^"]*)"[^>]*>', html)
    if not fm:
        raise RuntimeError('CAS 登录页异常')
    action = urllib.parse.urljoin(cas_url, fm.group(1).replace('&amp;', '&'))
    hidden = {}
    for m in re.finditer(r'<input([^>]*)>', html):
        attrs = m.group(1)
        if 'type="hidden"' in attrs or 'type=hidden' in attrs:
            nm = re.search(r'name="([^"]+)"', attrs)
            vl = re.search(r'value="([^"]*)"', attrs)
            if nm:
                hidden[nm.group(1)] = vl.group(1) if vl else ''
    data = {
        'username': user,
        'password': '{gilight}_' + base64.b64encode(pw.encode()).decode(),
        'lt': hidden.get('lt', ''), 'execution': hidden.get('execution', ''),
        '_eventId': hidden.get('_eventId', 'submit'),
        'accountLogin': hidden.get('accountLogin', '1'),
        'secret': hidden.get('secret', ''),
    }
    req = urllib.request.Request(action, data=urllib.parse.urlencode(data).encode(),
                                 headers={'Content-Type': 'application/x-www-form-urlencoded',
                                          'Referer': cas_url})
    r2 = op.open(req, timeout=20)
    r2.read()
    ck = cookie_header(cj, 'zzuli')
    if '.ASPXAUTH' not in ck:
        raise RuntimeError('登录未成功')
    return ck


def api_get(path, cookie, timeout=15, *, with_status=False):
    url = path if path.startswith('http') else BASE + path
    req = urllib.request.Request(url, headers={
        'Cookie': cookie, 'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode('utf-8', 'replace')
        return body, r.status if with_status else r.headers.get('Date')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def campus_ready(timeout=5):
    # Only probe the venue. Never follow captive portal redirects or send credentials.
    try:
        op = urllib.request.build_opener(_NoRedirect)
        op.addheaders = [('User-Agent', UA)]
        try:
            response = op.open(BASE + '/', timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            status = response.code
            location = response.headers.get('Location', '')
            body = response.read(8192).decode('utf-8', 'replace') if status == 200 else ''
            ready, message = diagnostics.classify(BASE, status, location, body)
    except Exception:
        ready, message = False, diagnostics.unreachable(diagnostics.wifi_connected())
    with LOCK:
        health = STATE['health']
        previous = health['network']
        changed = message != health.get('net_reason')
        health.update(network=ready, net_reason=message, net_time=time.time())
    if changed and (not ready or previous is False):
        archive('event', 'network', message)
    return ready, message


def sync_clock(cookie):
    try:
        resp = urllib.request.urlopen(urllib.request.Request(
            BASE + '/Field/GetWeek?VenueNo=%s' % VENUE_NO,
            headers={'Cookie': cookie, 'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest'}), timeout=15)
        dh = resp.headers.get('Date')
        resp.read()
        if dh:
            srv = parsedate_to_datetime(dh).timestamp()
            with LOCK:
                STATE['offset'] = srv - time.time()
                STATE['health']['sync'] = time.time()
    except Exception:
        pass


def login_log(msg):
    with LOCK:
        STATE['login']['logs'].append(time.strftime('%H:%M:%S ') + msg)
        STATE['login']['logs'] = STATE['login']['logs'][-200:]


def login_thread(validate=False):
    with LOCK:
        accounts = list(STATE['accounts'])
        previous = list(STATE['cookies'])
        STATE['checked_at'] = 0.0
        STATE['checked_at_4'] = 0.0
        STATE['login'] = {'running': True, 'logs': []}
    login_log(('核验 %d 个账号的会话' if validate else '登录并核验 %d 个账号') % len(accounts))
    net_ok, net_msg = False, ''
    for _try in range(3):
        net_ok, net_msg = ensure_campus_ready(allow_auto_login=(_try == 0))
        if net_ok:
            break
        time.sleep(2)
    if not net_ok:
        archive('event', 'network', '登录时校园网或场馆不可达')
        login_log('校园网当前不可用：%s（请检查 WLAN 连接/认证）' % net_msg)
        with LOCK:
            STATE['logged'] = [False] * len(accounts)
            STATE['login']['running'] = False
        return
    cookies, logged = [], []
    n = len(accounts)
    for i, a in enumerate(accounts, 1):
        old = previous[i - 1] if validate and i <= len(previous) else None
        ck, message = check_session(api_get, cas_login, a['user'], a['pw'], old)
        cookies.append(ck)
        logged.append(bool(ck))
        if not ck:
            archive('event', 'login', message, i, a['user'])
        login_log('[%d/%d] %s %s' % (i, n, a['user'], message))
    for ck in cookies:
        if ck:
            sync_clock(ck)
            break
    with LOCK:
        _CHECK_CACHE.clear()
        _VOUCHER_CACHE['data'] = None
        STATE['cookies'] = cookies
        STATE['logged'] = logged
        if len(logged) >= 4 and all(logged[:4]):
            STATE['checked_at_4'] = time.time() + STATE['offset']
        if len(logged) >= 8 and all(logged[:8]):
            STATE['checked_at'] = time.time() + STATE['offset']
        STATE['login']['running'] = False
    login_log('登录完成：成功 %d / %d' % (sum(logged), n))


def start_login_thread(validate=False):
    with LOCK:
        if STATE['login']['running'] or STATE['job']['state'] in ('waiting', 'running'):
            return False
        STATE['login']['running'] = True
        STATE['login']['logs'] = []
    t = threading.Thread(target=login_thread, args=(validate,), daemon=True)
    t.start()
    return True


# ---------------- 场地 ----------------
def avail(it):
    return it.get('FieldState') == '0' and it.get('TimeStatus') == '1'


def court_of(field_name):
    m = re.search(r'(\d+)-(\d+)\s*$', field_name)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def get_cookie():
    with LOCK:
        for c in STATE['cookies']:
            if c:
                return c
    return None


def fetch_grid_raw(cookie):
    slots = {}
    order = []
    for tp in (0, 1, 2):
        body, _ = api_get('/Field/GetVenueStateNew?dateadd=0&TimePeriod=%d&VenueNo=%s&FieldTypeNo=%s&_=%d'
                          % (tp, VENUE_NO, FIELD_TYPE_NO, int(time.time() * 1000)), cookie)
        j = json.loads(body)
        rd = j['resultdata']
        if isinstance(rd, str):
            rd = json.loads(rd) if rd else []
        if not isinstance(rd, list) or j.get('success') is False:
            raise ValueError('场地响应不完整')
        for it in rd:
            b = it.get('BeginTime')
            if (clock_minutes(b) is None or clock_minutes(it.get('EndTime')) is None
                    or not it.get('FieldName') or (b in slots and slots[b]['end'] != it['EndTime'])):
                raise ValueError('场地时段有误')
            if b not in slots:
                slots[b] = {'begin': b, 'end': it.get('EndTime'), 'tp': tp, 'fields': {}}
                order.append(b)
            slots[b]['fields'][it.get('FieldName')] = it
    order.sort(key=clock_minutes)
    return order, slots


_GRID_LOCK = threading.Lock()


def grid_refresh():
    requested = time.time() + STATE['offset']
    with _GRID_LOCK:
        with LOCK:
            latest = STATE['grid']
            if latest and current_grid(latest) and latest['fetched_epoch'] >= requested:
                return True, '已更新'
        ready, message = _refresh_grid()
        with LOCK:
            STATE['grid_invalid'] = not ready
        return ready, message


def current_grid(grid):
    epoch = grid.get('fetched_epoch')
    now = time.time() + STATE['offset']
    return (not STATE.get('grid_invalid') and isinstance(epoch, (float, int))
            and -5 <= now - epoch < 300
            and datetime.fromtimestamp(epoch).date() == datetime.fromtimestamp(now).date())


def _refresh_grid():
    ck = get_cookie()
    if not ck:
        return False, '请先登录账号'
    try:
        order, slots = fetch_grid_raw(ck)
    except Exception:
        return False, '刷新失败或数据不完整，请检查网络和登录状态'
    if not order:
        return False, '未获取到场地数据（可能还未放号或不在校园网）'
    courts = set()
    for s in slots.values():
        for fn in s['fields']:
            c, q = court_of(fn)
            if c:
                courts.add(c)
    courts = sorted(courts)
    rows = []
    for b in order:
        s = slots[b]
        row = {'begin': b, 'end': s['end'], 'tp': s['tp'], 'free': {}, 'cells': {}}
        for c in courts:
            items = []
            free = 0
            for fn, it in s['fields'].items():
                cc, q = court_of(fn)
                if cc != c:
                    continue
                av = avail(it)
                if av:
                    free += 1
                items.append({'q': q, 'avail': av, 'FieldNo': it.get('FieldNo'),
                              'FieldName': it.get('FieldName'), 'BeginTime': it.get('BeginTime'),
                              'EndTime': it.get('EndTime'), 'FieldTypeNo': it.get('FieldTypeNo'),
                              'FinalPrice': it.get('FinalPrice')})
            items.sort(key=lambda x: x['q'] if x['q'] is not None else 99)
            row['free'][c] = free
            row['cells'][c] = items
        rows.append(row)
    grid = {'fetched_epoch': time.time() + STATE['offset'], 'courts': courts, 'rows': rows,
            'field_type_no': FIELD_TYPE_NO}
    with LOCK:
        if ck not in STATE['cookies']:
            return False, '登录状态已变化，请重新刷新'
        STATE['grid'] = grid
    return True, '已更新'


# ---------------- 下单 ----------------
def make_query(item):
    payload = [{
        'FieldNo': item['FieldNo'], 'FieldTypeNo': item['FieldTypeNo'],
        'FieldName': item['FieldName'], 'BeginTime': item['BeginTime'],
        'Endtime': item['EndTime'], 'Price': item['FinalPrice'],
    }]
    qs = urllib.parse.urlencode({
        'checkdata': json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
        'dateadd': '0', 'VenueNo': VENUE_NO})
    return '/Field/OrderField?' + qs, payload


def submit_order(cookie, item):
    path, payload = make_query(item)
    body, status = api_get(path, cookie, timeout=15, with_status=True)
    return diagnostics.order_response(body, status)


def fallback_free_cell(cookie, court, slot_begin, used, allow_other=False):
    """同场同时段找空位；allow_other=True 时退而求其次找其他场地的同时段空位（优先相邻场）"""
    try:
        order, slots = fetch_grid_raw(cookie)
    except Exception:
        return None
    if slot_begin not in slots:
        return None
    try:
        target_c = int(court)
    except Exception:
        target_c = None
    best = None  # (score, item)
    for fn, it in slots[slot_begin]['fields'].items():
        c, q = court_of(fn)
        if not c or not avail(it) or slot_key(it) in used:
            continue
        if c == court:
            score = (0, q or 99)
        elif allow_other:
            try:
                dist = abs(int(c) - target_c) if target_c is not None else 99
            except Exception:
                dist = 99
            score = (1, dist, q or 99)
        else:
            continue
        if best is None or score < best[0]:
            best = (score, it)
    return best[1] if best else None


def get_card_no(cookie):
    """取当前账号的会员卡号（0元支付效期卡），失败返回 None"""
    try:
        body, _ = api_get('/User/GetCardInfo', cookie)
        arr = json.loads(body)
        if isinstance(arr, list) and arr:
            return arr[0].get('CardNo')
    except Exception:
        pass
    try:
        body, _ = api_get('/Field/GetMemberInfo?VenueNo=%s' % VENUE_NO, cookie)
        j = json.loads(body)
        cards = json.loads(j.get('MemberCard') or '[]')
        if cards:
            return cards[0].get('CardNo')
    except Exception:
        pass
    return None


def pay_order(cookie, oid, retries=2):
    """用会员卡（0 元支付）完成下单后的确认支付，返回 (ok, msg)"""
    cardno = get_card_no(cookie)
    params = {
        'PayNo': '02', 'Money': '0', 'CardMoney': '1', 'Count': '0.00', 'MemberNo': '',
        'CardNo': cardno or '', 'BillType': '100', 'Password': '', 'IsCheckPassword': '0',
        'OID': oid, 'VenueNo': VENUE_NO, 'PayDiscount': '100', 'IsUseMemberType': '1', 'EWMNum': '1',
    }
    msg = ''
    for _ in range(retries):
        try:
            body, _ = api_get('/Field/CardPay?' + urllib.parse.urlencode(params), cookie)
            j = json.loads(body)
            if j.get('type') == 1:
                return True, j.get('message') or '预订成功'
            msg = j.get('message') or str(j)
            if '会员卡' in str(msg) and not cardno:
                return False, msg
        except Exception as e:
            msg = repr(e)
        time.sleep(0.5)
    return False, msg


def job_log(msg):
    line = time.strftime('%H:%M:%S ') + msg
    with LOCK:
        STATE['job']['logs'].append(line)
        STATE['job']['logs'] = STATE['job']['logs'][-500:]


def persist_job():
    with LOCK:
        recovery.save(STATE['_record'])


def finish_job(message, rows=None):
    with LOCK:
        job = STATE['job']
        record = STATE['_record']
        if rows is not None:
            job['results'] = rows
        if record:
            record.update(finished=True, summary=message, inflight=None,
                          rows=[recovery.pack(row) for row in job['results']])
            persist_job()
        job.update(state='done', verifying=False, summary=message, recovering=False)
        STATE['order_revision'] = STATE.get('order_revision', 0) + 1
        _CHECK_CACHE.clear()
        _VOUCHER_CACHE['data'] = None
        if record:
            archive('job', record, job['results'])


def storage_error():
    with LOCK:
        message = '任务记录异常，已停止提交，请核对学校订单和本机存储'
        STATE['health'].update(notice=message, blocked=True)
        STATE['job'].update(state='done', verifying=False, summary=message)
        job_log(message)


def run_guarded(func, *args):
    try:
        func(*args)
    except Exception as exc:
        job_log('任务中断（%s）' % type(exc).__name__)
        storage_error()


def job_thread(assign, gap, start_hm, accounts, allow_other=False, resume=False):
    # Exact selections start immediately. Timed whole-court jobs keep their own preflight.
    t = datetime.strptime(start_hm, '%H:%M')
    start_ts = datetime.combine(datetime.now().date(), dtime(t.hour, t.minute, 0)).timestamp()
    with LOCK:
        record = STATE['_record']
        manual = bool(record and (record.get('single') or record.get('combo')))
        if not manual:
            STATE['job'].update(state='waiting', start_ts=start_ts)
    if manual:
        job_log(STATE['job']['target']['desc'])
    else:
        job_log('目标：%s，间隔 %d 秒，开始时间 %s' % (STATE['job']['target']['desc'], gap, start_hm))
    checked = False
    while not manual:
        if STATE['job'].get('cancel'):
            job_log('已取消')
            with LOCK:
                finish_job('已取消，未提交')
            return
        now_srv = time.time() + STATE['offset']
        if not checked and now_srv >= start_ts - 60:
            checked = True
            verified_ts = max(STATE['checked_at'], STATE.get('checked_at_4', 0.0)) if len(assign) <= 4 else STATE['checked_at']
            if not 0 <= now_srv - verified_ts < 600:
                job_log('提交前核验登录状态')
                login_thread(validate=True)
                verified_ts = max(STATE['checked_at'], STATE.get('checked_at_4', 0.0)) if len(assign) <= 4 else STATE['checked_at']
                if not verified_ts:
                    job_log('未能核验所有预约账号，未提交，请检查登录日志')
                    with LOCK:
                        finish_job('登录核验未通过，未提交')
                    return
                continue
        if now_srv >= start_ts:
            break
        time.sleep(min(0.3, max(0.02, start_ts - now_srv)))

    with LOCK:
        STATE['job']['state'] = 'running'
    cookies = list(STATE['cookies'])
    results = list(STATE['job']['results'])
    used = {tuple(key) for key in record['used']} if record else set()
    last_t = (record['last'] or None) if record else None
    for ai, item in assign[len(results):]:
        if STATE['job'].get('cancel'):
            job_log('已取消')
            break
        if last_t is not None:
            while True:
                if STATE['job'].get('cancel'):
                    break
                wait = last_t + gap - time.time()
                if wait <= 0:
                    break
                time.sleep(min(0.2, wait))
            if STATE['job'].get('cancel'):
                job_log('已取消')
                break
        acct = accounts[ai]['user']
        ck = cookies[ai] if ai < len(cookies) else None
        stamp = time.strftime('%H:%M:%S')
        court, _ = court_of(item['FieldName'])

        def fallback(excluded):
            if manual:
                return None
            return fallback_free_cell(ck, court, item['BeginTime'], excluded, allow_other)

        def checkpoint(selected, oid):
            if not record:
                return
            with LOCK:
                if STATE['job']['cancel'] and not oid:
                    raise InterruptedError
                record.update(inflight={'i': ai + 1, 'field': selected['FieldName'],
                                        'begin': selected['BeginTime'], 'end': selected['EndTime'],
                                        'oid': oid, 'ts': stamp, 'status': 'unknown', 'ok': False,
                                        'key': slot_key(selected)}, last=time.time())
                persist_job()

        row = None
        if record and record.get('combo'):
            if not recovery.can_resume(record, accounts, time.time() + STATE['offset']):
                job_log('已超出任务有效期，停止后续提交')
                break
            job_log('核对账号 %d 的订单和所选格子' % (ai + 1))
            fresh, message = check_choice(item, ck, record['day'])
            if STATE['job'].get('cancel'):
                break
            if fresh is None:
                row = dict(i=ai+1, acct=acct, field=item['FieldName'], begin=item['BeginTime'],
                           end=item['EndTime'], oid=None, status='failed', ok=False, msg=message)
            else:
                item = fresh
                stamp = time.strftime('%H:%M:%S')
        if resume:
            candidate = dict(i=ai + 1, acct=acct, field=item['FieldName'], begin=item['BeginTime'],
                             end=item['EndTime'], oid=None)
            row = recovery.reconcile(candidate, ck, record['day'], api_get, attempted=False)
            if row:
                job_log('账号%d 已有订单或查询不确定，跳过提交' % (ai + 1))
                if row['oid']:
                    used.add(slot_key(item))
        if row is None:
            if STATE['job']['cancel']:
                break
            if record and not recovery.can_resume(record, accounts, time.time() + STATE['offset']):
                job_log('已超出原任务有效期，停止后续提交')
                break
            last_t = time.time()
            job_log('[%s] 账号%d → %s %s' % (stamp, ai + 1, item['FieldName'], item['BeginTime']))
            try:
                pay = (lambda cookie, oid: pay_order(cookie, oid, retries=1)) if manual else pay_order
                row = attempt(ai, acct, ck, item, used, submit_order, fallback, pay, job_log,
                              checkpoint=checkpoint,
                              diagnostic=lambda line: archive('event', 'order', line, ai+1, acct))
            except InterruptedError:
                if not STATE['job']['cancel']:
                    raise
                break
        row['ts'] = stamp
        results.append(row)
        if not row['oid']:
            job_log('%s：%s' % (LABELS[row['status']], row['msg']))
        with LOCK:
            STATE['job']['results'] = list(results)
            if record:
                record.update(rows=[recovery.pack(r) for r in results], used=list(used), inflight=None)
                persist_job()
    with LOCK:
        STATE['job']['verifying'] = True
    verify_results()


def verify_results():
    # 只查询原账号的订单详情，不重新下单或支付。
    with LOCK:
        job = STATE['job']
        results = [dict(r) for r in job['results']]
        cookies = {a['user']: ck for a, ck in zip(STATE['accounts'], STATE['cookies'])}
        total = len(job['target']['assign'])
        record = STATE['_record']
        day = record['day'] if record else time.strftime('%Y-%m-%d')
    job_log('正在核验学校订单状态')
    for row in results:
        if recovery.can_verify(row):
            recovery.recheck(row, cookies.get(row['acct']), day, api_get)
            job_log('账号%d %s：%s' % (row['i'], LABELS[row['status']], row['msg']))
    message = summary(results, total)
    if job.get('cancel'):
        message = '任务已停止，' + message
    with LOCK:
        job_log(message)
        finish_job(message, results)


def job_start(court, start_idx, gap, start_hm, allow_other=False, plan=None, expected_epoch=None):
    with LOCK:
        grid = STATE['grid']
        accounts = list(STATE['accounts'])
    if not grid:
        return False, '请先刷新场地'
    if expected_epoch is not None and grid.get('fetched_epoch') != expected_epoch:
        return False, '场地表已更新，请重新核对时段'
    if expected_epoch is not None and not current_grid(grid):
        return False, '余位数据已失效，请刷新场地'
    rows = grid['rows']
    if start_idx < 0 or start_idx >= len(rows) - 1:
        return False, '开始时段无效'
    r0, r1 = rows[start_idx], rows[start_idx + 1]
    if not consecutive_hours(r0, r1):
        return False, '时段不连续或不足两小时，请重选'
    f0 = [c for c in r0['cells'].get(court, []) if c['avail']]
    f1 = [c for c in r1['cells'].get(court, []) if c['avail']]
    if len(f0) < 4 or len(f1) < 4:
        return False, '该场该时段可约格子不足（%d / %d），请重选' % (len(f0), len(f1))
    if len(accounts) < 8:
        return False, '需要 8 个账号（当前 %d 个），请在账号管理中补齐' % len(accounts)
    assign = []
    for k in range(4):
        assign.append((k, f0[k]))
    for k in range(4):
        assign.append((4 + k, f1[k]))
    if plan is None:
        checked = availability()
        if not checked.get('ok') or checked.get('statuses') != ['available']*8:
            return False, '整场需要 8 个可用账号，请核验今日订单'
    desc = '羽毛球%s 场 %s-%s + %s-%s' % (court, r0['begin'], r0['end'], r1['begin'], r1['end'])
    with LOCK:
        if STATE['login']['running'] or STATE['job']['state'] in ('waiting', 'running'):
            return False, '正在登录或执行任务'
        if (accounts != STATE['accounts'] or grid is not STATE['grid']
                or (expected_epoch is not None and not current_grid(grid))):
            return False, '账号或场地已变化，请刷新场地'
        if STATE['health']['blocked']:
            return False, '任务记录异常，请检查本机存储及学校订单'
        if plan is not None and (plan is not STATE['plan'] or not plan['enabled']):
            return False, '原计划已变更'
        return queue_job(assign, accounts, court, start_idx, desc, gap, start_hm, allow_other, plan)


def queue_job(assign, accounts, court, start_idx, desc, gap, start_hm, allow_other, plan, manual=False):
    # Caller holds LOCK so the progress file and live task change together.
    target = dict(court=court, start=start_idx, desc=desc, allow_other=bool(allow_other),
                  assign=[(i + 1, it['FieldName'], it['BeginTime'], it['EndTime']) for i, it in assign])
    job = dict(state='running' if manual else 'waiting', logs=[], results=[], target=target,
               start_ts=None, cancel=False)
    try:
        record = recovery.new_record(assign, accounts, start_hm, gap, target, plan, time.time() + STATE['offset'])
        if manual:
            record['single' if len(assign) == 1 else 'combo'] = True
            # Recovery only needs the selection. Keep raw venue replies out of the snapshot.
            record['assign'] = [(i, {k: it[k] for k in ('FieldName', 'BeginTime', 'EndTime')})
                                for i, it in assign]
        recovery.save(record)
    except (OSError, ValueError):
        return False, '无法保存进度，请检查开始时间和存储空间，未提交'
    STATE['_record'] = record
    STATE['job'] = job
    if manual:
        STATE['grid'] = None
    threading.Thread(target=run_guarded, args=(job_thread, assign, gap, start_hm, accounts, allow_other),
                     daemon=True).start()
    return True, desc


def single_start(body):
    """Keep existing open tablet pages working after an update."""
    if not isinstance(body, dict):
        return False, '请选择预约账号'
    return combo_start(dict(assign=[body], fetched_epoch=body.get('fetched_epoch')))


def validate_choices(choices, accounts, grid, day, prior):
    assign, users, keys = [], set(), set()
    for choice in choices:
        if not isinstance(choice, dict) or type(choice.get('i')) is not int:
            raise ValueError('请选择预约账号')
        i = choice['i']
        if not 1 <= i <= min(len(accounts), 8) or accounts[i-1]['user'] != choice.get('user'):
            raise ValueError('账号已变化，请重新选择')
        user = choice['user']
        if user in users:
            raise ValueError('同一账号只能分配一次')
        if not STATE['logged'][i-1] or not STATE['cookies'][i-1]:
            raise ValueError('账号 %d 尚未登录' % i)
        if (STATE['_record'] or {}).get('day') == day.isoformat() and any(
                r.get('acct') == user and r['status'] in ('confirmed', 'pending', 'unknown')
                for r in prior['results']):
            raise ValueError('账号 %d 已有订单或结果待核验，请先核验订单' % i)
        court, quarter = court_of(str(choice.get('field')))
        if not court or quarter not in (1, 2, 3, 4):
            raise ValueError('无效的格子')
        options = [it for row in grid['rows'] for it in row['cells'].get(court, [])
                   if it['avail'] and it['FieldName'] == choice['field'] and it['BeginTime'] == choice.get('begin')
                   and it['EndTime'] == choice.get('end')]
        if len(options) != 1 or not re.fullmatch(r'0(?:[.]0+)?', str(options[0].get('FinalPrice'))):
            raise ValueError('请选择今天可预约的 0 元格子')
        selected = options[0]
        if slot_key(selected) in keys:
            raise ValueError('同一时段的同一格不能重复选择')
        users.add(user)
        keys.add(slot_key(selected))
        assign.append((i-1, selected))
    return assign


def check_choice(selected, cookie, day):
    """Query only the assigned account. No fallback to other accounts or cells."""
    candidate = dict(field=selected['FieldName'], begin=selected['BeginTime'], end=selected['EndTime'])
    result = recovery.lookup(candidate, cookie, day, api_get, strict=True)
    if result == 'uncertain':
        return None, '无法完整核对账号订单，未提交'
    if result != 'absent':
        return None, '该账号今天已有订单，未提交'
    try:
        _, slots = fetch_grid_raw(cookie)
        item = slots.get(candidate['begin'], {}).get('fields', {}).get(candidate['field'])
        if not item or not avail(item) or any(item.get(k) != selected.get(k) for k in
                ('FieldNo', 'FieldName', 'FieldTypeNo', 'BeginTime', 'EndTime', 'FinalPrice')):
            return None, '格子已不可用或费用有变，未提交'
        return item, ''
    except Exception:
        return None, '无法复查最新场地，未提交'


def combo_start(body):
    choices = body.get('assign') if isinstance(body, dict) else None
    if not isinstance(choices, list) or not 1 <= len(choices) <= 8:
        return False, '请选择 1 至 8 组账号和格子'
    gap = body.get('gap', 30)
    if type(gap) is not int or not 1 <= gap <= 300:
        return False, '换号间隔应为 1 至 300 秒'
    with LOCK:
        accounts = list(STATE['accounts'])
        prior = STATE['job']
        if STATE['login']['running'] or prior['state'] in ('waiting', 'running') or STATE['health']['blocked']:
            return False, '请等待当前任务完成并检查服务状态'
        grid = STATE['grid']
        if not grid or not current_grid(grid) or grid['fetched_epoch'] != body.get('fetched_epoch'):
            return False, '场地表已更新，请重新选择格子'
        day = datetime.fromtimestamp(grid['fetched_epoch']).date()
        now = datetime.fromtimestamp(time.time() + STATE['offset'])
        if day != now.date():
            return False, '请刷新今天的场地表'
        try:
            assign = validate_choices(choices, accounts, grid, day, prior)
        except ValueError as exc:
            return False, str(exc)
        if len(assign) > 1:
            desc = '自由组合 · %d 个账号 · 间隔 %d 秒' % (len(assign), gap)
            return queue_job(assign, accounts, None, None, desc, gap, now.strftime('%H:%M'),
                             False, None, manual=True)
        # Preserve the previous task on a one-cell preflight failure.
        ai, selected = assign[0]
        cookie = STATE['cookies'][ai]
        checking = dict(prior, state='running', verifying=True, checking_single=True)
        STATE['job'] = checking
    try:
        item, message = check_choice(selected, cookie, day.isoformat())
        if not item:
            return False, message
        with LOCK:
            now = datetime.fromtimestamp(time.time() + STATE['offset'])
            if (now.date() != day or STATE['job'] is not checking or STATE['accounts'] != accounts
                    or STATE['cookies'][ai] != cookie or STATE['health']['blocked']):
                return False, '预约条件已变化，请刷新后重选'
            desc = '账号%d · %s %s–%s' % (ai+1, item['FieldName'], item['BeginTime'], item['EndTime'])
            return queue_job([(ai, item)], accounts, None, None, desc, 0, now.strftime('%H:%M'),
                             False, None, manual=True)
    finally:
        with LOCK:
            if STATE['job'] is checking:
                STATE['job'] = prior


# ---------------- 自动预约计划 / 调度 ----------------
def load_plan():
    plan = None
    if os.path.exists(PLAN_FILE):
        try:
            with open(PLAN_FILE, encoding='utf-8') as f:
                plan = json.load(f)
        except Exception:
            plan = None
    with LOCK:
        STATE['plan'] = plan
        STATE['sched'] = {'state': 'armed' if (plan and plan.get('enabled')) else 'off',
                          'logs': [], 'phase': ''}
    return plan


def save_plan_file(plan):
    try:
        recovery.atomic_json(PLAN_FILE, plan)
        return True
    except OSError:
        STATE['health']['notice'] = '计划保存失败，请检查存储空间'
        return False


def sched_log(msg):
    if msg.startswith('没有满足'):
        archive('event', 'plan', '计划未找到连续两小时的完整场地')
    elif msg.startswith('自动启动预约失败'):
        archive('event', 'plan', '自动预约未能启动')
    elif '过期' in msg:
        archive('event', 'plan', '预约计划已过期')
    line = time.strftime('%m-%d %H:%M:%S ') + msg
    with LOCK:
        STATE['sched']['logs'].append(line)
        STATE['sched']['logs'] = STATE['sched']['logs'][-200:]


def plan_targets(plan):
    raw = plan.get('targets') if isinstance(plan, dict) else None
    if isinstance(raw, list) and 1 <= len(raw) <= 2:
        out = []
        for item in raw:
            if isinstance(item, dict) and 'court' in item and 'slot' in item:
                out.append({'court': str(item['court']).zfill(2), 'slot': int(item['slot'])})
        if len(out) == len(raw):
            return out
    if isinstance(plan, dict) and 'court' in plan and 'slot' in plan:
        c = str(plan['court']).zfill(2)
        s = int(plan['slot'])
        return [{'court': c, 'slot': s}, {'court': c, 'slot': s + 1}]
    return []


def plan_is_consecutive_pair(targets):
    return (len(targets) == 2 and targets[0]['court'] == targets[1]['court']
            and targets[1]['slot'] == targets[0]['slot'] + 1)


def _plan_candidates(plan, grid):
    """按 plan['slots'] × plan['courts'] 优先级，返回第一个满足「两小时各 4 格可约」的 (court, slot_idx)"""
    rows = grid['rows']
    # Plan indices refer to the fixed 08:30, 09:30 ... menu, not to rows returned today.
    for slot in plan.get('slots', []):
        minute = 8*60 + 30 + slot*60
        si = next((i for i, row in enumerate(rows) if clock_minutes(row['begin']) == minute), None)
        if si is None or si >= len(rows)-1:
            continue
        r0, r1 = rows[si], rows[si + 1]
        if not consecutive_hours(r0, r1):
            continue
        for c in plan.get('courts', []):
            f0 = [x for x in r0['cells'].get(c, []) if x['avail']]
            f1 = [x for x in r1['cells'].get(c, []) if x['avail']]
            if len(f0) >= 4 and len(f1) >= 4:
                return c, si
    return None, None


def _plan_flexible_assign(plan, grid):
    """Resolve 1-hour (4 accounts) or 2-independent-slot (8 accounts) plan targets."""
    targets = plan_targets(plan)
    if not targets:
        return None, ''
    rows = grid['rows']
    all_courts = ['%02d' % i for i in range(1, 10)]
    alt_court = bool(plan.get('alt_court', False))
    alt_slot = bool(plan.get('alt_slot', False))
    picked_keys = set()
    assign = []
    parts = []
    for idx, t in enumerate(targets):
        court = t['court']
        slot = t['slot']
        cand_slots = [slot] + (sorted([i for i in range(13) if i != slot], key=lambda i: (abs(i - slot), i)) if alt_slot else [])
        cand_courts = [court] + ([c for c in all_courts if c != court] if alt_court else [])
        chosen = None
        for s in cand_slots:
            minute = 8 * 60 + 30 + s * 60
            si = next((i for i, row in enumerate(rows) if clock_minutes(row['begin']) == minute), None)
            if si is None:
                continue
            row = rows[si]
            for c in cand_courts:
                if (c, row['begin']) in picked_keys:
                    continue
                free = [x for x in row['cells'].get(c, []) if x['avail']]
                if len(free) >= 4:
                    chosen = (c, row, free[:4])
                    break
            if chosen:
                break
        if not chosen:
            return None, ''
        c, row, cells = chosen
        picked_keys.add((c, row['begin']))
        base = idx * 4
        for k in range(4):
            assign.append((base + k, cells[k]))
        parts.append('羽毛球%s 场 %s-%s' % (c, row['begin'], row['end']))
    return assign, ' + '.join(parts)


def plan_job_start(assign, desc, plan, expected_epoch):
    with LOCK:
        grid = STATE['grid']
        accounts = list(STATE['accounts'])
    needed = len(assign)
    if len(accounts) < needed:
        return False, '需要 %d 个账号（当前 %d 个），请在账号管理中补齐' % (needed, len(accounts))
    gap = int(plan.get('gap', 30))
    start_hm = plan.get('start_time', '07:01')
    allow_other = bool(plan.get('allow_other', False))
    with LOCK:
        if STATE['login']['running'] or STATE['job']['state'] in ('waiting', 'running'):
            return False, '正在登录或执行任务'
        if accounts != STATE['accounts'] or grid is not STATE['grid'] or grid.get('fetched_epoch') != expected_epoch:
            return False, '账号或场地已变化，请刷新场地'
        if STATE['health']['blocked']:
            return False, '任务记录异常，请检查本机存储及学校订单'
        if plan is not STATE['plan'] or not plan['enabled']:
            return False, '原计划已变更'
        return queue_job(assign, accounts, None, None, desc, gap, start_hm, allow_other, plan)


def sched_step():
    with LOCK:
        if STATE['health']['blocked']:
            return
        plan = STATE.get('plan')
        phase = STATE['sched'].get('phase', '')
        job_state = STATE['job']['state']
    # 已启动任务：等待结束
    if phase == 'running':
        if job_state == 'done':
            message = STATE['job'].get('summary') or '任务已停止，未提交'
            with LOCK:
                STATE['sched']['state'] = 'done'
                STATE['sched']['phase'] = 'done'
            sched_log('预约任务结束：' + message)
        else:
            with LOCK:
                STATE['sched']['state'] = 'running'
        return
    if phase in ('done', 'failed', 'expired'):
        return
    if not plan or not plan.get('enabled'):
        with LOCK:
            if STATE['sched']['state'] not in ('done', 'failed', 'expired'):
                STATE['sched']['state'] = 'off'
        return
    now_srv = time.time() + STATE['offset']
    dt = datetime.fromtimestamp(now_srv)
    today = dt.strftime('%Y-%m-%d')
    plan_date = plan.get('date') or ''
    if plan_date and today > plan_date:
        with LOCK:
            plan['enabled'] = False
            STATE['sched']['state'] = 'expired'
            STATE['sched']['phase'] = 'expired'
        save_plan_file(plan)
        sched_log('计划日期 %s 已过，标记为过期' % plan_date)
        return
    if plan_date and today < plan_date:
        with LOCK:
            STATE['sched']['state'] = 'armed'
        return
    hhmmss = dt.strftime('%H:%M:%S')
    if hhmmss < '06:20:00':
        with LOCK:
            STATE['sched']['state'] = 'armed'
        return
    if hhmmss > '07:10:00':
        with LOCK:
            plan['enabled'] = False
            STATE['sched']['state'] = 'expired'
            STATE['sched']['phase'] = 'expired'
        save_plan_file(plan)
        sched_log('已过 07:10，今天无法自动执行，计划标记过期')
        return
    targets = plan_targets(plan)
    needed_accts = 4 if len(targets) == 1 else 8
    # 每个计划日重新核验，不能沿用前一晚的登录标记。
    with LOCK:
        if job_state in ('waiting', 'running'):
            return
        if STATE['login']['running']:
            STATE['sched']['state'] = 'logging_in'
            return
        checked_at = max(STATE['checked_at'], STATE.get('checked_at_4', 0.0)) if needed_accts <= 4 else STATE['checked_at']
        last_attempt = STATE['sched'].get('last_attempt', 0)
    if hhmmss < '06:50:00':
        with LOCK:
            last_net = STATE['sched'].get('net_checked', 0)
        if now_srv - last_net >= 60:
            ready = ensure_campus_ready()[0]
            with LOCK:
                STATE['sched'].update(net_checked=now_srv, state='armed' if ready else 'waiting_net')
        return
    # 放号前再检查一次，避免在 07:00 的查询窗口内集中校验。
    minute = 58 if hhmmss >= '06:58:00' else 50
    check_from = dt.replace(hour=6, minute=minute, second=0, microsecond=0).timestamp()
    if checked_at < check_from or not 0 <= now_srv - checked_at < 600:
        if 0 <= now_srv - last_attempt < 60:
            with LOCK:
                STATE['sched']['state'] = 'waiting_login'
            return
        if not ensure_campus_ready()[0]:
            with LOCK:
                STATE['sched']['state'] = 'waiting_net'
            return
        if start_login_thread(validate=True):
            with LOCK:
                STATE['sched'].update(state='logging_in', last_attempt=now_srv)
            sched_log('核验预约账号会话，只对缺失或失效的会话重新登录')
        return
    if hhmmss < '07:00:02':
        with LOCK:
            STATE['sched']['state'] = 'armed'
        return
    net_ok, net_msg = ensure_campus_ready()
    if not net_ok:
        with LOCK:
            STATE['sched']['state'] = 'waiting_net'
            warn = not STATE['sched'].get('net_warned')
            STATE['sched']['net_warned'] = True
        if warn:
            sched_log('校园网暂不可用（%s），重试中…' % net_msg)
        return
    with LOCK:
        STATE['sched']['net_warned'] = False
    ok, msg = grid_refresh()
    if not ok:
        with LOCK:
            STATE['sched']['state'] = 'waiting_grid'
        if STATE['sched'].get('phase') != 'waiting_grid':
            with LOCK:
                STATE['sched']['phase'] = 'waiting_grid'
            sched_log('等待放号/场地数据: %s' % msg)
        return
    with LOCK:
        grid = STATE['grid']
    if plan_is_consecutive_pair(targets):
        court, si = _plan_candidates(plan, grid)
        if court is None:
            if hhmmss < '07:00:55':
                with LOCK:
                    STATE['sched']['state'] = 'waiting_grid'
                return
            with LOCK:
                plan['enabled'] = False
                STATE['sched']['state'] = 'failed'
                STATE['sched']['phase'] = 'failed'
            save_plan_file(plan)
            sched_log('没有满足「同一场地连续两小时各 4 格」的候选，计划失败')
            return
        rows = grid['rows']
        desc = '羽毛球%s 场 %s-%s + %s-%s' % (court, rows[si]['begin'], rows[si]['end'],
                                             rows[si + 1]['begin'], rows[si + 1]['end'])
        ok, msg = job_start(court, si, int(plan.get('gap', 30)), plan.get('start_time', '07:01'),
                            bool(plan.get('allow_other', False)), plan=plan, expected_epoch=grid.get('fetched_epoch'))
    else:
        assign, desc = _plan_flexible_assign(plan, grid)
        if not assign:
            if hhmmss < '07:00:55':
                with LOCK:
                    STATE['sched']['state'] = 'waiting_grid'
                return
            with LOCK:
                plan['enabled'] = False
                STATE['sched']['state'] = 'failed'
                STATE['sched']['phase'] = 'failed'
            save_plan_file(plan)
            sched_log('没有满足所选时段各 4 格的候选场地，计划失败')
            return
        ok, msg = plan_job_start(assign, desc, plan, grid.get('fetched_epoch'))
    if not ok:
        with LOCK:
            plan['enabled'] = False
            STATE['sched']['state'] = 'failed'
            STATE['sched']['phase'] = 'failed'
        save_plan_file(plan)
        sched_log('自动启动预约失败: %s' % msg)
        return
    with LOCK:
        STATE['sched']['phase'] = 'running'
        STATE['sched']['state'] = 'running'
        plan['enabled'] = False
    save_plan_file(plan)
    sched_log('已自动选定并启动：%s，%s 开始提交（间隔 %s 秒）' % (
        desc, plan.get('start_time', '07:01'), plan.get('gap', 30)))


def scheduler_loop():
    while True:
        try:
            STATE['health']['heartbeat'] = time.monotonic()
            sched_step()
        except Exception as e:
            sched_log('调度异常: %r' % e)
        time.sleep(2)


# ---------------- 凭证 ----------------
def cookie_for(acct):
    with LOCK:
        for i, a in enumerate(STATE['accounts']):
            if a['user'] == acct and i < len(STATE['cookies']) and STATE['cookies'][i]:
                return STATE['cookies'][i]
    return None


def fetch_ewm_path(oid, ck):
    try:
        body, _ = api_get('/Field/GetYPEWM?OID=%s' % urllib.parse.quote(oid), ck)
        j = json.loads(body)
        return j.get('ewm') or None
    except Exception:
        return None


def fetch_voucher(oid, acct):
    ck = cookie_for(acct)
    if not ck:
        return None, '没有可用登录状态'
    try:
        body, _ = api_get('/Field/GetFieldPayInfo?OID=%s' % urllib.parse.quote(oid), ck)
        arr = json.loads(body)
    except Exception as e:
        return None, '获取订单详情失败: %r' % e
    if not isinstance(arr, list) or not arr:
        return None, '未找到订单'
    d = next((row for row in arr if isinstance(row, dict) and str(row.get('OID')) == str(oid)), None)
    if not d:
        return None, '未找到匹配的订单'
    ewm = fetch_ewm_path(oid, ck)
    q = urllib.parse.urlencode({'oid': oid, 'acct': acct})
    return {
        'OID': d.get('OID'), 'BillNo': d.get('BillNo'), 'PayStatus': d.get('PayStatus'),
        'PayStatusText': PAY_STATUS_TEXT.get(str(d.get('PayStatus')), str(d.get('PayStatus'))),
        'PayTime': d.get('PayTime'), 'VenueName': d.get('VenueName'),
        'MemberName': d.get('MemberName'), 'MemberNo': d.get('MemberNo'),
        'Price': d.get('Price'), 'FinalPrice': d.get('FinalPrice'),
        'FieldName': d.get('FieldName'), 'OrderDate': d.get('OrderDate'),
        'weekname': d.get('weekname'), 'BeginTime': d.get('BeginTime'), 'EndTime': d.get('EndTime'),
        'DetailPrice': d.get('DetailPrice'), 'DetailFinalPrice': d.get('DetailFinalPrice'),
        'OrderState': d.get('OrderState'),
        'ewm_url': ('/api/ewm?' + q) if ewm else None,
    }, ''


# ---------------- HTTP 服务 ----------------
_CHECK_LOCK = threading.Lock()
_CHECK_CACHE = {}


def order_status(cookie, day):
    if not cookie:
        return 'offline'
    try:
        orders = recovery.read_orders(cookie, api_get, strict=True)
        if orders is None:
            return 'unknown'
        codes = {str(d.get('PayStatus')) for d in recovery.day_details(orders, cookie, day, api_get)}
    except Exception:
        return 'unknown'
    if codes & {'1', '5'}:
        return 'confirmed'
    if '0' in codes:
        return 'pending'
    return 'available' if codes <= {'2', '3', '4', '101'} else 'unknown'


def availability(force=False):
    # Never do network I/O under the application lock or from /api/state.
    with _CHECK_LOCK:
        with LOCK:
            day = time.strftime('%Y-%m-%d')
            roster = recovery.roster(STATE['accounts'])
            cookies = tuple(STATE['cookies'][:8])
            key = (day, roster, cookies, STATE.get('order_revision', 0))
            if STATE['login']['running'] or STATE['job']['state'] in ('running','waiting'):
                return {'ok': False}
            cached = _CHECK_CACHE.get('result')
            if (not force and cached and _CHECK_CACHE.get('key') == key
                    and 0 <= time.time() - cached['checked_at'] < 300):
                return cached
        statuses = []
        for cookie in cookies:
            with LOCK:
                if STATE['login']['running'] or STATE['job']['state'] in ('running','waiting'):
                    return {'ok': False}
            statuses.append(order_status(cookie, day))
        with LOCK:
            if key != (time.strftime('%Y-%m-%d'), recovery.roster(STATE['accounts']),
                       tuple(STATE['cookies'][:8]), STATE.get('order_revision', 0)):
                return {'ok': False}
            result = dict(ok=True, statuses=statuses, checked_at=time.time())
            _CHECK_CACHE.update(key=key, result=result)
            return result


_VOUCHER_CACHE = {'ts': 0.0, 'data': None}


def fetch_today_vouchers(force=False):
    """汇总所有账号今天的预约凭证（含验票二维码链接）。带 20 秒缓存，force=True 强制刷新。"""
    if (not force and _VOUCHER_CACHE.get('day') == time.strftime('%Y-%m-%d') and _VOUCHER_CACHE['data'] is not None and
            time.time() - _VOUCHER_CACHE['ts'] < 20):
        return _VOUCHER_CACHE['data']
    with LOCK:
        accounts = list(STATE['accounts'])
        cookies = list(STATE['cookies'])
    today = time.strftime('%Y-%m-%d')
    out = []
    for i, a in enumerate(accounts):
        ck = cookies[i] if i < len(cookies) else None
        if not ck:
            continue
        try:
            body, _ = api_get('/Field/GetFieldOrder?PageNum=1&PageSize=8&Condition=', ck)
            dt = json.loads(body).get('datatable') or []
        except Exception:
            continue
        for row in dt:
            if recovery.normalize_day(row.get('OrderDate') or row.get('PayTime')) != today:
                continue
            if str(row.get('PayStatus')) not in ('1', '5'):
                continue
            oid = row.get('OID')
            if not oid:
                continue
            v, err = fetch_voucher(oid, a['user'])
            if not v or str(v.get('PayStatus')) not in ('1', '5') or str(v.get('OID')) != str(oid):
                continue
            if recovery.normalize_day(v.get('OrderDate')) != today:
                continue
            v['acct_index'] = i + 1
            v['acct'] = a['user']
            out.append(v)
    out.sort(key=lambda v: (str(v.get('PayTime') or ''), v.get('acct_index', 0)))
    archive('vouchers', out)
    _VOUCHER_CACHE['day'] = today
    _VOUCHER_CACHE['ts'] = time.time()
    _VOUCHER_CACHE['data'] = out
    return out


def health_snapshot():
    with LOCK:
        health = STATE['health']
        age = max(0, time.monotonic() - health['heartbeat'])
        record = STATE['_record']
        parent = os.environ.get('COURT_RESTARTS')
        return {'service': 'court-web', 'pid': os.getpid(), 'ok': age < 150,
                'generation': os.environ.get('COURT_GENERATION'),
                'heartbeat_age': round(age), 'started': health['start'],
                'supervised': parent is not None and (os.name != 'posix' or os.getppid() != 1),
                'restarts': int(parent or 0), 'boot': web_guard.BOOT_FILE.is_file(),
                'network': health['network'], 'net_time': health['net_time'],
                'net_reason': health.get('net_reason'),
                'sync': health['sync'], 'verified': STATE['checked_at'],
                'notice': health['notice'], 'blocked': health['blocked'],
                'saved': record.get('saved') if record else None,
                'resuming': bool(STATE['job'].get('recovering'))}


def monitor_network():
    while True:
        hour = datetime.now().hour
        with LOCK:
            cn = STATE.get('campus_net') or {}
            cfg = cn.get('cfg') or {}
            night_auto = bool(cfg.get('auto_login') and cfg.get('user') and cfg.get('pw'))
        if hour >= 6:
            ensure_campus_ready(allow_auto_login=True)
            time.sleep(60 if hour in (5, 6, 7) else 300)
        elif night_auto:
            ensure_campus_ready(allow_auto_login=True)
            time.sleep(600)
        else:
            with LOCK:
                STATE['health'].update(network=None, net_time=None, net_reason=None)
            time.sleep(60 if hour == 5 else 300)


def recover_job(record, accounts):
    job_log('服务恢复，先核对已有订单')
    while recovery.can_resume(record, accounts, time.time() + STATE['offset']):
        if ensure_campus_ready()[0]:
            login_thread(validate=True)
            if STATE['checked_at']:
                break
        job_log('等待网络和登录恢复')
        for _ in range(60):
            if STATE['job']['cancel']:
                break
            time.sleep(1)
    cookies = list(STATE['cookies'])
    results = [recovery.unpack(row, accounts) for row in record['rows']]
    pending = record['inflight']
    if pending:
        results.append(recovery.unpack(pending, accounts))
    for row in results:
        if row.get('oid') or row['status'] == 'unknown':
            recovery.reconcile(row, cookies[row['i'] - 1], record['day'], api_get, attempted=True)
    with LOCK:
        if pending:
            record['used'].append(pending['key'])
        record.update(rows=[recovery.pack(r) for r in results], inflight=None)
        STATE['job'].update(results=results, recovering=False)
        persist_job()
    if not recovery.can_resume(record, accounts, time.time() + STATE['offset']):
        finish_job('已停止或超过恢复时限，' + summary(results, len(record['assign'])), results)
        if not STATE['checked_at']:
            start_login_thread()
        return
    job_log('已核对 %d 条进度，剩余账号先查单再决定是否提交' % len(results))
    job_thread(record['assign'], record['gap'], record['start_hm'], accounts,
               record['target']['allow_other'], resume=True)


def restore_job():
    # Restore before accepting requests or starting the normal scheduler.
    record = recovery.read()
    if not record:
        return False
    accounts = list(STATE['accounts'])
    plan = STATE['plan']
    same_plan = bool(plan and record['plan'] and recovery.plan_key(plan) == record['plan'])
    if same_plan and plan.get('enabled'):
        # A crash can occur between committing the job and consuming the plan.
        plan['enabled'] = False
        save_plan_file(plan)
    if recovery.roster(accounts) != record['roster']:
        if not record['finished']:
            STATE['health']['notice'] = '账号或顺序变化，已停止旧任务，请核对学校订单'
        return False
    if record['finished'] and record['day'] != time.strftime('%Y-%m-%d'):
        return False
    STATE['_record'] = record
    STATE['job'] = dict(state='done', logs=[], results=[recovery.unpack(row, accounts)
                         for row in record['rows']], target=record['target'], start_ts=None,
                        cancel=record['cancelled'], summary=record['summary'])
    if same_plan:
        STATE['sched'].update(state='done', phase='done')
    if record['finished']:
        job_log('已载入本日最近一次任务，' + record['summary'])
        return False
    if record.get('single') or record.get('combo'):
        # An interrupted manual action never authorizes another submission or payment.
        rows = STATE['job']['results']
        if record['inflight']:
            rows.append(recovery.unpack(record['inflight'], accounts))
        finish_job('自由选场任务已中断，未重新提交，请核验订单，' + summary(rows, len(record['assign'])), rows)
        return False
    if same_plan:
        STATE['sched'].update(state='running', phase='running')
    STATE['job'].update(state='waiting', recovering=True)
    threading.Thread(target=run_guarded, args=(recover_job, record, accounts), daemon=True).start()
    return True


def state_snapshot():
    with LOCK:
        now = time.time()
        accounts = []
        for i, a in enumerate(STATE['accounts']):
            accounts.append({'user': a['user'],
                             'logged': bool(STATE['logged'][i]) if i < len(STATE['logged']) else False})
        cn = STATE.get('campus_net') or {}
        campus_pub = campus_login.public_config(cn.get('cfg'))
        campus_pub.update(running=bool(cn.get('running')), last_ok=cn.get('last_ok'),
                          last_msg=cn.get('last_msg', ''), auth_blocked=bool(cn.get('auth_blocked')),
                          logs=list(cn.get('logs', [])))
        return {
            'health': health_snapshot(),
            'campus_net': campus_pub,
            'history_rev': HISTORY_REV, 'history_error': HISTORY_ERROR,
            'local_epoch': now,
            'server_epoch': now + STATE['offset'],
            'offset': STATE['offset'],
            'accounts': accounts,
            'login': {'running': STATE['login']['running'], 'logs': list(STATE['login']['logs'])},
            'grid': STATE['grid'], 'grid_invalid': STATE.get('grid_invalid', False),
            'job': json.loads(json.dumps(STATE['job'], ensure_ascii=False)),
            'order_revision': STATE.get('order_revision', 0),
            'job_day': (STATE['_record'] or {}).get('day'),
            'plan': json.loads(json.dumps(STATE.get('plan'), ensure_ascii=False)),
            'sched': {'state': STATE['sched'].get('state', 'off'),
                      'logs': list(STATE['sched'].get('logs', []))},
            'field_type_no': FIELD_TYPE_NO,
            'campus_label': campus_label(),
            'campus_options': [{'value': v, 'label': l} for v, l in CAMPUS_OPTIONS],
            'venue_no': VENUE_NO,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get('Content-Length') or 0)
            return json.loads(self.rfile.read(n).decode('utf-8')) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/' or path == '/index.html':
            try:
                with open(UI_FILE, encoding='utf-8') as f:
                    html = f.read()
                self._send(200, html, 'text/html; charset=utf-8')
            except Exception as e:
                self._send(500, 'ui.html 读取失败: %r' % e, 'text/plain; charset=utf-8')
        elif path == '/api/history':
            day = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('day', [''])[0]
            with LOCK:
                accounts = list(STATE['accounts'])
            try:
                data = HISTORY.view(day, accounts)
            except ValueError:
                self._json({'ok': False, 'msg': '日期无效'}, 400)
            except Exception:
                self._json({'ok': False, 'msg': '本机历史暂不可用，请检查存储空间和 SQLite'}, 503)
            else:
                self._json({'ok': True, **data})
        elif path == '/api/health':
            self._json(health_snapshot())
        elif path == '/api/state':
            self._json(state_snapshot())
        elif path == '/api/netcheck':
            ok, msg = campus_ready()
            self._json({'ok': ok, 'msg': msg})
        elif path == '/api/availability':
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            self._json(availability(force=qs.get('force') == ['1']))
        elif path == '/api/vouchers_today':
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            force = (qs.get('force') or ['0'])[0] == '1'
            try:
                data = fetch_today_vouchers(force=force)
                self._json({'ok': True, 'vouchers': data})
            except Exception as e:
                self._json({'ok': False, 'msg': repr(e), 'vouchers': []})
        elif path == '/api/voucher':
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            oid = (qs.get('oid') or [''])[0]
            acct = (qs.get('acct') or [''])[0]
            v, err = fetch_voucher(oid, acct)
            if v:
                self._json({'ok': True, 'voucher': v})
            else:
                self._json({'ok': False, 'msg': err})
        elif path == '/api/ewm':
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            oid = (qs.get('oid') or [''])[0]
            acct = (qs.get('acct') or [''])[0]
            ck = cookie_for(acct)
            ewm = fetch_ewm_path(oid, ck) if ck else None
            if not ewm:
                self._send(404, 'no ewm', 'text/plain; charset=utf-8')
                return
            full = urllib.parse.urljoin(BASE + '/Views/User/', ewm)
            try:
                r = urllib.request.urlopen(urllib.request.Request(full, headers={'User-Agent': UA}), timeout=15)
                data = r.read()
                img_ctype = r.headers.get('Content-Type') or 'image/bmp'
                self._send(200, data, img_ctype)
            except Exception as e:
                self._send(502, 'ewm fetch failed: %r' % e, 'text/plain; charset=utf-8')
        else:
            self._send(404, 'not found', 'text/plain; charset=utf-8')

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._body()
        if path == '/api/accounts':
            try:
                with LOCK:
                    if STATE['login']['running'] or STATE['job']['state'] in ('waiting', 'running'):
                        raise ValueError('请等待登录或预约任务结束后再保存账号')
                    rows = body.get('accounts') if isinstance(body, dict) else None
                    accs = merge_accounts(rows, STATE['accounts'])
                    save_accounts(accs)
                    load_accounts_to_state()
                    start_login_thread()
            except ValueError as e:
                self._json({'ok': False, 'msg': str(e)})
                return
            except OSError:
                self._json({'ok': False, 'msg': '账号文件保存失败，请检查存储权限和空间'})
                return
            self._json({'ok': True, 'msg': '已保存，正在重新登录 %d 个账号' % len(accs)})
        elif path == '/api/login':
            started = start_login_thread()
            self._json({'ok': True, 'msg': '已开始登录' if started else '正在登录中...'})
        elif path == '/api/campus-net/config':
            try:
                with LOCK:
                    cn = STATE.setdefault('campus_net', {'cfg': campus_login.default_config(), 'running': False,
                                                         'last_attempt': 0.0, 'last_ok': None, 'last_msg': '',
                                                         'auth_blocked': False, 'logs': []})
                    merged = campus_login.merge_config(body, cn.get('cfg'))
                    campus_login.save_config(merged, CAMPUS_NET_FILE)
                    cn['cfg'] = merged
                    cn['auth_blocked'] = False
            except ValueError as e:
                self._json({'ok': False, 'msg': str(e)})
                return
            except OSError:
                self._json({'ok': False, 'msg': '校园网配置文件保存失败，请检查存储权限和空间'})
                return
            campus_net_log('已保存校园网认证配置（自动认证：%s）' % ('开启' if merged['auto_login'] else '关闭'))
            self._json({'ok': True, 'msg': '校园网配置已保存', 'config': campus_login.public_config(merged)})
        elif path == '/api/campus-net/login':
            force = bool(body.get('force', False)) if isinstance(body, dict) else False
            self._json(try_campus_login(manual=True, force=force))
        elif path == '/api/campus-net/probe':
            with LOCK:
                cfg = dict((STATE.get('campus_net') or {}).get('cfg') or campus_login.default_config())
            try:
                report = campus_login.probe_portal(cfg)
                self._json({'ok': True, 'probe': report})
            except Exception as e:
                self._json({'ok': False, 'msg': '探测失败（%s）' % type(e).__name__})
        elif path == '/api/campus':
            ok, msg = switch_campus(body.get('field_type_no') if isinstance(body, dict) else '')
            self._json({'ok': ok, 'msg': msg, 'field_type_no': FIELD_TYPE_NO,
                        'campus_label': campus_label()})
        elif path == '/api/grid':
            ok, msg = grid_refresh()
            self._json({'ok': ok, 'msg': msg})
        elif path == '/api/book-combo':
            ok, msg = combo_start(body)
            self._json({'ok': ok, 'msg': msg})
        elif path == '/api/book-single':
            ok, msg = single_start(body)
            self._json({'ok': ok, 'msg': msg})
        elif path == '/api/book':
            court = str(body.get('court', '')).zfill(2)
            try:
                start_idx = int(body.get('start', -1))
                gap = max(1, int(body.get('gap', 30)))
            except Exception:
                self._json({'ok': False, 'msg': '参数错误'})
                return
            start_hm = str(body.get('start_time', '07:01')).strip() or '07:01'
            allow_other = bool(body.get('allow_other', False))
            ok, msg = job_start(court, start_idx, gap, start_hm, allow_other,
                                expected_epoch=body.get('fetched_epoch') or -1)
            self._json({'ok': ok, 'msg': msg})
        elif path == '/api/verify':
            with LOCK:
                job = STATE['job']
                if (job['state'] != 'done' or STATE['login']['running']
                        or not any(recovery.can_verify(row) for row in job['results'])):
                    self._json({'ok': False, 'msg': '当前没有可核验的已完成任务'})
                    return
                job.update(state='running', verifying=True)
            threading.Thread(target=run_guarded, args=(verify_results,), daemon=True).start()
            self._json({'ok': True})
        elif path == '/api/cancel':
            with LOCK:
                if STATE['job']['state'] in ('waiting', 'running') and not STATE['job'].get('verifying'):
                    STATE['job']['cancel'] = True
                    if STATE['_record']:
                        STATE['_record']['cancelled'] = True
                        try:
                            persist_job()
                        except OSError:
                            self._json({'ok': False, 'msg': '当前任务已停止，取消状态写入失败，请勿重启'})
                            return
            self._json({'ok': True})
        elif path == '/api/plan':
            try:
                enabled = bool(body.get('enabled', False))
                date = str(body.get('date', '')).strip()
                alt_court = bool(body.get('alt_court', False))
                alt_slot = bool(body.get('alt_slot', False))
                gap = max(1, int(body.get('gap', 30)))
                start_time = str(body.get('start_time', '07:01')).strip() or '07:01'
                allow_other = bool(body.get('allow_other', False))
            except Exception:
                self._json({'ok': False, 'msg': '参数错误'})
                return
            if not re.match(r'^\d{4}-\d{2}-\d{2}$', date):
                self._json({'ok': False, 'msg': '日期格式应为 YYYY-MM-DD'})
                return
            all_courts = ['%02d' % i for i in range(1, 10)]
            raw_targets = body.get('targets')
            targets = []
            if isinstance(raw_targets, list):
                if not (1 <= len(raw_targets) <= 2):
                    self._json({'ok': False, 'msg': '请选择 1 个或 2 个时段格子'})
                    return
                seen_t = set()
                for item in raw_targets:
                    if not isinstance(item, dict):
                        self._json({'ok': False, 'msg': '目标参数格式错误'})
                        return
                    try:
                        tc = str(item.get('court', '')).strip().zfill(2)
                        ts = int(item.get('slot', -1))
                    except Exception:
                        self._json({'ok': False, 'msg': '目标场地或时段格式错误'})
                        return
                    if tc not in all_courts or not (0 <= ts <= 12):
                        self._json({'ok': False, 'msg': '场地编号或时段无效'})
                        return
                    if (tc, ts) in seen_t:
                        self._json({'ok': False, 'msg': '不能重复选择同一个场地和时段'})
                        return
                    seen_t.add((tc, ts))
                    targets.append({'court': tc, 'slot': ts})
                targets.sort(key=lambda x: (x['slot'], x['court']))
                court = targets[0]['court']
                slot = targets[0]['slot']
            else:
                try:
                    court = str(body.get('court', '')).strip().zfill(2)
                    slot = int(body.get('slot', -1))
                except Exception:
                    self._json({'ok': False, 'msg': '参数错误'})
                    return
                if court not in all_courts:
                    self._json({'ok': False, 'msg': '场地编号无效'})
                    return
                if not (0 <= slot <= 11):
                    self._json({'ok': False, 'msg': '开始时段无效（需要留出下一个小时）'})
                    return
                targets = [{'court': court, 'slot': slot}, {'court': court, 'slot': slot + 1}]
            courts = [court] + ([c for c in all_courts if c != court] if alt_court else [])
            max_slot_range = 12 if plan_is_consecutive_pair(targets) else 13
            others = sorted([i for i in range(max_slot_range) if i != slot], key=lambda i: (abs(i - slot), i))
            slots = [slot] + (others if alt_slot else [])
            plan = {'enabled': enabled, 'date': date, 'court': court, 'slot': slot, 'targets': targets,
                    'courts': courts, 'slots': slots, 'alt_court': alt_court, 'alt_slot': alt_slot,
                    'gap': gap, 'start_time': start_time, 'allow_other': allow_other}
            with LOCK:
                if STATE['job']['state'] in ('waiting', 'running'):
                    self._json({'ok': False, 'msg': '当前有预约任务进行中，稍后再保存计划'})
                    return
                plan['revision'] = time.time_ns()
                if not save_plan_file(plan):
                    self._json({'ok': False, 'msg': '计划未写入，请检查存储空间'})
                    return
                STATE['plan'] = plan
                STATE['sched'] = {'state': 'armed' if enabled else 'off', 'logs': [], 'phase': ''}
            self._json({'ok': True, 'msg': '计划已保存' + ('（待执行）' if enabled else '（未启用）'), 'plan': plan})
        else:
            self._send(404, 'not found', 'text/plain; charset=utf-8')


def open_browser_later():
    time.sleep(1.2)
    url = 'http://127.0.0.1:%d/' % PORT
    if os.environ.get('PREFIX', '').startswith('/data/data/com.termux/'):
        try:
            import subprocess
            subprocess.Popen(['termux-open', url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        except Exception:
            pass
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception:
        pass


def main():
    if '--install-boot' in sys.argv:
        web_guard.install_boot(__file__)
        return
    if '--worker' not in sys.argv:
        web_guard.setup_if_requested(__file__)
        web_guard.supervise(os.path.abspath(__file__), PORT, open_browser_later, '--boot' in sys.argv)
        return
    try:
        srv = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        raise SystemExit(98)
    global HISTORY, HISTORY_ERROR
    try:
        HISTORY = court_history.History()
    except Exception:
        HISTORY_ERROR = True
    load_accounts_to_state()
    load_campus_config_to_state()
    load_campus_choice()
    load_plan()
    print('cgyy 羽毛球预约 GUI: http://127.0.0.1:%d/' % PORT, flush=True)
    try:
        resuming = restore_job()
    except Exception:
        storage_error()
        resuming = False
    if STATE['accounts'] and not resuming:
        start_login_thread()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    threading.Thread(target=monitor_network, daemon=True).start()
    if '--no-browser' not in sys.argv:
        threading.Thread(target=open_browser_later, daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\nbye')


if __name__ == '__main__':
    main()
