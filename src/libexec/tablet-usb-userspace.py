import fcntl
import glob
import os
import stat
import time

lock = os.open('/run/tablet-usb-userspace.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit(0)
while True:
    for path in glob.glob('/dev/bus/usb/[0-9]*/*'):
        try:
            info = os.lstat(path)
            if not stat.S_ISCHR(info.st_mode) or os.major(info.st_rdev) != 189:
                continue
            if info.st_gid != 41000:
                os.chown(path, -1, 41000, follow_symlinks=False)
            if info.st_mode & 0o060 != 0o060:
                os.chmod(path, stat.S_IMODE(info.st_mode) | 0o060)
        except FileNotFoundError:
            pass
        except OSError as error:
            print(f'{path}: {error}', flush=True)
    time.sleep(0.5)
