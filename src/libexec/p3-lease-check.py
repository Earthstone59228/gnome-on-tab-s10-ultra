#!/usr/bin/python3
"""Root-only park lease validator; supervisor writes an ack only between wake calls."""
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time

DIRECTORY = Path('/proc/1/root/data/adb/tablet-park')

def alive(proc, read_stat):
    if not isinstance(proc, dict) or set(proc) != {'pid', 'start_ticks'}:
        return False
    pid, ticks = proc['pid'], proc['start_ticks']
    if type(pid) is not int or type(ticks) is not int or pid <= 1 or ticks <= 0:
        return False
    try:
        fields = read_stat(pid).rsplit(')', 1)[1].split()
        return int(fields[19]) == ticks and fields[0] not in ('Z', 'X')
    except (OSError, IndexError, ValueError):
        return False

def validate(data, boot, supervisor, now, read_stat):
    fields = {'version', 'run_id', 'boot_id', 'supervisor', 'guard', 'created_mono', 'expires_mono'}
    if not isinstance(data, dict) or set(data) != fields or data['version'] != 1:
        raise ValueError('invalid lease schema')
    if not isinstance(data['run_id'], str) or not re.fullmatch('[0-9a-f]{32}', data['run_id']):
        raise ValueError('invalid run id')
    if data['boot_id'] != boot or not isinstance(data['supervisor'], dict) or data['supervisor'].get('pid') != supervisor:
        raise ValueError('boot or supervisor mismatch')
    start, end = data['created_mono'], data['expires_mono']
    if type(start) not in (int, float) or type(end) not in (int, float):
        raise ValueError('bad timestamps')
    if not (0 <= start <= now < end and 0 < end - start <= 600):
        raise ValueError('expired or invalid interval')
    if not alive(data['supervisor'], read_stat) or not alive(data['guard'], read_stat):
        raise ValueError('process identity missing')
    return data

def read_lease(supervisor, directory=DIRECTORY):
    info = directory.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError('untrusted lease directory')
    fd = os.open(directory / 'lease.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError('untrusted lease file')
        with os.fdopen(fd, 'rb', closefd=False) as f:
            data = json.load(f)
    finally:
        os.close(fd)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    return validate(data, boot, supervisor, time.monotonic(), lambda pid: Path('/proc', str(pid), 'stat').read_text())

def acknowledge(data, watchdog_pid, directory=DIRECTORY):
    fields = Path('/proc',str(watchdog_pid),'stat').read_text().rsplit(')',1)[1].split()
    if fields[0] in ('Z','X'):
        raise ValueError('watchdog not live')
    data = dict(data, watchdog={'pid':watchdog_pid,'start_ticks':int(fields[19])},
                ack_mono=time.monotonic())
    # Directory root-only; rename makes the ack visible atomically.
    fd, name = tempfile.mkstemp(prefix='.ack-', dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w') as out:
            json.dump(data, out, sort_keys=True)
            out.write('\n')
        os.replace(name, directory / 'ack.json')
    finally:
        try: os.unlink(name)
        except FileNotFoundError: pass

def main():
    if len(sys.argv) not in (3,4) or sys.argv[1] not in ('check', 'ack'):
        return 2
    if (sys.argv[1] == 'ack') != (len(sys.argv) == 4):
        return 2
    try:
        data = read_lease(int(sys.argv[2]))
        if sys.argv[1] == 'ack': acknowledge(data, int(sys.argv[3]))
        return 0
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return 1

if __name__ == '__main__':
    raise SystemExit(main())
