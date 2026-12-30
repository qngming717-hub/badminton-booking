"""Local classifications only. Never persist raw server text or URLs."""
import errno
import json
import re
import socket
import urllib.error
import urllib.parse


def wifi_connected():
    # Query interface addresses without root, shell permissions or external probes.
    try:
        import fcntl
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            known = False
            for name in (b'wlan0', b'wlan1'):
                try:
                    fcntl.ioctl(sock, 0x8915, name.ljust(40, b'\0'))  # SIOCGIFADDR
                    return True
                except OSError as e:
                    if e.errno == errno.EADDRNOTAVAIL:
                        known = True
                    elif e.errno != errno.ENODEV:
                        return None
            return False if known else None
    except (ImportError, OSError):
        return None


def unreachable(wifi):
    if wifi is False:
        return 'Wi-Fi 未连接或未获取地址，请检查 WLAN'
    if wifi is True:
        return 'Wi-Fi 有地址，场馆不可达，请检查校园网认证或场馆服务'
    return '场馆不可达，无法判断 Wi-Fi 状态，请检查连接和校园网认证'


def classify(base, status, location, body):
    target = urllib.parse.urlsplit(urllib.parse.urljoin(base, location))
    if (status in (301, 302, 303, 307, 308) and target.netloc == urllib.parse.urlsplit(base).netloc
            and target.path.lower() == '/views/user/user.html'):
        return True, '校园网与场馆可达'
    if status == 511 or re.search(
            r'eportal|srun_portal|drcom|dr\.com|/portal/|portal\.|校园网认证|上网认证|深澜|网络准入认证',
            location + ' ' + body, re.I):
        return False, '校园网需要认证，请在平板浏览器完成登录'
    if status >= 500:
        return False, '场馆服务异常（HTTP %d）' % status
    return False, '场馆入口响应异常（HTTP %d），请检查校园网认证' % status


def order_response(body, status):
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return {'_http_status': status, '_invalid': True}
    data['_http_status'] = status
    return data


def reason(response, error=None):
    if error is not None:
        err = getattr(error, 'reason', error)
        if isinstance(err, TimeoutError):
            return '请求超时'
        if isinstance(error, urllib.error.HTTPError):
            return 'HTTP 请求失败'
        if isinstance(err, socket.gaierror):
            return '域名解析失败'
        return '连接异常' if isinstance(err, OSError) else '请求异常'
    if not isinstance(response, dict) or response.get('_invalid'):
        return '响应格式异常'
    if str(response.get('type')) == '1':
        return '缺少订单号'
    message = str(response.get('message') or response.get('msg') or '')
    for pattern, text in (
            ('频繁|频率|太快|稍后再试|限流', '操作频繁或需稍后再试'),
            ('登录|登陆|会话', '登录状态异常'),
            ('次数|上限|限额', '预约次数限制'),
            ('已被|占用|已满|无剩余', '场地已被占用'),
            ('已有|重复|已经预约', '已有预约或重复请求'),
            ('未到|未开放|未开始', '尚未开放预约'),
            ('超时', '请求超时'),
            ('余额', '余额异常'),
            ('维护', '系统维护')):
        if re.search(pattern, message):
            return text
    return '下单被拒绝' if str(response.get('type')) == '0' else '未识别的下单响应'


def order_log(index, turn, response, error, elapsed):
    def number(value):
        return str(value) if re.fullmatch(r'-?[0-9]{1,5}', str(value)) else '-'
    data = response if isinstance(response, dict) else {}
    status = getattr(error, 'code', data.get('_http_status'))
    return ('账号%d 第%d次下单 · HTTP %s · type=%s · code=%s · %s · %d ms' %
            (index, turn, number(status), number(data.get('type')), number(data.get('code')),
             reason(response, error), round(elapsed * 1000)))
