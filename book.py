#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cgyy 体育场馆预约助手（科学羽毛球，同一片场连续 2 小时，每账号 1 个 1/4 格）
用法（在校园网环境下运行，支持 Windows / macOS / Linux / Android Termux）:
    python book.py            # 正常模式：刷新 8 账号 Cookie -> 等 7:00 -> 选场 -> 7:01 起每 30s 依次提交
    python book.py --dry      # 演练：只展示选场和提交内容，不真正提交
    python book.py --dry 5 2  # 演练并自动选择：场地 05，从第 2 个时段开始
依赖：仅 Python 标准库。首次使用请先参考 accounts.example.txt 创建同目录 accounts.txt。
"""
import diagnostics
import recovery
from booking_core import (PAY_STATUS_TEXT, LABELS, apply_order_detail, attempt,
                          check_session, slot_key, summary, consecutive_hours)

import base64
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, time as dtime
from email.utils import parsedate_to_datetime

# ---------------- 配置 ----------------
BASE = 'http://cgyy.zzuli.edu.cn'
UA = ('Mozilla/5.0 (Linux; Android 14; Mobile) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 '
      'Mobile Safari/537.36')
VENUE_NO = '001'          # 体育馆
FIELD_TYPE_NO = '03'      # 03=科学羽毛球, 13=东风羽毛球
DATEADD = '0'             # 0=今天
ACS_COUNT = 8             # 需要凑满的 1/4 格数（4 个 1/4 × 2 小时）
GAP_SECONDS = 30          # 换账号提交的间隔
ALLOW_OTHER_COURT_FALLBACK = False  # 某格被抢且同场同时段无空位时，是否允许改约其他场地同一时段
START_TIME = dtime(7, 1, 0)   # 开始下单的时间（服务器时间）
GRID_READY_TIME = dtime(7, 0, 2)  # 此后才开始拉取当天场地
DIR = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(DIR, 'accounts.txt')
LOG_DIR = os.path.join(DIR, 'run_logs')

CLOCK_OFFSET = 0.0  # server_epoch - local_epoch


def server_now():
    return time.time() + CLOCK_OFFSET


def bh_timestamp():
    """今天某时刻的本地时间戳（本地日期 + 时分秒）"""
    return lambda t: datetime.combine(datetime.now().date(), t).timestamp()


def new_opener():
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    op.addheaders = [('User-Agent', UA)]
    return op, cj


def cookie_header(cj, host_filter='zzuli'):
    return '; '.join('%s=%s' % (c.name, c.value) for c in cj if host_filter in c.domain)


def parse_accounts(path):
    out = []
    with open(path, encoding='utf-8-sig') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            m = re.search(r'账号\s*\d+\s*[:：]\s*(\S+)\s+密码\s*[:：]\s*(\S+)', line)
            if m:
                out.append((m.group(1), m.group(2)))
            else:
                parts = re.split(r'[,，\t]+', line)
                if len(parts) >= 2:
                    out.append((parts[0].strip(), parts[1].strip()))
    return out


# ---------------- CAS 登录 ----------------
def cas_login(user, pw):
    """登录统一身份认证并进入 cgyy，返回 cgyy cookie 字符串"""
    op, cj = new_opener()
    resp = op.open('http://cgyy.zzuli.edu.cn/User/UserChoose?LoginType=1', timeout=20)
    cas_url = resp.geturl()
    html = resp.read().decode('utf-8', 'replace')
    fm = re.search(r'<form[^>]*id="fm1"[^>]*action="([^"]*)"[^>]*>', html)
    if not fm:
        raise RuntimeError('CAS 登录页异常: no fm1 form')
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
        raise RuntimeError('CAS 登录未成功: %s' % r2.geturl())
    return ck


def refresh_all_cookies(accounts):
    cookies = []
    for i, (u, p) in enumerate(accounts, 1):
        try:
            ck = cas_login(u, p)
            cookies.append(ck)
            print('  [%d/8] %s 登录成功' % (i, u))
        except Exception as e:
            print('  [%d/8] %s 登录失败: %r' % (i, u, e))
            cookies.append(None)
    return cookies


# ---------------- HTTP ----------------
def api_get(path, cookie, timeout=15, *, with_status=False):
    url = path if path.startswith('http') else BASE + path
    req = urllib.request.Request(url, headers={
        'Cookie': cookie, 'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode('utf-8', 'replace')
        return body, r.status if with_status else r.headers.get('Date')


def sync_clock(cookie):
    global CLOCK_OFFSET
    resp = urllib.request.urlopen(urllib.request.Request(
        BASE + '/Field/GetWeek?VenueNo=%s' % VENUE_NO,
        headers={'Cookie': cookie, 'User-Agent': UA, 'X-Requested-With': 'XMLHttpRequest'}), timeout=15)
    dh = resp.headers.get('Date')
    resp.read()
    if dh:
        srv = parsedate_to_datetime(dh).timestamp()
        CLOCK_OFFSET = srv - time.time()
    return CLOCK_OFFSET


# ---------------- 排场数据 ----------------
def avail(it):
    return it.get('FieldState') == '0' and it.get('TimeStatus') == '1'


def court_of(field_name):
    m = re.search(r'(\d+)-(\d+)\s*$', field_name)
    return (m.group(1), int(m.group(2))) if m else (None, None)


def fetch_grid(cookie):
    """返回 (order, slots)：
    order: 按开始时间排序的时段 key 列表，如 ['08:30',...]
    slots: {begin: {'begin','end','tp','fields': {FieldName: item}}}
    """
    slots = {}
    order = []
    for tp in (0, 1, 2):
        body, _ = api_get('/Field/GetVenueStateNew?dateadd=%s&TimePeriod=%d&VenueNo=%s&FieldTypeNo=%s&_=%d'
                          % (DATEADD, tp, VENUE_NO, FIELD_TYPE_NO, int(time.time() * 1000)), cookie)
        try:
            j = json.loads(body)
        except Exception:
            continue
        rd = j.get('resultdata')
        if isinstance(rd, str):
            try:
                arr = json.loads(rd) if rd else []
            except Exception:
                arr = []
        else:
            arr = rd or []
        for it in arr:
            b = it.get('BeginTime')
            if not b:
                continue
            if b not in slots:
                slots[b] = {'begin': b, 'end': it.get('EndTime'), 'tp': tp, 'fields': {}}
                order.append(b)
            slots[b]['fields'][it.get('FieldName')] = it
    def _minute(s):
        try:
            h, m = s.split(':')
            return int(h) * 60 + int(m)
        except Exception:
            return 9999
    order.sort(key=_minute)
    return order, slots


def courts_of(slots):
    cs = set()
    for s in slots.values():
        for fn in s['fields']:
            c, q = court_of(fn)
            if c:
                cs.add(c)
    return sorted(cs)


def free_quarters(slot, court):
    out = []
    for fn, it in slot['fields'].items():
        c, q = court_of(fn)
        if c == court and avail(it):
            out.append((q, fn, it))
    out.sort(key=lambda x: x[0])
    return out


def show_menu(order, slots, courts):
    print('')
    print('=' * 78)
    print('  体育馆 · 科学羽毛球 — 今日可约情况（数字=该场该小时可定的 1/4 格数，0~4）')
    print('=' * 78)
    head = '  #  时段           ' + ''.join('%3s' % c for c in courts)
    print(head)
    for idx, b in enumerate(order, 1):
        row = '%3d  %s-%s  ' % (idx, b, slots[b]['end'])
        for c in courts:
            row += '%3d' % len(free_quarters(slots[b], c))
        print(row)
    print('')


def pick_target(order, slots, courts, auto=None):
    """交互选择场地 + 连续两个时段；返回 (court, i1, i2, assign)
    assign: [(account_idx, field_item), ...] 共 8 项
    """
    while True:
        if auto:
            court, start_idx = auto[0], auto[1]
            try:
                court = '%02d' % int(court)
                i1 = int(start_idx) - 1
            except Exception:
                auto = None
                continue
        else:
            s = input('请输入场地编号（两位数，如 05）: ').strip()
            try:
                court = '%02d' % int(s)
            except Exception:
                print('输入无效')
                continue
            if court not in courts:
                print('没有这个场地，可选：%s' % ' '.join(courts))
                continue
            s = input('请输入开始时段编号（1~%d，抢该时段和下一个时段）: ' % (len(order) - 1)).strip()
            try:
                i1 = int(s) - 1
            except Exception:
                print('输入无效')
                continue
        if not (0 <= i1 < len(order) - 1):
            print('时段编号无效')
            auto = None
            continue
        i2 = i1 + 1
        if not consecutive_hours(slots[order[i1]], slots[order[i2]]):
            print('时段不连续或时长有误，请重新选择。')
            auto = None
            continue
        f1 = free_quarters(slots[order[i1]], court)
        f2 = free_quarters(slots[order[i2]], court)
        if len(f1) < 4 or len(f2) < 4:
            print('❌ 羽毛球%s 场 在 %s-%s / %s-%s 的可用格子不足：第一小时 %d 个、第二小时 %d 个（需要各 4 个）。请重选。'
                  % (court, order[i1], slots[order[i1]]['end'], order[i2], slots[order[i2]]['end'], len(f1), len(f2)))
            auto = None
            continue
        print('')
        print('已选：羽毛球%s 场，%s-%s + %s-%s（各 4 个 1/4 格，共 8 个）'
              % (court, order[i1], slots[order[i1]]['end'], order[i2], slots[order[i2]]['end']))
        assign = []
        for k in range(4):
            assign.append((k, f1[k][2]))       # 账号 1-4 -> 第一小时 -1~-4
        for k in range(4):
            assign.append((4 + k, f2[k][2]))   # 账号 5-8 -> 第二小时 -1~-4
        for ai, it in assign:
            print('  账号%d -> %s  %s-%s' % (ai + 1, it['FieldName'], it['BeginTime'], it['EndTime']))
        if auto:
            return court, i1, i2, assign
        ans = input('确认？(直接回车确认 / 输入 r 重选): ').strip().lower()
        if ans == 'r':
            continue
        return court, i1, i2, assign


# ---------------- 下单 ----------------
def make_query(item):
    payload = [{
        'FieldNo': item['FieldNo'],
        'FieldTypeNo': item['FieldTypeNo'],
        'FieldName': item['FieldName'],
        'BeginTime': item['BeginTime'],
        'Endtime': item['EndTime'],
        'Price': item['FinalPrice'],
    }]
    # 与网页端 jQuery.ajax(GET) 一致：checkdata 为 JSON 字符串
    qs = urllib.parse.urlencode({
        'checkdata': json.dumps(payload, ensure_ascii=False, separators=(',', ':')),
        'dateadd': DATEADD, 'VenueNo': VENUE_NO})
    return '/Field/OrderField?' + qs, payload


def submit_order(cookie, item):
    path, payload = make_query(item)
    body, status = api_get(path, cookie, timeout=15, with_status=True)
    return diagnostics.order_response(body, status), payload


def get_card_no(cookie):
    """取当前账号的会员卡号（0 元支付效期卡），失败返回 None"""
    try:
        body, _ = api_get('/User/GetCardInfo', cookie, timeout=15)
        arr = json.loads(body)
        if isinstance(arr, list) and arr:
            return arr[0].get('CardNo')
    except Exception:
        pass
    try:
        body, _ = api_get('/Field/GetMemberInfo?VenueNo=%s' % VENUE_NO, cookie, timeout=15)
        j = json.loads(body)
        cards = json.loads(j.get('MemberCard') or '[]')
        if cards:
            return cards[0].get('CardNo')
    except Exception:
        pass
    return None


def pay_order(cookie, oid):
    """下单成功（PayStatus=0）后用会员卡（0 元支付）确认，返回 (ok, msg)"""
    cardno = get_card_no(cookie)
    params = {
        'PayNo': '02', 'Money': '0', 'CardMoney': '1', 'Count': '0.00', 'MemberNo': '',
        'CardNo': cardno or '', 'BillType': '100', 'Password': '', 'IsCheckPassword': '0',
        'OID': oid, 'VenueNo': VENUE_NO, 'PayDiscount': '100', 'IsUseMemberType': '1', 'EWMNum': '1',
    }
    msg = ''
    for _ in range(2):
        try:
            body, _ = api_get('/Field/CardPay?' + urllib.parse.urlencode(params), cookie, timeout=15)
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


def fallback_free_cell(cookie, court, slot_begin, allow_other=False, used=()):
    """重新查询当前场地状态，找同场同时段的其他空闲 1/4 格；
    allow_other=True 时若同场没有空位，则退而求其次找其他场地同时段空位（优先相邻场）。"""
    try:
        order, slots = fetch_grid(cookie)
    except Exception:
        return None
    if slot_begin not in slots:
        return None
    try:
        target_c = int(court)
    except Exception:
        target_c = None
    best = None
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


# ---------------- 凭证 ----------------
VOUCHER_DIR = os.path.join(DIR, 'vouchers')


def fetch_voucher(oid, cookie):
    """返回 (detail_dict, ewm_abs_url)。detail 来自 GetFieldPayInfo，ewm 为验票二维码地址。"""
    body, _ = api_get('/Field/GetFieldPayInfo?OID=' + urllib.parse.quote(oid), cookie, timeout=15)
    arr = json.loads(body)
    if not isinstance(arr, list) or not arr:
        return None, None
    d = arr[0]
    ewm_abs = None
    try:
        b2, _ = api_get('/Field/GetYPEWM?OID=' + urllib.parse.quote(oid), cookie, timeout=15)
        j2 = json.loads(b2)
        ewm = j2.get('ewm')
        if ewm:
            ewm_abs = urllib.parse.urljoin(BASE + '/Views/User/', ewm)
    except Exception:
        pass
    return d, ewm_abs


def download_bytes(url, timeout=15):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    return urllib.request.urlopen(req, timeout=timeout).read()


def bmp_to_png(bmp):
    """最小 BMP(24/32 位未压缩) -> PNG 转换，失败返回 None（仅用标准库）"""
    import struct
    import zlib
    try:
        if len(bmp) < 54 or bmp[:2] != b'BM':
            return None
        off = struct.unpack_from('<I', bmp, 10)[0]
        w = struct.unpack_from('<i', bmp, 18)[0]
        h = struct.unpack_from('<i', bmp, 22)[0]
        bpp = struct.unpack_from('<H', bmp, 28)[0]
        comp = struct.unpack_from('<I', bmp, 30)[0]
        if comp != 0 or bpp not in (24, 32) or w <= 0 or h == 0:
            return None
        topdown = h < 0
        h = abs(h)
        step = bpp // 8
        row_size = ((w * bpp + 31) // 32) * 4
        rows = []
        for y in range(h):
            sy = y if topdown else (h - 1 - y)
            base = off + sy * row_size
            row = bmp[base:base + w * step]
            rgb = bytearray(w * 3)
            for x in range(w):
                p = x * step
                rgb[x * 3] = row[p + 2]
                rgb[x * 3 + 1] = row[p + 1]
                rgb[x * 3 + 2] = row[p]
            rows.append(b'\x00' + bytes(rgb))
        raw = b''.join(rows)

        def chunk(tag, data):
            return (struct.pack('>I', len(data)) + tag + data +
                    struct.pack('>I', zlib.crc32(tag + data) & 0xffffffff))

        ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
        return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) +
                chunk(b'IDAT', zlib.compress(raw, 9)) + chunk(b'IEND', b''))
    except Exception:
        return None


def save_qr_from_url(ewm_abs, billno):
    """下载验票二维码，保存为 PNG（失败则保存 BMP），返回文件路径或 None"""
    try:
        data = download_bytes(ewm_abs)
        os.makedirs(VOUCHER_DIR, exist_ok=True)
        safe = re.sub(r'[^0-9A-Za-z_-]', '_', str(billno or 'qr'))[:48]
        bmp_path = os.path.join(VOUCHER_DIR, 'qr_%s.bmp' % safe)
        with open(bmp_path, 'wb') as f:
            f.write(data)
        png = bmp_to_png(data)
        if png:
            png_path = os.path.join(VOUCHER_DIR, 'qr_%s.png' % safe)
            with open(png_path, 'wb') as f:
                f.write(png)
            try:
                os.remove(bmp_path)
            except Exception:
                pass
            return png_path
        return bmp_path
    except Exception:
        return None


# ---------------- 主流程 ----------------
def main():
    args = [a for a in sys.argv[1:]]
    dry = '--dry' in args
    if dry:
        args = [a for a in args if a != '--dry']
    auto = (args[0], args[1]) if dry and len(args) >= 2 else None

    print('==== cgyy 羽毛球预约助手 ====')
    print('模式:', '演练（不提交）' if dry else '正式')
    try:
        accounts = parse_accounts(ACCOUNTS_FILE)
    except FileNotFoundError:
        print('未找到 accounts.txt（%s）' % ACCOUNTS_FILE)
        print('请参考 accounts.example.txt 创建 accounts.txt，或先运行 python gui.py 在网页「账号管理」中添加账号。')
        return
    if len(accounts) < 8:
        print('accounts.txt 账号不足 8 个（读到 %d 个）' % len(accounts))
        return
    accounts = accounts[:8]

    print('1) 刷新 8 个账号 Cookie（CAS 统一身份认证）...')
    cookies = refresh_all_cookies(accounts)
    good = [i for i, c in enumerate(cookies) if c]
    if not good:
        print('所有账号登录失败，请检查是否连接校园网')
        return
    print('   成功 %d / 8' % len(good))

    sync_clock(cookies[good[0]])
    print('   服务器时钟偏移: %+.3f 秒' % CLOCK_OFFSET)

    # 等待 7:00:02 再拉取当天场地（server_now() 已是服务器时间）
    ready_ts = bh_timestamp()(GRID_READY_TIME)
    while not dry and server_now() < ready_ts:
        left = ready_ts - server_now()
        print('   等待放号，%d 秒后刷新场地（服务器时间 %s）...' % (int(left), time.strftime('%H:%M:%S', time.localtime(server_now()))), end='\r')
        time.sleep(min(1.0, max(0.05, left)))
    print('')

    def validate_logins():
        for i, (user, password) in enumerate(accounts):
            cookies[i], message = check_session(api_get, cas_login, user, password, cookies[i])
            print('  账号%d %s' % (i + 1, message))

    if not dry:
        validate_logins()
        checked_at = time.monotonic()
        good = [i for i, ck in enumerate(cookies) if ck]
        if not good:
            print('无法核验登录状态，未提交')
            return

    print('2) 读取当天场地状态...')
    ck0 = cookies[good[0]]
    order, slots = [], {}
    for _ in range(15):
        try:
            order, slots = fetch_grid(ck0)
        except Exception as e:
            print('   读取失败，重试:', repr(e))
        total_free = sum(len(free_quarters(slots[b], c)) for b in order for c in courts_of(slots)) if order else 0
        if order and (total_free > 0 or dry or server_now() >= bh_timestamp()(dtime(7, 0, 55))):
            break
        print('   场地尚未释放（服务器时间 %s），2 秒后重试...' % time.strftime('%H:%M:%S', time.localtime(server_now())))
        time.sleep(2)
    if not order:
        print('未获取到场地数据（可能不是可预约日/不在校园网）')
        return
    courts = courts_of(slots)
    show_menu(order, slots, courts)

    court, i1, i2, assign = pick_target(order, slots, courts, auto=auto)

    # 校验账号 Cookie 是否齐全
    for ai, _ in assign:
        if not cookies[ai]:
            print('⚠️ 账号%d Cookie 无效，将无法提交' % (ai + 1))

    # 等待 7:01:00
    start_ts = bh_timestamp()(START_TIME)
    while not dry and server_now() < start_ts:
        left = start_ts - server_now()
        print('   等待 07:01:00 开始下单，还剩 %.1f 秒（服务器时间 %s）...' % (left, time.strftime('%H:%M:%S', time.localtime(server_now()))), end='\r')
        time.sleep(min(0.5, max(0.05, left)))
    print('')

    if dry:
        print('==== 演练：以下为将提交的内容（未真实提交）====')
        for ai, it in assign:
            path, payload = make_query(it)
            print('账号%d %s' % (ai + 1, accounts[ai][0]))
            print('   ', path[:260])
        return

    if time.monotonic() - checked_at >= 600:
        validate_logins()

    # 顺序提交，每 30 秒换一个账号
    results = []
    used = set()
    last_t = None
    for n, (ai, item) in enumerate(assign):
        if last_t is not None:
            wait = last_t + GAP_SECONDS - time.time()
            while wait > 0:
                print('   距下一个账号还有 %.0f 秒...' % wait, end='\r')
                time.sleep(min(1.0, wait))
                wait = last_t + GAP_SECONDS - time.time()
            print('')
        acct = accounts[ai][0]
        ck = cookies[ai]
        stamp = time.strftime('%H:%M:%S')
        last_t = time.time()
        print('[%s] 账号%d → %s %s' % (stamp, ai + 1, item['FieldName'], item['BeginTime']))

        def fallback(excluded):
            return fallback_free_cell(ck, court, item['BeginTime'], ALLOW_OTHER_COURT_FALLBACK, excluded)

        booking_day = (datetime.now() + timedelta(days=int(DATEADD))).date().isoformat()
        diagnostics_log = []
        row = attempt(ai, acct, ck, item, used, lambda c, it: submit_order(c, it)[0],
                      fallback, pay_order, print, diagnostic=diagnostics_log.append)
        if diagnostics_log:
            row["diagnostics"] = diagnostics_log
        row.update(idx=ai, ts=stamp, day=booking_day)
        results.append(row)

    for r in results:
        if not r['oid'] and recovery.can_verify(r):
            recovery.recheck(r, cookies[r['idx']], r['day'], api_get)
    if any(r['oid'] for r in results):
        print('==== 核验订单及获取凭证 ====')
        for r in results:
            if not r['oid']:
                continue
            try:
                d, ewm_abs = fetch_voucher(r['oid'], cookies[r['idx']])
            except Exception:
                d, ewm_abs = None, None
            apply_order_detail(r, d)
            if r['ok'] and r.get('matched'):
                r['msg'] = recovery.MATCHED
            if not r['ok']:
                continue
            st = str(d.get('PayStatus'))
            try:
                qr = save_qr_from_url(ewm_abs, d.get('BillNo')) if ewm_abs else None
            except Exception:
                qr = None
            r['voucher'] = {'BillNo': d.get('BillNo'), 'PayStatus': st,
                            'PayStatusText': PAY_STATUS_TEXT.get(st, st), 'MemberName': d.get('MemberName'),
                            'MemberNo': d.get('MemberNo'), 'VenueName': d.get('VenueName'),
                            'Price': d.get('Price'), 'FinalPrice': d.get('FinalPrice'),
                            'FieldName': d.get('FieldName'), 'OrderDate': d.get('OrderDate'),
                            'weekname': d.get('weekname'), 'BeginTime': d.get('BeginTime'),
                            'EndTime': d.get('EndTime'), 'qr_file': qr}
            print('---- 账号%d %s · %s ----' % (r.get('i', 0), r['acct'], r['field']))
            print('  订单号: %s' % d.get('BillNo'))
            print('  场馆: %s    预订人: %s    学工号: %s' % (
                d.get('VenueName'), d.get('MemberName'), d.get('MemberNo')))
            print('  订单状态: %s    金额: %s元    实付金额: %s(元/次)' % (
                PAY_STATUS_TEXT.get(st, st), d.get('Price'), d.get('FinalPrice')))
            print('  场地: %s    时间: %s %s %s-%s   金额 %s元 / 实付 %s元' % (
                d.get('FieldName'), d.get('OrderDate'), d.get('weekname'),
                d.get('BeginTime'), d.get('EndTime'), d.get('DetailPrice'), d.get('DetailFinalPrice')))
            if qr:
                print('  验票二维码: %s' % qr)
            else:
                print('  验票二维码: 获取失败（不影响订单）')

    print('==== 核验结果汇总 ====')
    for row in results:
        print('账号%d %s %s-%s %s · %s %s' % (
            row['i'], row['field'], row['begin'], row['end'], LABELS[row['status']], row['msg'],
            'OID=' + row['oid'] if row.get('oid') else ''))
    print(summary(results, len(assign)))
    if __name__ == '__main__':
        try:
            from court_history import History
            History().terminal(assign, results)
        except Exception:
            print('本地历史记录写入失败，请检查存储空间和 SQLite')

    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        fn = os.path.join(LOG_DIR, 'run_%s.json' % time.strftime('%Y%m%d_%H%M%S'))
        with open(fn, 'w', encoding='utf-8') as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
        print('日志:', fn)
    except Exception as e:
        print('日志写入失败:', repr(e))


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n已取消')
