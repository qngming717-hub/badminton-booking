"""Offline tests for ZZULI Dr.COM campus network login and GUI integration."""
import base64
import copy
import http.client
import json
import pathlib
import tempfile
import threading
import unittest
import urllib.parse
from unittest.mock import patch

import campus_login as cl
import gui


CAP2_WISPR_BODY = (
    '<!--\r\n<?xml version="1.0" encoding="UTF-8"?>\r\n'
    '<WISPAccessGatewayParam><Proxy><MessageType>110</MessageType>'
    '<NextURL>http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210&amp;wlanacname=&amp;wlanacip=10.168.6.9</NextURL>'
    '<ResponseCode>200</ResponseCode></Proxy></WISPAccessGatewayParam>\r\n-->'
)


class CampusLoginUnitTests(unittest.TestCase):
    def test_host_safety(self):
        for ok_host in ('10.168.6.10', '10.168.6.9', '172.16.1.1', '192.168.1.1',
                        'cgyy.zzuli.edu.cn', 'portal.zzuli.edu.cn'):
            self.assertTrue(cl.is_safe_campus_host(ok_host), ok_host)
        for bad_host in ('', '127.0.0.1', '8.8.8.8', 'evil.example.com', 'zzuli.edu.cn.evil.com', '10.1.1.1 bad'):
            self.assertFalse(cl.is_safe_campus_host(bad_host), bad_host)

    def test_config_merge_and_privacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'campus_net.json'
            cfg = cl.merge_config({'user': '202400000001', 'pw': 'secret-pass', 'isp': '', 'auto_login': True})
            self.assertEqual(cfg['isp'], '')
            self.assertTrue(cfg['auto_login'])
            cl.save_config(cfg, str(path))
            loaded = cl.load_config(str(path))
            self.assertEqual(loaded['user'], '202400000001')
            self.assertEqual(loaded['pw'], 'secret-pass')

            # Blank password keeps existing for same user, auto-normalizes ISP prefix
            updated = cl.merge_config({'user': '202400000001', 'pw': '', 'isp': 'unicom', 'auto_login': False}, loaded)
            self.assertEqual(updated['pw'], 'secret-pass')
            self.assertEqual(updated['isp'], '@unicom')

            # Public view never leaks password
            pub = cl.public_config(updated)
            self.assertNotIn('pw', pub)
            self.assertNotIn('secret-pass', json.dumps(pub))
            self.assertTrue(pub['configured'])
            self.assertTrue(pub['has_password'])

            # New user without password rejected; unsafe portal host rejected
            with self.assertRaises(ValueError):
                cl.merge_config({'user': '999999999999', 'pw': ''}, loaded)
            with self.assertRaises(ValueError):
                cl.merge_config({'user': '202400000001', 'pw': '', 'portal_host': 'evil.example.com'}, loaded)

    def test_discover_portal_from_cap2_redirect(self):
        redirect = 'http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210&wlanacname=&wlanacip=10.168.6.9'
        def fake_http(url, *, data=None, headers=None, timeout=6):
            if url == cl.VENUE_BASE + '/':
                return 302, redirect, CAP2_WISPR_BODY
            if '/drcom/chkstatus' in url:
                return 200, '', 'dr1002({"result":0,"v46ip":"10.60.0.210"})'
            raise AssertionError('unexpected url: ' + url)

        with patch.object(cl, '_http_raw', side_effect=fake_http):
            info = cl.discover_portal(cl.default_config())
        self.assertFalse(info['venue_ready'])
        self.assertEqual(info['portal_host'], '10.168.6.10')
        self.assertEqual(info['wlan_user_ip'], '10.60.0.210')
        self.assertEqual(info['wlan_ac_ip'], '10.168.6.9')

    def test_inspect_portal_detects_mode_port_and_isp(self):
        html = (
            '<html><head><title>郑州轻工业大学校园网认证</title></head><body>'
            '<script>var v46ip="10.60.0.210"; var ep_port="801"; var page_data_encrypt="1"; '
            'var api="http://10.168.6.10:801/eportal/portal/login";</script>'
            '<select><option value="@inside">校内资源</option><option value="@lt">联通</option></select>'
            '</body></html>'
        )
        def fake_http(url, *, data=None, headers=None, timeout=6):
            if '/page/loadConfig' in url:
                return 404, '', ''
            return 200, '', html
        with patch.object(cl, '_http_raw', side_effect=fake_http):
            res = cl.inspect_portal('http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210')
        self.assertTrue(res['reachable'])
        self.assertEqual(res['detected_port'], 801)
        self.assertTrue(res['page_data_encrypt'])
        self.assertIn('eportal_v2', res['detected_modes'])
        self.assertEqual(res['extracted_vars'].get('wlan_user_ip'), '10.60.0.210')
        self.assertEqual(res['isp_options'][0]['value'], '@inside')
        self.assertEqual(res['isp_options'][1]['value'], '@lt')

    def test_acsetting_login_for_zzuli_inside_and_verify(self):
        calls = []
        logged_in = {'ok': False}

        def fake_http(url, *, data=None, headers=None, timeout=6):
            calls.append((url, data))
            if url == cl.VENUE_BASE + '/':
                if logged_in['ok']:
                    return 302, '/Views/User/User.html', ''
                return 302, 'http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210&wlanacname=&wlanacip=10.168.6.9', CAP2_WISPR_BODY
            if '/drcom/chkstatus' in url:
                return 200, '', 'dr1002({"result":0,"v46ip":"10.60.0.210"})'
            if '/page/loadConfig' in url:
                return 404, '', ''
            if '/a79.htm' in url:
                return 200, '', '<title>认证</title><script>var u="http://10.168.6.10:801/eportal/?c=ACSetting&a=Login";</script>'
            if 'c=ACSetting&a=Login' in url:
                form = urllib.parse.parse_qs(data.decode('utf-8'))
                self.assertEqual(form['DDDDD'][0], ',0,202400000001@inside')
                self.assertEqual(form['upass'][0], 'secret-pass')
                self.assertEqual(form['0MKKey'][0], '123456')
                logged_in['ok'] = True
                return 302, 'http://10.168.6.10/3.htm?ACLogOut=0&RetCode=0', ''
            raise AssertionError('unexpected url: ' + url)

        cfg = cl.merge_config({'user': '202400000001', 'pw': 'secret-pass', 'isp': '@inside'})
        with patch.object(cl, '_http_raw', side_effect=fake_http), patch('campus_login.time.sleep'):
            res = cl.campus_login(cfg)
        self.assertTrue(res['ok'])
        self.assertEqual(res['state'], 'logged_in')
        self.assertEqual(res['mode'], 'acsetting')
        self.assertTrue(res['venue_ready'])

    def test_eportal_v2_xor_encrypt_login_for_zzuli_inside(self):
        ip = '10.60.0.210'
        key = cl.drcom_key(ip)
        logged_in = {'ok': False}

        def fake_http(url, *, data=None, headers=None, timeout=6):
            if url == cl.VENUE_BASE + '/':
                return (302, '/Views/User/User.html', '') if logged_in['ok'] else (
                    302, 'http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210&wlanacip=10.168.6.9', '')
            if '/drcom/chkstatus' in url:
                return 200, '', 'dr1002({"result":0,"v46ip":"10.60.0.210"})'
            if '/a79.htm' in url:
                return 200, '', '<script>var page_data_encrypt="1"; var epHTTPPort=801; portal_api:"/eportal/portal/";</script>'
            if '/page/loadConfig' in url:
                return 200, '', 'dr1001({"code":1,"data":{"program_index":"UOgdI5","page_index":"jkceLZ","page_name":"校内资源","login_method":"1","account_prefix":"1","ep_http_port":"801"}})'
            if '/pc.js' in url:
                return 200, '', '<select name="ISP_select"><option value="-1">请选择</option><option value="@inside">校内资源</option></select>'
            if '/eportal/portal/login' in url:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                self.assertEqual(qs['encrypt'][0], '1')
                self.assertEqual(qs['user_account'][0], cl.drcom_enc(',0,202400000001@inside', key))
                self.assertEqual(qs['user_password'][0], cl.drcom_enc('secret-pass', key))
                self.assertEqual(qs['program_index'][0], cl.drcom_enc('UOgdI5', key))
                self.assertEqual(qs['page_index'][0], cl.drcom_enc('jkceLZ', key))
                logged_in['ok'] = True
                return 200, '', 'dr1003({"result":"1","msg":"Portal协议认证成功！"})'
            raise AssertionError('unexpected url: ' + url)

        cfg = cl.merge_config({'user': '202400000001', 'pw': 'secret-pass', 'isp': '@inside'})
        with patch.object(cl, '_http_raw', side_effect=fake_http), patch('campus_login.time.sleep'):
            res = cl.campus_login(cfg)
        self.assertTrue(res['ok'])
        self.assertEqual(res['mode'], 'eportal_v2')
        self.assertTrue(res['venue_ready'])

    def test_eportal_v2_fallback_and_fatal_auth_stops_retry(self):
        b64_err = base64.b64encode('密码错误'.encode('utf-8')).decode('ascii')
        tried = []

        def fake_http(url, *, data=None, headers=None, timeout=6):
            tried.append(url)
            if url == cl.VENUE_BASE + '/':
                return 302, 'http://10.168.6.10/a79.htm?wlanuserip=10.60.0.210&wlanacip=10.168.6.9', ''
            if '/drcom/chkstatus' in url:
                return 200, '', 'dr1002({"result":0,"v46ip":"10.60.0.210"})'
            if '/page/loadConfig' in url:
                return 404, '', ''
            if '/a79.htm' in url:
                return 200, '', '<script>var x="/eportal/portal/login";</script>'
            if '/eportal/portal/login' in url:
                return 200, '', 'dr1003({"result":"0","msg":"%s","ret_code":1})' % b64_err
            raise AssertionError('should not try fallback after fatal auth error: ' + url)

        cfg = cl.merge_config({'user': '202400000001', 'pw': 'wrong-pw', 'isp': ''})
        with patch.object(cl, '_http_raw', side_effect=fake_http):
            res = cl.campus_login(cfg)
        self.assertFalse(res['ok'])
        self.assertTrue(res['fatal_auth'])
        self.assertIn('密码错误', res['msg'])
        self.assertNotIn('wrong-pw', res['msg'])

    def test_already_online_skips_posting_credentials(self):
        def fake_http(url, *, data=None, headers=None, timeout=6):
            if url == cl.VENUE_BASE + '/':
                return 302, '/Views/User/User.html', ''
            if '/drcom/chkstatus' in url:
                return 200, '', 'dr1002({"result":1,"v46ip":"10.60.0.210"})'
            raise AssertionError('should not submit credentials when online: ' + url)

        cfg = cl.merge_config({'user': '202400000001', 'pw': 'secret-pass', 'isp': ''})
        with patch.object(cl, '_http_raw', side_effect=fake_http):
            res = cl.campus_login(cfg)
        self.assertTrue(res['ok'])
        self.assertEqual(res['state'], 'already_online')


class GuiCampusIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cfg_path = pathlib.Path(directory.name) / 'campus_net.json'
        self.acc_path = pathlib.Path(directory.name) / 'accounts.txt'
        p = patch.multiple(
            gui,
            STATE=copy.deepcopy(gui.STATE),
            ACCOUNTS_FILE=str(self.acc_path),
            CAMPUS_NET_FILE=str(self.cfg_path),
            HISTORY=None,
            start_login_thread=lambda *a, **kw: True,
        )
        p.start()
        self.addCleanup(p.stop)
        server = gui.ThreadingHTTPServer((gui.HOST, 0), gui.Handler)
        self.addCleanup(server.server_close)
        self.address = server.server_address
        threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(server.shutdown)

    def req(self, method, path, body=None):
        conn = http.client.HTTPConnection(*self.address, timeout=3)
        try:
            if body is None:
                conn.request(method, path)
            else:
                conn.request(method, path, json.dumps(body), {'Content-Type': 'application/json'})
            resp = conn.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, 200)
            return raw, json.loads(raw)
        finally:
            conn.close()

    def test_config_and_state_never_expose_password(self):
        raw, res = self.req('POST', '/api/campus-net/config', {
            'user': '202400000001', 'pw': 'super-secret-campus-pw', 'isp': '', 'auto_login': True,
        })
        self.assertTrue(res['ok'])
        self.assertNotIn(b'super-secret-campus-pw', raw)

        sraw, state = self.req('GET', '/api/state')
        self.assertNotIn(b'super-secret-campus-pw', sraw)
        self.assertTrue(state['campus_net']['configured'])
        self.assertTrue(state['campus_net']['auto_login'])
        self.assertEqual(state['campus_net']['isp'], '')

        # Updating auto_login with blank password keeps saved password on disk
        raw2, res2 = self.req('POST', '/api/campus-net/config', {
            'user': '202400000001', 'pw': '', 'isp': '', 'auto_login': False,
        })
        self.assertTrue(res2['ok'])
        self.assertNotIn(b'super-secret-campus-pw', raw2)
        self.assertEqual(cl.load_config(str(self.cfg_path))['pw'], 'super-secret-campus-pw')

    def test_auto_login_respects_toggle_cooldown_and_fatal_block(self):
        cfg = cl.merge_config({'user': '202400000001', 'pw': 'secret-pw', 'isp': '', 'auto_login': False})
        gui.STATE['campus_net']['cfg'] = cfg

        with patch.object(gui, 'campus_ready', return_value=(False, '校园网需要认证')), \
                patch.object(cl, 'campus_login') as mock_login:
            ok, _ = gui.ensure_campus_ready(allow_auto_login=True)
            self.assertFalse(ok)
            mock_login.assert_not_called()

        # Enable auto_login -> triggers once, then respects cooldown
        gui.STATE['campus_net']['cfg']['auto_login'] = True
        gui.STATE['campus_net']['last_attempt'] = 0.0
        with patch.object(gui, 'campus_ready', side_effect=[(False, '需要认证'), (True, '可达'), (True, '可达')]), \
                patch.object(cl, 'campus_login', return_value={'ok': True, 'state': 'logged_in',
                                                               'fatal_auth': False, 'msg': '认证成功',
                                                               'venue_ready': True}) as mock_login:
            ok, _ = gui.ensure_campus_ready(allow_auto_login=True)
            self.assertTrue(ok)
            self.assertEqual(mock_login.call_count, 1)

        # Fatal auth error blocks subsequent auto retries
        gui.STATE['campus_net']['last_attempt'] = 0.0
        with patch.object(gui, 'campus_ready', return_value=(False, '需要认证')), \
                patch.object(cl, 'campus_login', return_value={'ok': False, 'state': 'auth_failed',
                                                               'fatal_auth': True, 'msg': '密码错误',
                                                               'venue_ready': False}) as mock_login:
            gui.ensure_campus_ready(allow_auto_login=True)
            self.assertTrue(gui.STATE['campus_net']['auth_blocked'])
            gui.STATE['campus_net']['last_attempt'] = 0.0
            gui.ensure_campus_ready(allow_auto_login=True)
            self.assertEqual(mock_login.call_count, 1)

    def test_manual_login_and_probe_endpoints(self):
        self.req('POST', '/api/campus-net/config', {
            'user': '202400000001', 'pw': 'secret-pw', 'isp': '', 'auto_login': False,
        })
        with patch.object(cl, 'campus_login', return_value={'ok': True, 'state': 'logged_in',
                                                            'fatal_auth': False, 'msg': '校园网认证成功，场馆已可达',
                                                            'venue_ready': True}), \
                patch.object(gui, 'campus_ready', return_value=(True, '校园网与场馆可达')):
            _, res = self.req('POST', '/api/campus-net/login', {})
        self.assertTrue(res['ok'])
        self.assertTrue(res['venue_ready'])

        with patch.object(cl, 'probe_portal', return_value={'portal_host': '10.168.6.10', 'portal_port': 801,
                                                            'wlan_user_ip': '10.60.0.210', 'venue_ready': False,
                                                            'detected_modes': ['acsetting']}):
            _, pres = self.req('POST', '/api/campus-net/probe', {})
        self.assertTrue(pres['ok'])
        self.assertEqual(pres['probe']['portal_host'], '10.168.6.10')


if __name__ == '__main__':
    unittest.main()
