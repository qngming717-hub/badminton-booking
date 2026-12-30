"""Exercise a real supervisor and a disposable, offline HTTP worker."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

WRAPPER = """
import os, sys, threading, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import gui, web_guard
gui.PORT = int(sys.argv[2])
gui.ACCOUNTS_FILE = 'unused-accounts'
gui.PLAN_FILE = 'unused-plan'
gui.campus_ready = lambda: (True, 'mock')
gui.api_get = lambda *a,**kw: (_ for _ in ()).throw(RuntimeError('offline'))
gui.urllib.request.urlopen = lambda *a,**kw: (_ for _ in ()).throw(RuntimeError('offline'))
if '--worker' not in sys.argv:
    web_guard.supervise(__file__, gui.PORT, lambda:None, boot=True, interval=0.3)
else:
    def signal_loop():
        while True:
            if Path('crash').exists():
                Path('crash').unlink()
                os._exit(7)
            if Path('exit').exists():
                os._exit(98)
            time.sleep(.05)
    threading.Thread(target=signal_loop, daemon=True).start()
    if os.getenv('COURT_RESTARTS') == '1':
        while True:
            time.sleep(.1)
    gui.main()
"""


def demo(folder):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    path = folder / 'offline.py'
    code = WRAPPER.replace('sys.argv[1]', repr(str(Path(__file__).resolve().parent.parent)))
    code = code.replace('sys.argv[2]', str(port))
    path.write_text(code, encoding='utf8')
    env = dict(os.environ, USERPROFILE=str(folder), HOME=str(folder), PREFIX=str(folder), PYTHONUTF8='1')
    def launch():
        return subprocess.Popen([sys.executable, str(path)], cwd=folder, env=env)
    return launch, 'http://127.0.0.1:%d' % port


def wait_healthy(url, count):
    deadline = time.monotonic() + 18
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url + '/api/health', timeout=1) as f:
                result = json.load(f)
            if result['ok'] and result['restarts'] == count:
                return result
        except OSError:
            pass
        time.sleep(.1)
    raise AssertionError('Worker did not become healthy')


class SupervisorTest(unittest.TestCase):
    def test_crash_unresponsive_then_restart_and_single_instance(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            launch, url = demo(folder)
            parent = launch()
            try:
                initial = wait_healthy(url, 0)
                self.assertTrue(initial['supervised'])
                time.sleep(1.4)
                self.assertEqual(initial['pid'], wait_healthy(url, 0)['pid'])
                other = launch()
                self.assertEqual(other.wait(timeout=5), 0)
                self.assertEqual(initial['pid'], wait_healthy(url, 0)['pid'])
                (folder / 'crash').touch()
                restored = wait_healthy(url, 2)
                self.assertNotEqual(initial['pid'], restored['pid'])
                time.sleep(1.4)
                self.assertEqual(restored['pid'], wait_healthy(url, 2)['pid'])
            finally:
                (folder / 'exit').touch()
                parent.wait(timeout=12)


if __name__ == '__main__':
    unittest.main()
