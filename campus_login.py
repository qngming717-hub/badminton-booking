#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""郑州轻工业大学（ZZULI）校园网 Dr.COM / ePortal 自动认证脚本（仅 Python 标准库）。

支持环境：Android Termux（平板）/ Windows / Linux / macOS，无任何第三方依赖。
默认配置面向校内网（zzuli-inside，无运营商后缀），也支持配置联通/移动/电信后缀。

常用命令：
    python campus_login.py setup                  # 交互配置 campus_net.json
    python campus_login.py status                 # 检查 Wi-Fi、网关状态与场馆可达性（只读）
    python campus_login.py probe                  # 探测 10.168.6.10 认证页并识别接口与选项（只读）
    python campus_login.py login                  # 需要认证时自动登录（加 --force 强制提交）
    python campus_login.py logout                 # 注销当前校园网会话
    python campus_login.py daemon --interval 60   # 后台循环检测并掉线自动重登
"""
import argparse
import base64
import getpass
import gzip
import ipaddress
import json
import os
import random
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

try:
    import diagnostics as _diagnostics
except ImportError:
    _diagnostics = None

DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG_FILE = os.path.join(DIR, 'campus_net.json')

VENUE_BASE = 'http://cgyy.zzuli.edu.cn'
PROBE_URLS = (
    VENUE_BASE + '/',
    'http://apm.zzuli.edu.cn/api/v2/mobile/timestamp',
    'http://1.1.1.1/',
)
DEFAULT_PORTAL_HOST = '10.168.6.10'
DEFAULT_PORTAL_PORT = 801
DEFAULT_AC_IP = '10.168.6.9'
DEFAULT_AC_NAME = ''
DEFAULT_ISP = '@inside'  # 实测 10.168.6.10 校内资源（zzuli-inside）页面下拉项为 @inside
DEFAULT_TERM_TYPE = 1  # 1=PC/平板(,0,), 2=手机(,1,)
DEFAULT_LOGIN_MODE = 'auto'
VALID_LOGIN_MODES = ('auto', 'eportal_v2', 'acsetting', 'drcom_legacy')
ISP_PRESETS = (
    ('@inside', '校内资源（zzuli-inside，@inside）'),
    ('', '校园用户（无后缀）'),
    ('@dx', '校园电信（@dx）'),
    ('@lt', '校园联通（@lt）'),
    ('@unicom', '中国联通（@unicom）'),
    ('@cmcc', '中国移动（@cmcc）'),
    ('@telecom', '中国电信（@telecom）'),
)
UA = ('Mozilla/5.0 (Linux; Android 14; Mobile) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 '
      'Mobile Safari/537.36')

PORTAL_PATTERN = re.compile(
    r'eportal|srun_portal|drcom|dr\.com|/portal/|portal\.|a79\.htm|a70\.htm|校园网认证|上网认证|深澜|网络准入认证',
    re.I,
)
AUTH_FATAL_PATTERN = re.compile(
    r'密码错误|用户名.*错误|账号.*不存在|用户不存在|invalid.*password|wrong.*password|'
    r'欠费|余额不足|停机|账户被禁用|账号禁用|不在允许.*时间|终端.*超限|在线数.*上限|'
    r'ldap auth error|userid error|passwd error',
    re.I,
)
ALREADY_ONLINE_PATTERN = re.compile(
    r'Dr\.COMWebLoginID_1\.htm|您已经成功登录|already\s*online',
    re.I,
)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _build_opener():
    op = urllib.request.build_opener(_NoRedirect)
    op.addheaders = [('User-Agent', UA)]
    return op


def _decode_bytes(data):
    if not data:
        return ''
    for enc in ('utf-8', 'gb18030'):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode('utf-8', 'replace')


def is_safe_campus_host(host):
    """Only allow private/campus LAN IPv4 addresses or *.zzuli.edu.cn hosts."""
    if not host or not isinstance(host, str):
        return False
    h = host.strip().lower().rstrip('.')
    if not h or any(ch.isspace() for ch in h):
        return False
    try:
        ip = ipaddress.ip_address(h)
        if ip.version != 4:
            return False
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
            return False
        return ip.is_private or ip in ipaddress.ip_network('100.64.0.0/10')
    except ValueError:
        pass
    return bool(re.fullmatch(r'(?:[a-z0-9-]+\.)*zzuli\.edu\.cn', h))


def default_config():
    return {
        'user': '',
        'pw': '',
        'isp': DEFAULT_ISP,
        'auto_login': False,
        'portal_host': DEFAULT_PORTAL_HOST,
        'portal_port': DEFAULT_PORTAL_PORT,
        'wlan_ac_ip': DEFAULT_AC_IP,
        'wlan_ac_name': DEFAULT_AC_NAME,
        'term_type': DEFAULT_TERM_TYPE,
        'login_mode': DEFAULT_LOGIN_MODE,
    }


def load_config(path=DEFAULT_CONFIG_FILE):
    cfg = default_config()
    if not path or not os.path.isfile(path):
        return cfg
    try:
        with open(path, encoding='utf-8') as f:
            raw = json.load(f)
    except Exception:
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for k in ('user', 'pw', 'isp', 'portal_host', 'wlan_ac_ip', 'wlan_ac_name', 'login_mode'):
        if isinstance(raw.get(k), str):
            cfg[k] = raw[k].strip()
    if isinstance(raw.get('auto_login'), bool):
        cfg['auto_login'] = raw['auto_login']
    if isinstance(raw.get('portal_port'), int) and 1 <= raw['portal_port'] <= 65535:
        cfg['portal_port'] = raw['portal_port']
    if raw.get('term_type') in (1, 2):
        cfg['term_type'] = raw['term_type']
    if cfg['login_mode'] not in VALID_LOGIN_MODES:
        cfg['login_mode'] = DEFAULT_LOGIN_MODE
    if not is_safe_campus_host(cfg['portal_host']):
        cfg['portal_host'] = DEFAULT_PORTAL_HOST
    if cfg['wlan_ac_ip'] and not is_safe_campus_host(cfg['wlan_ac_ip']):
        cfg['wlan_ac_ip'] = DEFAULT_AC_IP
    return cfg


def save_config(cfg, path=DEFAULT_CONFIG_FILE):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix='.campus_net-', dir=directory)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        if os.name == 'posix':
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def merge_config(patch, existing=None):
    """Validate and merge updated campus network config; blank pw preserves existing for same user."""
    if not isinstance(patch, dict):
        raise ValueError('配置格式错误')
    base = dict(default_config(), **(existing or {}))
    user = patch.get('user', base['user'])
    pw_raw = patch.get('pw', '')
    isp = patch.get('isp', base['isp'])
    if not isinstance(user, str) or not isinstance(pw_raw, str) or not isinstance(isp, str):
        raise ValueError('账号、密码和运营商后缀必须为文本')
    user = user.strip()
    pw = pw_raw.strip()
    isp = isp.strip()
    if any(re.search(r'\s', v) for v in (user, pw, isp)):
        raise ValueError('账号、密码和运营商后缀不能包含空白字符')
    if isp and not re.fullmatch(r'@?[A-Za-z0-9._-]{1,32}', isp):
        raise ValueError('运营商后缀格式无效')
    if isp and not isp.startswith('@'):
        isp = '@' + isp

    auto_login = bool(patch.get('auto_login', base['auto_login']))
    portal_host = str(patch.get('portal_host', base['portal_host']) or DEFAULT_PORTAL_HOST).strip()
    if not is_safe_campus_host(portal_host):
        raise ValueError('认证网关地址仅允许校园内网 IP 或 zzuli.edu.cn 域名')
    try:
        portal_port = int(patch.get('portal_port', base['portal_port']))
    except (TypeError, ValueError):
        raise ValueError('认证端口必须为 1~65535 的整数')
    if not 1 <= portal_port <= 65535:
        raise ValueError('认证端口必须为 1~65535 的整数')

    wlan_ac_ip = str(patch.get('wlan_ac_ip', base['wlan_ac_ip']) or '').strip()
    if wlan_ac_ip and not is_safe_campus_host(wlan_ac_ip):
        raise ValueError('AC 网关地址仅允许校园内网 IP')
    wlan_ac_name = str(patch.get('wlan_ac_name', base['wlan_ac_name']) or '').strip()
    if re.search(r'\s', wlan_ac_name):
        raise ValueError('AC 名称不能包含空白字符')

    try:
        term_type = int(patch.get('term_type', base['term_type']))
    except (TypeError, ValueError):
        raise ValueError('终端类型无效')
    if term_type not in (1, 2):
        raise ValueError('终端类型仅支持 1（通用/PC）或 2（移动端）')

    login_mode = str(patch.get('login_mode', base['login_mode']) or DEFAULT_LOGIN_MODE).strip()
    if login_mode not in VALID_LOGIN_MODES:
        raise ValueError('认证模式无效')

    if not user:
        if auto_login:
            raise ValueError('开启自动认证前请先填写校园网账号和密码')
        final_pw = ''
    elif pw:
        final_pw = pw
    elif user == base.get('user') and base.get('pw'):
        final_pw = base['pw']
    else:
        raise ValueError('请填写该校园网账号的密码')

    return {
        'user': user,
        'pw': final_pw,
        'isp': isp,
        'auto_login': auto_login,
        'portal_host': portal_host,
        'portal_port': portal_port,
        'wlan_ac_ip': wlan_ac_ip,
        'wlan_ac_name': wlan_ac_name,
        'term_type': term_type,
        'login_mode': login_mode,
    }


def public_config(cfg):
    """Public snapshot without password."""
    c = dict(default_config(), **(cfg or {}))
    has_pw = bool(c.get('pw'))
    return {
        'configured': bool(c.get('user') and has_pw),
        'has_password': has_pw,
        'user': c.get('user', ''),
        'isp': c.get('isp', ''),
        'auto_login': bool(c.get('auto_login', False)),
        'portal_host': c.get('portal_host', DEFAULT_PORTAL_HOST),
        'portal_port': c.get('portal_port', DEFAULT_PORTAL_PORT),
        'wlan_ac_ip': c.get('wlan_ac_ip', DEFAULT_AC_IP),
        'wlan_ac_name': c.get('wlan_ac_name', ''),
        'term_type': c.get('term_type', DEFAULT_TERM_TYPE),
        'login_mode': c.get('login_mode', DEFAULT_LOGIN_MODE),
    }


def get_local_ip(target_host=DEFAULT_PORTAL_HOST):
    """Detect local IPv4 routed toward the campus portal (works on intranet-only Wi-Fi)."""
    for host in (target_host, DEFAULT_PORTAL_HOST, '10.168.6.9'):
        if not host:
            continue
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.connect((host, 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith('127.') and ip != '0.0.0.0':
                return ip
        except OSError:
            pass
        finally:
            if sock:
                sock.close()
    # Fallback for Android/Linux wlan interface ioctl
    try:
        import fcntl
        import struct
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            for iface in (b'wlan0', b'wlan1'):
                try:
                    raw = fcntl.ioctl(sock, 0x8915, iface.ljust(40, b'\0'))  # SIOCGIFADDR
                    ip = socket.inet_ntoa(struct.unpack('4s', raw[20:24])[0])
                    if ip and not ip.startswith('127.'):
                        return ip
                except OSError:
                    continue
    except (ImportError, OSError):
        pass
    return ''


def _http_raw(url, *, data=None, headers=None, timeout=6):
    req_headers = {'User-Agent': UA}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers)
    op = _build_opener()
    try:
        resp = op.open(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        resp = exc
    with resp:
        status = resp.code
        location = resp.headers.get('Location', '') or ''
        raw = resp.read(131072)
        if (resp.headers.get('Content-Encoding', '').lower() == 'gzip'
                or raw[:2] == b'\x1f\x8b'):
            try:
                raw = gzip.decompress(raw)
            except Exception:
                pass
        body = _decode_bytes(raw)
        return status, location, body


def drcom_key(seed):
    """Dr.COM a41.js util.getkey(ip): XOR of all character codes."""
    if not seed:
        return 0
    ret = 0
    for ch in str(seed):
        ret ^= ord(ch)
    return ret


def drcom_enc(value, key):
    """Dr.COM a41.js util.enc_pwd(passIn, key): hex XOR per char."""
    if value is None or value == '':
        return ''
    s = str(value)
    return ''.join('%02x' % (ord(ch) ^ key) for ch in s)


def load_eportal_config(portal_host, portal_port, wlan_user_ip, wlan_ac_ip, *, encrypt=True, timeout=5):
    """Query Dr.COM ePortal /eportal/portal/page/loadConfig (read-only)."""
    if not is_safe_campus_host(portal_host):
        return None
    params = {
        'callback': 'dr1001',
        'program_index': '',
        'wlan_vlan_id': '0',
        'wlan_user_ip': wlan_user_ip or '',
        'wlan_user_ipv6': '',
        'wlan_user_ssid': '',
        'wlan_user_areaid': '',
        'wlan_ac_ip': wlan_ac_ip or '',
        'wlan_ap_mac': '000000000000',
        'gw_id': '000000000000',
        'jsVersion': '4.X',
    }
    if encrypt and wlan_user_ip:
        key = drcom_key(wlan_user_ip)
        query = {k: drcom_enc(v, key) for k, v in params.items()}
        query['encrypt'] = '1'
    else:
        query = dict(params)
    query['v'] = str(random.randint(1000, 9999))
    query['lang'] = 'zh'
    url = 'http://%s:%d/eportal/portal/page/loadConfig?%s' % (
        portal_host, portal_port, urllib.parse.urlencode(query))
    try:
        status, _, body = _http_raw(url, timeout=timeout)
    except Exception:
        return None
    if status != 200:
        return None
    parsed = _parse_jsonp(body)
    if isinstance(parsed, dict) and str(parsed.get('code')) == '1' and isinstance(parsed.get('data'), dict):
        return parsed['data']
    return None


def _classify_venue(status, location, body):
    if _diagnostics is not None:
        return _diagnostics.classify(VENUE_BASE, status, location, body)
    target = urllib.parse.urlsplit(urllib.parse.urljoin(VENUE_BASE, location))
    if (status in (301, 302, 303, 307, 308)
            and target.netloc == urllib.parse.urlsplit(VENUE_BASE).netloc
            and target.path.lower() == '/views/user/user.html'):
        return True, '校园网与场馆可达'
    if status == 511 or PORTAL_PATTERN.search(location + ' ' + body):
        return False, '校园网需要认证'
    if status >= 500:
        return False, '场馆服务异常（HTTP %d）' % status
    return False, '场馆入口响应异常（HTTP %d），请检查校园网认证' % status


def check_venue_ready(timeout=5):
    """Return (ready, message, portal_redirect_url)."""
    try:
        status, location, body = _http_raw(VENUE_BASE + '/', timeout=timeout)
        ready, message = _classify_venue(status, location, body)
        redirect_url = _extract_portal_url(VENUE_BASE + '/', status, location, body) if not ready else ''
        return ready, message, redirect_url
    except Exception:
        wifi = _diagnostics.wifi_connected() if _diagnostics is not None else None
        if _diagnostics is not None:
            return False, _diagnostics.unreachable(wifi), ''
        return False, '场馆不可达，请检查校园网连接和认证', ''


def _extract_portal_url(base_url, status, location, body):
    candidates = []
    if status in (301, 302, 303, 307, 308) and location:
        candidates.append(urllib.parse.urljoin(base_url, location))
    if body:
        for pat in (
            r'<NextURL>\s*(https?://[^<\s]+)\s*</NextURL>',
            r'(?:location\.href|window\.location(?:\.replace)?)\s*[=(]\s*[\'"](https?://[^\'"]+)[\'"]',
            r'http-equiv=[\'"]?refresh[\'"]?[^>]*url=([^\'">\s]+)',
        ):
            m = re.search(pat, body, re.I)
            if m:
                candidates.append(urllib.parse.urljoin(base_url, m.group(1)))
    for url in candidates:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme in ('http', 'https') and is_safe_campus_host(parts.hostname):
            if parts.netloc != urllib.parse.urlsplit(VENUE_BASE).netloc or PORTAL_PATTERN.search(url):
                return url
    return ''


def _parse_jsonp(text):
    if not text:
        return None
    s = text.strip()
    if s.startswith('{') and s.endswith('}'):
        try:
            return json.loads(s)
        except ValueError:
            return None
    m = re.search(r'[A-Za-z0-9_$.]+\s*\(\s*(\{.*\})\s*\)\s*;?\s*$', s, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except ValueError:
            return None
    return None


def query_drcom_status(portal_host=DEFAULT_PORTAL_HOST, timeout=4):
    """Query Dr.COM /drcom/chkstatus JSONP endpoint (read-only)."""
    if not is_safe_campus_host(portal_host):
        return {'reachable': False, 'online': None, 'ip': '', 'raw_result': None}
    url = 'http://%s/drcom/chkstatus?callback=dr1002&_=%d' % (portal_host, int(time.time() * 1000))
    try:
        status, _, body = _http_raw(url, timeout=timeout)
    except Exception:
        return {'reachable': False, 'online': None, 'ip': '', 'raw_result': None}
    data = _parse_jsonp(body)
    if not isinstance(data, dict):
        return {'reachable': status == 200, 'online': None, 'ip': '', 'raw_result': None}
    res = data.get('result')
    online = str(res) == '1'
    ip = str(data.get('v46ip') or data.get('v4ip') or '').strip()
    return {'reachable': True, 'online': online, 'ip': ip, 'raw_result': res}


def parse_portal_params(url):
    """Extract portal host, port and query params (wlanuserip/wlanacip/wlanacname/mac)."""
    if not url:
        return {}
    parts = urllib.parse.urlsplit(url)
    qs = urllib.parse.parse_qs(parts.query, keep_blank_values=True)
    def pick(*names):
        for name in names:
            for k, vals in qs.items():
                if k.lower() == name.lower() and vals and vals[0]:
                    return vals[0].strip()
        return ''
    out = {'portal_url': url}
    if parts.hostname and is_safe_campus_host(parts.hostname):
        out['portal_host'] = parts.hostname
    if parts.port:
        out['portal_page_port'] = parts.port
    ip = pick('wlanuserip', 'userip', 'ip')
    acip = pick('wlanacip', 'acip', 'nasip')
    acname = pick('wlanacname', 'acname')
    mac = pick('mac', 'wlanusermac')
    if ip:
        out['wlan_user_ip'] = ip
    if acip and is_safe_campus_host(acip):
        out['wlan_ac_ip'] = acip
    if acname:
        out['wlan_ac_name'] = acname
    if mac:
        out['mac'] = mac
    return out


def discover_portal(cfg=None, timeout=5):
    """Discover current campus portal parameters from live redirect + chkstatus + local IP."""
    c = dict(default_config(), **(cfg or {}))
    info = {
        'portal_url': '',
        'portal_host': c['portal_host'],
        'portal_port': c['portal_port'],
        'wlan_user_ip': '',
        'wlan_ac_ip': c['wlan_ac_ip'],
        'wlan_ac_name': c['wlan_ac_name'],
        'mac': '00-00-00-00-00-00',
        'venue_ready': False,
        'venue_msg': '',
        'chkstatus': None,
    }
    ready, msg, venue_redirect = check_venue_ready(timeout=timeout)
    info['venue_ready'] = ready
    info['venue_msg'] = msg

    portal_url = venue_redirect
    if not portal_url:
        for probe in PROBE_URLS[1:]:
            try:
                status, location, body = _http_raw(probe, timeout=min(timeout, 4))
                found = _extract_portal_url(probe, status, location, body)
                if found:
                    portal_url = found
                    break
            except Exception:
                continue

    if portal_url:
        parsed = parse_portal_params(portal_url)
        info.update({k: v for k, v in parsed.items() if v})

    chk = query_drcom_status(info['portal_host'], timeout=min(timeout, 4))
    info['chkstatus'] = chk
    if not info['wlan_user_ip'] and chk.get('ip'):
        info['wlan_user_ip'] = chk['ip']
    if not info['wlan_user_ip']:
        info['wlan_user_ip'] = get_local_ip(info['portal_host'])
    if not info['portal_url']:
        qs = urllib.parse.urlencode({
            'wlanuserip': info['wlan_user_ip'],
            'wlanacname': info['wlan_ac_name'],
            'wlanacip': info['wlan_ac_ip'],
        })
        info['portal_url'] = 'http://%s/a79.htm?%s' % (info['portal_host'], qs)
    return info


def inspect_portal(portal_url, cfg=None, timeout=5):
    """Fetch portal HTML (and small same-origin config JS) to detect Dr.COM variant & ISP options."""
    result = {
        'reachable': False,
        'already_online': False,
        'title': '',
        'detected_modes': [],
        'detected_port': None,
        'page_data_encrypt': None,
        'encryption_type': '0',
        'secret_key': '',
        'program_index': '',
        'page_index': '',
        'page_name': '',
        'login_method': '1',
        'account_prefix': '1',
        'isp_options': [],
        'extracted_vars': {},
    }
    parts = urllib.parse.urlsplit(portal_url or '')
    if parts.scheme not in ('http', 'https') or not is_safe_campus_host(parts.hostname):
        return result
    try:
        status, location, html = _http_raw(portal_url, timeout=timeout)
    except Exception:
        return result
    if status in (301, 302, 303, 307, 308) and location:
        next_url = urllib.parse.urljoin(portal_url, location)
        np = urllib.parse.urlsplit(next_url)
        if np.scheme in ('http', 'https') and is_safe_campus_host(np.hostname):
            try:
                status, _, html = _http_raw(next_url, timeout=timeout)
                portal_url = next_url
            except Exception:
                pass
    if status != 200 or not html:
        return result
    result['reachable'] = True
    tm = re.search(r'<title[^>]*>(.*?)</title>', html, re.I | re.S)
    if tm:
        result['title'] = re.sub(r'\s+', ' ', tm.group(1)).strip()[:80]
    if ALREADY_ONLINE_PATTERN.search(html) and not re.search(r'name=["\']?DDDDD["\']?|user_account', html, re.I):
        result['already_online'] = True

    corpus = html
    # Inspect up to 2 small same-origin portal JS files (common in Dr.COM a79.htm)
    scripts = re.findall(r'<script[^>]+src=[\'"]([^\'"]+\.js(?:\?[^\'"]*)?)[\'"]', html, re.I)
    fetched = 0
    for src in scripts:
        if fetched >= 2:
            break
        if re.search(r'jquery|bootstrap|zepto|layer|md5|rsa', src, re.I):
            continue
        js_url = urllib.parse.urljoin(portal_url, src)
        jp = urllib.parse.urlsplit(js_url)
        if jp.hostname != urllib.parse.urlsplit(portal_url).hostname:
            continue
        try:
            st, _, js = _http_raw(js_url, timeout=min(timeout, 3))
            if st == 200 and js:
                corpus += '\n' + js
                fetched += 1
        except Exception:
            continue

    modes = []
    if re.search(r'/eportal/portal/|portal_api\s*:', corpus, re.I):
        modes.append('eportal_v2')
    if re.search(r'c=ACSetting|a=Login|eportal/\?', corpus, re.I):
        modes.append('acsetting')
    if re.search(r'/drcom/login', corpus, re.I) or re.search(r'name=["\']?DDDDD["\']?', corpus, re.I):
        modes.append('drcom_legacy')
    result['detected_modes'] = modes

    pm = re.search(r'(?:epHTTPPort|eportal_port|portal_port|ep_port|authloginport)\s*[:=]\s*[\'"]?(\d{2,5})[\'"]?', corpus, re.I)
    if not pm:
        pm = re.search(r':(\d{3,5})/eportal/', corpus, re.I)
    if pm:
        port = int(pm.group(1))
        if 1 <= port <= 65535:
            result['detected_port'] = port

    em = re.search(r'page_data_encrypt\s*=\s*[\'"]?([01])[\'"]?', corpus)
    if em:
        result['page_data_encrypt'] = (em.group(1) == '1')
    et = re.search(r'encryption_type\s*=\s*[\'"]?([01])[\'"]?', corpus)
    if et:
        result['encryption_type'] = et.group(1)
    sk = re.search(r'secret_key\s*=\s*[\'"]([^\'"]{1,64})[\'"]', corpus)
    if sk:
        result['secret_key'] = sk.group(1)

    for var_name, key in (
        ('v46ip', 'wlan_user_ip'),
        ('v4ip', 'wlan_user_ip'),
        ('ss5', 'wlan_user_ip'),
        ('ss6', 'wlan_ac_ip'),
        ('wlanuserip', 'wlan_user_ip'),
        ('wlanacip', 'wlan_ac_ip'),
        ('wlanacname', 'wlan_ac_name'),
    ):
        vm = re.search(r'\b%s\s*=\s*[\'"]([^\'"]{1,64})[\'"]' % var_name, corpus)
        if vm and key not in result['extracted_vars']:
            val = vm.group(1).strip()
            if val and not val.startswith('$') and val not in ('0.0.0.0', 'null', 'undefined'):
                result['extracted_vars'][key] = val

    opts = []
    seen = set()
    def _collect_options(src_html):
        for om in re.finditer(r'<option[^>]*value=[\'"]([^\'"]*)[\'"][^>]*>(.*?)</option>', src_html, re.I | re.S):
            val = om.group(1).strip()
            label = re.sub(r'<[^>]+>', '', om.group(2)).strip()
            if val == '-1':
                continue
            if (val, label) not in seen and len(opts) < 12:
                seen.add((val, label))
                opts.append({'value': val, 'label': label})

    _collect_options(html)

    # Also query live ePortal v2 loadConfig + pc.js to capture exact program_index, page_index & ISP options
    host = urllib.parse.urlsplit(portal_url).hostname
    ep_port = result['detected_port'] or (cfg or {}).get('portal_port') or DEFAULT_PORTAL_PORT
    parsed_qs = parse_portal_params(portal_url)
    user_ip = parsed_qs.get('wlan_user_ip') or result['extracted_vars'].get('wlan_user_ip') or ''
    ac_ip = parsed_qs.get('wlan_ac_ip') or (cfg or {}).get('wlan_ac_ip') or DEFAULT_AC_IP
    ep_cfg = load_eportal_config(host, ep_port, user_ip, ac_ip,
                                 encrypt=(result['page_data_encrypt'] is not False),
                                 timeout=min(timeout, 4))
    if ep_cfg:
        if 'eportal_v2' not in result['detected_modes']:
            result['detected_modes'].insert(0, 'eportal_v2')
        result['program_index'] = str(ep_cfg.get('program_index') or '')
        result['page_index'] = str(ep_cfg.get('page_index') or '')
        result['page_name'] = str(ep_cfg.get('page_name') or '')
        result['login_method'] = str(ep_cfg.get('login_method') or '1')
        result['account_prefix'] = str(ep_cfg.get('account_prefix') or '1')
        if str(ep_cfg.get('ep_http_port') or '').isdigit():
            result['detected_port'] = int(ep_cfg['ep_http_port'])
        if result['program_index'] and result['page_index']:
            pc_url = 'http://%s:%d/eportal/extern/%s/%s/pc.js' % (
                host, result['detected_port'] or ep_port, result['program_index'], result['page_index'])
            try:
                st, _, pc_js = _http_raw(pc_url, timeout=min(timeout, 3))
                if st == 200 and pc_js:
                    _collect_options(pc_js)
            except Exception:
                pass
    result['isp_options'] = opts
    return result


def _decode_maybe_b64(text):
    if not text:
        return ''
    s = str(text).strip()
    if not s:
        return ''
    # Some Dr.COM ePortal responses return base64-encoded Chinese messages
    if len(s) >= 8 and len(s) % 4 == 0 and re.fullmatch(r'[A-Za-z0-9+/=]+', s):
        try:
            raw = base64.b64decode(s, validate=True)
            decoded = _decode_bytes(raw).strip()
            if decoded and all(ord(ch) >= 32 or ch in '\r\n\t' for ch in decoded):
                return decoded
        except Exception:
            pass
    return s


def _sanitize_msg(msg, fallback):
    text = _decode_maybe_b64(msg)
    text = re.sub(r'<[^>]+>', ' ', text)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    if not text:
        return fallback
    return text[:80]


def _format_account(user, isp, term_type, prefixed=True):
    account = '%s%s' % (user, isp or '')
    if not prefixed:
        return account
    prefix = ',0,' if term_type == 1 else ',1,'
    return prefix + account


def _login_acsetting(info, user, pw, isp, term_type, timeout):
    """ZZULI Dr.COM ePortal ACSetting POST login (10.168.6.10:801/eportal/?c=ACSetting&a=Login)."""
    host = info['portal_host']
    port = info['portal_port']
    ip = info['wlan_user_ip']
    acip = info['wlan_ac_ip']
    acname = info['wlan_ac_name']
    mac = info.get('mac') or '00-00-00-00-00-00'
    query = urllib.parse.urlencode([
        ('c', 'ACSetting'),
        ('a', 'Login'),
        ('protocol', 'http:'),
        ('hostname', host),
        ('iTermType', str(term_type)),
        ('wlanuserip', ip),
        ('wlanacip', acip),
        ('wlanacname', acname),
        ('mac', mac),
        ('ip', ip),
        ('enAdvert', '0'),
        ('queryACIP', '0'),
        ('loginMethod', '1'),
    ])
    url = 'http://%s:%d/eportal/?%s' % (host, port, query)
    form = urllib.parse.urlencode({
        'DDDDD': _format_account(user, isp, term_type, prefixed=True),
        'upass': pw,
        'R1': '0',
        'R2': '',
        'R3': '0',
        'R6': '0',
        'para': '00',
        '0MKKey': '123456',
        'buttonClicked': '',
        'redirect_url': '',
        'err_flag': '',
        'username': '',
        'password': '',
        'user': '',
        'cmd': '',
        'Login': '',
    }).encode('utf-8')
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': info.get('portal_url') or ('http://%s/a79.htm' % host),
        'Origin': 'http://%s' % host,
    }
    try:
        status, location, body = _http_raw(url, data=form, headers=headers, timeout=timeout)
    except Exception as exc:
        return {'ok': False, 'fatal_auth': False, 'try_next': True,
                'msg': 'ACSetting 接口不可达（%s）' % type(exc).__name__}

    if status == 404:
        return {'ok': False, 'fatal_auth': False, 'try_next': True, 'msg': 'ACSetting 接口不存在'}

    loc_qs = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    ret_code = (loc_qs.get('RetCode') or [''])[0]
    err_msg = (loc_qs.get('ErrorMsg') or loc_qs.get('msga') or [''])[0]
    if err_msg:
        err_msg = urllib.parse.unquote(err_msg)

    if status in (301, 302, 303, 307, 308):
        if re.search(r'(?:^|/)3\.htm|ACLogOut=0|RetCode=0(?:&|$)|success', location, re.I):
            return {'ok': True, 'fatal_auth': False, 'try_next': False, 'msg': 'ACSetting 认证提交成功'}
        if re.search(r'(?:^|/)2\.htm|RetCode=[1-9]|ErrorMsg=', location, re.I):
            clean = _sanitize_msg(err_msg, 'ACSetting 认证被拒绝（RetCode=%s）' % (ret_code or '?'))
            fatal = bool(AUTH_FATAL_PATTERN.search(clean) or ret_code in ('1', '2'))
            return {'ok': False, 'fatal_auth': fatal, 'try_next': not fatal, 'msg': clean}

    data = _parse_jsonp(body)
    if isinstance(data, dict):
        if str(data.get('result')) == '1' or str(data.get('ret_code')) == '2':
            return {'ok': True, 'fatal_auth': False, 'try_next': False, 'msg': 'ACSetting 认证成功'}
        clean = _sanitize_msg(data.get('msg') or data.get('msga'), 'ACSetting 认证失败')
        fatal = bool(AUTH_FATAL_PATTERN.search(clean))
        return {'ok': False, 'fatal_auth': fatal, 'try_next': not fatal, 'msg': clean}

    if ALREADY_ONLINE_PATTERN.search(body):
        return {'ok': True, 'fatal_auth': False, 'try_next': False, 'msg': 'ACSetting 认证成功'}
    if AUTH_FATAL_PATTERN.search(body):
        return {'ok': False, 'fatal_auth': True, 'try_next': False, 'msg': '校园网账号或密码错误，请检查配置'}
    return {'ok': False, 'fatal_auth': False, 'try_next': True,
            'msg': 'ACSetting 返回未识别响应（HTTP %d）' % status}


def _login_eportal_v2(info, user, pw, isp, term_type, timeout):
    """Dr.COM ePortal v2 JSONP login (10.168.6.10:801/eportal/portal/login, supports XOR encrypt=1)."""
    host = info['portal_host']
    port = info['portal_port']
    ip = info['wlan_user_ip']
    acip = info['wlan_ac_ip']
    acname = info['wlan_ac_name']
    mac = re.sub(r'[:-]', '', info.get('mac') or '000000000000') or '000000000000'
    use_prefix = str(info.get('account_prefix', '1')) == '1'
    raw_params = {
        'callback': 'dr1003',
        'login_method': str(info.get('login_method') or '1'),
        'user_account': _format_account(user, isp, term_type, prefixed=use_prefix),
        'user_password': pw,
        'wlan_user_ip': ip,
        'wlan_user_ipv6': '',
        'wlan_user_mac': mac,
        'wlan_vlan_id': '0',
        'wlan_ac_ip': acip,
        'wlan_ac_name': acname,
        'authex_enable': '',
        'captcha': '',
        'terminal_type': str(term_type),
        'lang': 'zh-cn',
        'jsVersion': '4.X',
        'program_index': str(info.get('program_index') or ''),
        'page_index': str(info.get('page_index') or ''),
    }
    encrypt_flag = info.get('page_data_encrypt')
    if encrypt_flag is None:
        encrypt_flag = True  # 实测 10.168.6.10 a41.js 默认 page_data_encrypt='1'
    if encrypt_flag:
        seed = info.get('secret_key') if info.get('encryption_type') == '1' and info.get('secret_key') else ip
        key = drcom_key(seed)
        query_items = [(k, drcom_enc(v, key)) for k, v in raw_params.items()]
        query_items.append(('encrypt', '1'))
    else:
        query_items = list(raw_params.items())
    query_items.append(('v', str(random.randint(1000, 9999))))
    query_items.append(('lang', 'zh'))

    url = 'http://%s:%d/eportal/portal/login?%s' % (host, port, urllib.parse.urlencode(query_items))
    headers = {'Referer': info.get('portal_url') or ('http://%s/a79.htm' % host)}
    try:
        status, _, body = _http_raw(url, headers=headers, timeout=timeout)
    except Exception as exc:
        return {'ok': False, 'fatal_auth': False, 'try_next': True,
                'msg': 'ePortal v2 接口不可达（%s）' % type(exc).__name__}

    if status == 404:
        return {'ok': False, 'fatal_auth': False, 'try_next': True, 'msg': 'ePortal v2 接口不存在'}

    data = _parse_jsonp(body)
    if not isinstance(data, dict):
        return {'ok': False, 'fatal_auth': False, 'try_next': True,
                'msg': 'ePortal v2 响应格式异常（HTTP %d）' % status}
    res = str(data.get('result', ''))
    ret_code = str(data.get('ret_code', ''))
    if res in ('1', 'ok') or ret_code == '2':
        return {'ok': True, 'fatal_auth': False, 'try_next': False,
                'msg': '终端已在线' if ret_code == '2' else 'ePortal v2 认证成功'}
    if data.get('need_captcha') is not None:
        return {'ok': False, 'fatal_auth': True, 'try_next': False,
                'msg': '校园网登录失败次数过多，需要图形验证码，请在平板浏览器手动完成一次认证'}
    clean = _sanitize_msg(data.get('msg') or data.get('message'), 'ePortal v2 认证被拒绝')
    fatal = bool(AUTH_FATAL_PATTERN.search(clean))
    return {'ok': False, 'fatal_auth': fatal, 'try_next': not fatal, 'msg': clean}


def _login_drcom_legacy(info, user, pw, isp, term_type, timeout):
    """Direct Dr.COM /drcom/login JSONP endpoint on port 80."""
    host = info['portal_host']
    query = urllib.parse.urlencode([
        ('callback', 'dr1003'),
        ('DDDDD', _format_account(user, isp, term_type, prefixed=False)),
        ('upass', pw),
        ('0MKKey', '123456'),
        ('R1', '0'),
        ('R2', ''),
        ('R3', '0'),
        ('R6', '0'),
        ('para', '00'),
        ('v6ip', ''),
        ('terminal_type', str(term_type)),
        ('lang', 'zh-cn'),
        ('jsVersion', '4.1'),
        ('v', str(random.randint(1000, 9999))),
    ])
    url = 'http://%s/drcom/login?%s' % (host, query)
    headers = {'Referer': info.get('portal_url') or ('http://%s/' % host)}
    try:
        status, _, body = _http_raw(url, headers=headers, timeout=timeout)
    except Exception as exc:
        return {'ok': False, 'fatal_auth': False, 'try_next': True,
                'msg': 'Dr.COM 接口不可达（%s）' % type(exc).__name__}

    data = _parse_jsonp(body)
    if not isinstance(data, dict):
        return {'ok': False, 'fatal_auth': False, 'try_next': True,
                'msg': 'Dr.COM 接口返回异常（HTTP %d）' % status}
    if str(data.get('result', '')) == '1':
        return {'ok': True, 'fatal_auth': False, 'try_next': False, 'msg': 'Dr.COM 认证成功'}
    clean = _sanitize_msg(data.get('msga') or data.get('msg'), 'Dr.COM 认证被拒绝')
    fatal = bool(AUTH_FATAL_PATTERN.search(clean) or str(data.get('msga', '')).lower() == 'error')
    return {'ok': False, 'fatal_auth': fatal, 'try_next': not fatal, 'msg': clean}


_STRATEGIES = {
    'acsetting': _login_acsetting,
    'eportal_v2': _login_eportal_v2,
    'drcom_legacy': _login_drcom_legacy,
}


def _choose_modes(requested_mode, detected_modes):
    if requested_mode in _STRATEGIES:
        return [requested_mode]
    order = []
    for m in (detected_modes or []):
        if m in _STRATEGIES and m not in order:
            order.append(m)
    for m in ('eportal_v2', 'acsetting', 'drcom_legacy'):
        if m not in order:
            order.append(m)
    return order


def campus_login(cfg, *, force=False, timeout=8, verify_venue=True):
    """Execute ZZULI campus network authentication and verify reachability."""
    c = dict(default_config(), **(cfg or {}))
    user = c.get('user', '').strip()
    pw = c.get('pw', '').strip()
    if not user or not pw:
        return {'ok': False, 'state': 'unconfigured', 'fatal_auth': False,
                'msg': '未配置校园网账号或密码', 'venue_ready': False, 'mode': '', 'ip': ''}

    info = discover_portal(c, timeout=min(timeout, 5))
    chk_online = (info.get('chkstatus') or {}).get('online')
    if info['venue_ready'] and chk_online is not False and not force:
        return {'ok': True, 'state': 'already_online', 'fatal_auth': False,
                'msg': '校园网与场馆已在线，无需重复认证', 'venue_ready': True,
                'mode': '', 'ip': info['wlan_user_ip']}

    inspected = inspect_portal(info['portal_url'], c, timeout=min(timeout, 5))
    if inspected.get('detected_port') and c['login_mode'] == 'auto':
        info['portal_port'] = inspected['detected_port']
    for k in ('page_data_encrypt', 'encryption_type', 'secret_key',
              'program_index', 'page_index', 'login_method', 'account_prefix'):
        if inspected.get(k) not in (None, ''):
            info[k] = inspected[k]
    for k, v in inspected.get('extracted_vars', {}).items():
        if not info.get(k) and (k == 'wlan_user_ip' or is_safe_campus_host(v) or k == 'wlan_ac_name'):
            info[k] = v

    if not info['wlan_user_ip']:
        return {'ok': False, 'state': 'no_ip', 'fatal_auth': False,
                'msg': '未获取到校园网本机 IP，请检查 Wi-Fi（zzuli-inside）是否已连接',
                'venue_ready': False, 'mode': '', 'ip': ''}

    if not is_safe_campus_host(info['portal_host']):
        return {'ok': False, 'state': 'unsafe_host', 'fatal_auth': False,
                'msg': '检测到非校园网认证地址，已拒绝发送凭据',
                'venue_ready': False, 'mode': '', 'ip': info['wlan_user_ip']}

    modes = _choose_modes(c['login_mode'], inspected.get('detected_modes'))
    last_msg = '校园网认证失败'
    for mode in modes:
        res = _STRATEGIES[mode](info, user, pw, c['isp'], c['term_type'], timeout)
        last_msg = res['msg']
        if res['ok']:
            venue_ok = info['venue_ready']
            venue_msg = info['venue_msg']
            if verify_venue:
                time.sleep(0.5)
                venue_ok, venue_msg, _ = check_venue_ready(timeout=min(timeout, 5))
            return {
                'ok': True,
                'state': 'logged_in',
                'fatal_auth': False,
                'mode': mode,
                'ip': info['wlan_user_ip'],
                'venue_ready': venue_ok,
                'msg': '校园网认证成功，场馆已可达' if venue_ok else ('认证已通过（%s），但%s' % (mode, venue_msg)),
            }
        if res.get('fatal_auth'):
            return {
                'ok': False,
                'state': 'auth_failed',
                'fatal_auth': True,
                'mode': mode,
                'ip': info['wlan_user_ip'],
                'venue_ready': False,
                'msg': last_msg,
            }
        if not res.get('try_next'):
            break

    return {
        'ok': False,
        'state': 'failed',
        'fatal_auth': False,
        'mode': modes[-1] if modes else '',
        'ip': info['wlan_user_ip'],
        'venue_ready': False,
        'msg': last_msg,
    }


def campus_logout(cfg=None, timeout=6):
    """Best-effort Dr.COM logout (supports XOR encrypt=1)."""
    c = dict(default_config(), **(cfg or {}))
    info = discover_portal(c, timeout=min(timeout, 4))
    host = info['portal_host']
    port = info['portal_port']
    ip = info['wlan_user_ip']
    if not is_safe_campus_host(host):
        return {'ok': False, 'msg': '认证网关地址无效'}
    logout_params = {
        'callback': 'dr1004',
        'login_method': '1',
        'wlan_user_ip': ip,
        'wlan_user_ipv6': '',
        'wlan_user_mac': '000000000000',
        'wlan_vlan_id': '0',
        'wlan_ac_ip': info['wlan_ac_ip'],
        'wlan_ac_name': info['wlan_ac_name'],
        'jsVersion': '4.X',
    }
    urls = []
    if ip:
        key = drcom_key(ip)
        enc_q = [(k, drcom_enc(v, key)) for k, v in logout_params.items()]
        enc_q.extend([('encrypt', '1'), ('v', str(random.randint(1000, 9999))), ('lang', 'zh')])
        urls.append('http://%s:%d/eportal/portal/logout?%s' % (host, port, urllib.parse.urlencode(enc_q)))
    urls.extend([
        'http://%s:%d/eportal/portal/logout?%s' % (host, port, urllib.parse.urlencode(logout_params)),
        'http://%s/drcom/logout?callback=dr1004' % host,
        'http://%s/F.htm' % host,
    ])
    for url in urls:
        try:
            status, _, body = _http_raw(url, timeout=timeout)
            data = _parse_jsonp(body)
            if isinstance(data, dict) and str(data.get('result')) in ('1', 'ok'):
                return {'ok': True, 'msg': '校园网已注销'}
            if status == 200 and re.search(r'注销|logout|成功', body, re.I):
                return {'ok': True, 'msg': '校园网已注销'}
        except Exception:
            continue
    return {'ok': False, 'msg': '未收到注销确认（可能本就离线）'}


def probe_portal(cfg=None, timeout=5):
    """Read-only diagnostic probe for campus network gateway & portal HTML."""
    c = dict(default_config(), **(cfg or {}))
    info = discover_portal(c, timeout=timeout)
    inspected = inspect_portal(info['portal_url'], c, timeout=timeout)
    return {
        'venue_ready': info['venue_ready'],
        'venue_msg': info['venue_msg'],
        'portal_host': info['portal_host'],
        'portal_port': inspected.get('detected_port') or info['portal_port'],
        'wlan_user_ip': info['wlan_user_ip'],
        'wlan_ac_ip': info['wlan_ac_ip'],
        'wlan_ac_name': info['wlan_ac_name'],
        'chkstatus': info['chkstatus'],
        'portal_reachable': inspected['reachable'],
        'already_online': inspected['already_online'],
        'portal_title': inspected['title'],
        'page_name': inspected['page_name'],
        'program_index': inspected['program_index'],
        'page_index': inspected['page_index'],
        'page_data_encrypt': inspected['page_data_encrypt'],
        'detected_modes': inspected['detected_modes'],
        'isp_options': inspected['isp_options'],
        'extracted_vars': inspected['extracted_vars'],
    }


def interactive_setup(path=DEFAULT_CONFIG_FILE):
    existing = load_config(path)
    print('==== 郑州轻工业大学校园网配置向导 ====')
    print('配置文件:', path)
    cur_user = existing.get('user', '')
    user = input('学号/工号%s: ' % (' [%s]' % cur_user if cur_user else '')).strip() or cur_user
    pw_hint = '（直接回车保留已存密码）' if (user and user == cur_user and existing.get('pw')) else ''
    pw = getpass.getpass('校园网密码%s: ' % pw_hint).strip()
    print('网络类型 / 运营商后缀:')
    for idx, (val, label) in enumerate(ISP_PRESETS, 1):
        print('  %d. %s' % (idx, label))
    isp_in = input('请选择 1~%d 或直接输入后缀（默认当前 %r）: ' % (len(ISP_PRESETS), existing.get('isp', ''))).strip()
    if isp_in.isdigit() and 1 <= int(isp_in) <= len(ISP_PRESETS):
        isp = ISP_PRESETS[int(isp_in) - 1][0]
    elif isp_in:
        isp = isp_in
    else:
        isp = existing.get('isp', '')
    auto_in = input('掉线时允许自动重登？(y/N，当前 %s): ' % ('Y' if existing.get('auto_login') else 'N')).strip().lower()
    auto_login = (auto_in == 'y') if auto_in else bool(existing.get('auto_login'))
    merged = merge_config({
        'user': user, 'pw': pw, 'isp': isp, 'auto_login': auto_login,
    }, existing)
    save_config(merged, path)
    print('已保存配置:', json.dumps(public_config(merged), ensure_ascii=False))


def run_daemon(path=DEFAULT_CONFIG_FILE, interval=60, cooldown=120):
    print('[%s] 校园网保活已启动（每 %d 秒检测一次）' % (time.strftime('%H:%M:%S'), interval), flush=True)
    last_attempt = 0.0
    auth_blocked = False
    while True:
        cfg = load_config(path)
        ready, msg, _ = check_venue_ready(timeout=5)
        if ready:
            auth_blocked = False
        else:
            now = time.monotonic()
            if not cfg.get('user') or not cfg.get('pw'):
                print('[%s] %s（尚未配置 campus_net.json）' % (time.strftime('%H:%M:%S'), msg), flush=True)
            elif auth_blocked:
                print('[%s] 此前认证账号/密码错误，已暂停自动重试，请修正配置' % time.strftime('%H:%M:%S'), flush=True)
            elif now - last_attempt >= cooldown:
                last_attempt = now
                print('[%s] 检测到不可达（%s），尝试认证校园网…' % (time.strftime('%H:%M:%S'), msg), flush=True)
                res = campus_login(cfg, force=False)
                print('[%s] %s' % (time.strftime('%H:%M:%S'), res['msg']), flush=True)
                if res.get('fatal_auth'):
                    auth_blocked = True
        time.sleep(max(10, interval))


def main(argv=None):
    parser = argparse.ArgumentParser(description='郑州轻工业大学（ZZULI）校园网 Dr.COM 登录工具（仅标准库）')
    parser.add_argument('action', nargs='?', default='login',
                        choices=('login', 'status', 'probe', 'logout', 'setup', 'daemon'),
                        help='执行动作（默认 login）')
    parser.add_argument('--config', default=DEFAULT_CONFIG_FILE, help='配置文件路径（默认同目录 campus_net.json）')
    parser.add_argument('--user', help='临时指定账号（覆盖配置文件）')
    parser.add_argument('--pw', help='临时指定密码（覆盖配置文件）')
    parser.add_argument('--isp', help='临时指定运营商后缀，校内网留空 ""')
    parser.add_argument('--mode', choices=VALID_LOGIN_MODES, help='指定认证协议模式')
    parser.add_argument('--force', action='store_true', help='即使场馆可达也强制发送认证请求')
    parser.add_argument('--interval', type=int, default=60, help='daemon 检测间隔秒数（默认 60）')
    parser.add_argument('--save', help='probe 模式下将脱敏探测结果保存到 JSON 文件')
    args = parser.parse_args(argv)

    if args.action == 'setup':
        interactive_setup(args.config)
        return 0
    if args.action == 'daemon':
        try:
            run_daemon(args.config, interval=args.interval)
        except KeyboardInterrupt:
            print('\n已停止')
        return 0

    cfg = load_config(args.config)
    if args.user is not None:
        cfg['user'] = args.user.strip()
    if args.pw is not None:
        cfg['pw'] = args.pw.strip()
    if args.isp is not None:
        cfg['isp'] = args.isp.strip()
    if args.mode is not None:
        cfg['login_mode'] = args.mode

    if args.action == 'status':
        ready, msg, _ = check_venue_ready()
        chk = query_drcom_status(cfg['portal_host'])
        ip = chk.get('ip') or get_local_ip(cfg['portal_host'])
        out = {
            'venue_ready': ready,
            'venue_msg': msg,
            'local_ip': ip,
            'drcom_reachable': chk['reachable'],
            'drcom_online': chk['online'],
            'config': public_config(cfg),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if ready else 1

    if args.action == 'probe':
        report = probe_portal(cfg)
        text = json.dumps(report, ensure_ascii=False, indent=2)
        print(text)
        if args.save:
            with open(args.save, 'w', encoding='utf-8') as f:
                f.write(text + '\n')
            print('已保存探测结果到:', args.save)
        return 0

    if args.action == 'logout':
        res = campus_logout(cfg)
        print(res['msg'])
        return 0 if res['ok'] else 1

    res = campus_login(cfg, force=args.force)
    print(res['msg'])
    return 0 if res['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
