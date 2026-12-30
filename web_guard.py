"""Single-instance Termux supervisor for the local booking GUI."""
import http.client
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

from recovery import STATE_DIR

BOOT_FILE = Path.home() / '.termux' / 'boot' / '90-court-web'


def setup_if_requested(script):
    request = Path(script).with_name('web-boot.request')
    if not request.is_file() or os.environ.get('PREFIX') != '/data/data/com.termux/files/usr':
        return
    try:
        if request.read_text(encoding='utf-8').strip() == 'install-court-web-boot':
            install_boot(script)
            request.unlink()
    except (OSError, RuntimeError) as exc:
        print('开机脚本安装失败，仍可手动运行，请检查 Termux 权限和同名文件', type(exc).__name__)


def install_boot(script):
    import shlex
    marker = '# court-web managed boot entry'
    if BOOT_FILE.exists() and marker not in BOOT_FILE.read_text(encoding='utf-8'):
        raise RuntimeError('启动文件重名，已保留原文件')
    BOOT_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = ['#!/data/data/com.termux/files/usr/bin/sh', marker,
            'export PREFIX=/data/data/com.termux/files/usr',
            'export PATH="$PREFIX/bin:$PATH"', 'export HOME=/data/data/com.termux/files/home',
            'app=' + shlex.quote(os.path.abspath(script)),
            'n=0', 'while [ ! -r "$app" ] && [ "$n" -lt 30 ]; do sleep 2; n=$((n+1)); done',
            'exec "$PREFIX/bin/python" "$app" --boot']
    tmp = BOOT_FILE.parent.parent / '.court-web-boot.tmp'
    tmp.write_bytes(('\n'.join(body) + '\n').encode())
    tmp.chmod(0o700)
    os.replace(tmp, BOOT_FILE)
    print('已安装开机入口', BOOT_FILE)


def healthy(port, generation=None):
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=4)
    try:
        conn.request('GET', '/api/health')
        info = json.loads(conn.getresponse().read())
        return (info['service'] == 'court-web' and info['ok']
                and (generation is None or info['generation'] == generation))
    except Exception:
        return False
    finally:
        conn.close()


def acquire(lock):
    try:
        if os.name == 'posix':
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def stop(proc):
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def supervise(script, port, browser, boot=False, interval=30):
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE_DIR / 'supervisor.lock').open('a+b') as lock:
        if not acquire(lock) or healthy(port):
            print('服务已启动或正在启动')
            if not boot:
                browser()
            return
        if os.environ.get('PREFIX', '').startswith('/data/data/com.termux/'):
            try:
                subprocess.run(['termux-wake-lock'], timeout=10, check=False)
            except (OSError, subprocess.TimeoutExpired):
                print('未能取得唤醒锁，请检查 Termux 设置')
        restarts = 0
        delay = 2
        proc = None
        def shutdown(signum, frame):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, shutdown)
        try:
            while True:
                started = time.monotonic()
                args = [sys.executable, script, '--worker']
                if restarts or boot:
                    args.append('--no-browser')
                generation = str(time.time_ns())
                proc = subprocess.Popen(args, env=dict(os.environ, COURT_RESTARTS=str(restarts),
                                                       COURT_GENERATION=generation))
                failures = 0
                while True:
                    try:
                        proc.wait(timeout=interval)
                        break
                    except subprocess.TimeoutExpired:
                        failures = 0 if healthy(port, generation) else failures + 1
                        if failures >= 3:
                            print('连续三次健康检查失败，重启本服务', flush=True)
                            stop(proc)
                            break
                if proc.returncode == 98:
                    print('端口已占用，停止启动，未干预其他进程')
                    return
                restarts += 1
                if time.monotonic() - started > 180:
                    delay = 2
                print('服务退出，%d 秒后重启（第 %d 次）' % (delay, restarts), flush=True)
                time.sleep(delay)
                delay = min(60, delay * 2)
        except KeyboardInterrupt:
            print('已手动停止本次服务')
        finally:
            stop(proc)
