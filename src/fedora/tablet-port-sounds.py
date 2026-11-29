#!/usr/bin/python3
"""Play connection sounds on kernel port events, rather than battery updates."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import time

RUNTIME = Path(os.environ.get('XDG_RUNTIME_DIR', '/run/xdg'))
WATCHER = '/root/.local/share/gnome-shell/extensions/button-dent@fedora-tab/port-watch.py'
SOUNDS = Path('/usr/share/sounds/ocean/stereo')


def direction(event):
    return 'plug' if event['added'] else 'unplug'


def main():
    lock = open(RUNTIME / 'tablet-port-sounds.lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    watcher = subprocess.Popen(['/usr/bin/python3', '-u', WATCHER], stdout=subprocess.PIPE, text=True)
    players = []
    last_direction = None
    last_time = 0
    def stop(_sig, _frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        for line in watcher.stdout:
            players[:] = [p for p in players if p.poll() is None]
            event = json.loads(line)
            if event['event'] != 'changed':
                print('Port sound watcher ready', flush=True)
                continue
            now = time.monotonic()
            current_direction = direction(event)
            # Merge cable, power-role and hub enumeration for the same plug.
            # A rapid unplug/replug still plays both distinct physical events.
            if current_direction == last_direction and now - last_time < 2:
                continue
            last_time = now
            last_direction = current_direction
            sound = SOUNDS / f'power-{current_direction}.oga'
            player = subprocess.Popen(['/usr/bin/paplay', '--device=system_sounds', '--property=media.role=event',
                                       '--property=application.name=Tablet Port Sounds', str(sound)])
            players.append(player)
            print(f'{current_direction}: immediate sound; pid={player.pid}', flush=True)
    finally:
        watcher.terminate()
        watcher.wait(timeout=3)
        for player in players:
            if player.poll() is None:
                player.terminate()
            player.wait()


if __name__ == '__main__':
    main()
