#!/usr/bin/python3
"""One selected output for all playback; supervised on-demand Android speaker transport."""
import fcntl
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import time

PACTL = '/usr/bin/pactl'
STOP = False

def call(*args):
    return subprocess.run([PACTL, *map(str, args)], check=True, capture_output=True,
                          text=True, timeout=4).stdout.strip()

def query(kind):
    return json.loads(call('-f', 'json', 'list', kind))

def physical(s):
    return s['name'] == 'bridge' or s['name'].startswith('btd_a2dp_')

def volume(s):
    return {'volume': [v['value'] for v in s['volume'].values()], 'mute': s['mute']}

def destination(names, previous, default):
    added = sorted(n for n in names - previous if n.startswith('btd_a2dp_'))
    if added:
        return added[-1]
    return default if default in names else 'bridge'

class Output:
    def __init__(self):
        self.path = Path.home() / '.local/state/tablet-audio/outputs.json'
        try:
            self.saved = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.saved = {}
        self.previous = {}
        self.seen = {}
        self.capture = self.playback = None
        self.last_active = 0
        self.retry = 0

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.saved, indent=2) + '\n')
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def stop_transport(self):
        for child in (self.capture, self.playback):
            if child is not None:
                if child.poll() is None:
                    child.kill()
                child.wait()
        self.capture = self.playback = None

    def transport(self, active):
        now = time.monotonic()
        if active:
            self.last_active = now
        if self.capture and (self.capture.poll() is not None or self.playback.poll() is not None):
            print('speaker transport exited; retrying', flush=True)
            self.stop_transport()
            self.retry = now + 3
        if active and self.capture is None and now >= self.retry:
            self.capture = subprocess.Popen(['/usr/bin/parec', '-d', 'bridge.monitor',
                '--property=node.dont-move=true', '--property=node.dont-reconnect=true',
                '--rate=48000', '--format=s16le', '--channels=2', '--latency-msec=30'],
                stdout=subprocess.PIPE, start_new_session=True)
            try:
                self.playback = subprocess.Popen(['/usr/bin/pacat', '-s', 'tcp:127.0.0.1:4713',
                    '-d', 'AAudio_sink', '--rate=48000', '--format=s16le', '--channels=2',
                    '--latency-msec=40'], stdin=self.capture.stdout, start_new_session=True)
            except BaseException:
                self.stop_transport()
                raise
            self.capture.stdout.close()
            print('speaker transport started', flush=True)
        elif not active and self.capture and now - self.last_active > 5:
            self.stop_transport()
            print('speaker transport idle', flush=True)

    def reconcile(self):
        sinks = {s['name']: s for s in query('sinks') if physical(s)}
        names = set(sinks)
        if 'bridge' not in names:
            raise RuntimeError('speaker sink missing')
        unchanged = {n for n in names if self.previous.get(n) == sinks[n]['index']}
        changed = False
        for name, s in sinks.items():
            if name not in unchanged and name in self.saved:
                state = self.saved[name]
                call('set-sink-volume', name, *state['volume'])
                call('set-sink-mute', name, int(state['mute']))
                self.seen[name] = state
            else:
                state = volume(s)
                if self.saved.get(name) != state:
                    self.saved[name] = state
                    changed = True
                self.seen[name] = state
        if changed:
            self.save()
        selected = destination(names, unchanged, call('get-default-sink'))
        self.previous = {n: s['index'] for n, s in sinks.items()}
        if call('get-default-sink') != selected:
            call('set-default-sink', selected)
            print('selected ' + selected, flush=True)
        inputs = query('sink-inputs')
        for item in inputs:
            p = item.get('properties', {})
            # Passive graph plumbing must never become a feedback connection.
            if str(p.get('node.passive', '')).lower() == 'true':
                continue
            if item['sink'] != sinks[selected]['index']:
                if call('get-default-sink') != selected:
                    return
                call('move-sink-input', item['index'], selected)
                print('moved %s to %s' % (item['index'], selected), flush=True)
        # Refresh after moves: only actual speaker playback starts the transport.
        inputs = query('sink-inputs')
        active = any(i['sink'] == sinks['bridge']['index'] and not i.get('corked', True)
                     and str(i.get('properties', {}).get('node.passive', '')).lower() != 'true'
                     for i in inputs)
        self.transport(active)

def stop(*_):
    global STOP
    STOP = True

def main():
    lock = open(Path(os.environ['XDG_RUNTIME_DIR']) / 'tablet-audio-output-follow.lock', 'a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    output = Output()
    try:
        while not STOP:
            child = subprocess.Popen([PACTL, 'subscribe'], stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, bufsize=0)
            selector = selectors.DefaultSelector()
            selector.register(child.stdout, selectors.EVENT_READ)
            os.set_blocking(child.stdout.fileno(), False)
            due = 0
            try:
                while not STOP and child.poll() is None:
                    if time.monotonic() >= due:
                        try:
                            output.reconcile()
                        except (OSError, ValueError, KeyError, subprocess.SubprocessError, RuntimeError) as e:
                            print('audio reconcile: ' + str(e), flush=True)
                        due = time.monotonic() + 2
                    for key, _ in selector.select(min(0.5, max(0, due - time.monotonic()))):
                        data = os.read(key.fd, 65536)
                        if any(x in data for x in (b'on sink ', b'on sink-input ', b'on server ')):
                            due = min(due, time.monotonic() + 0.15)
            finally:
                selector.close()
                child.kill() if child.poll() is None else None
                child.wait()
                child.stdout.close()
            if not STOP:
                time.sleep(1)
    finally:
        output.stop_transport()

if __name__ == '__main__':
    main()
