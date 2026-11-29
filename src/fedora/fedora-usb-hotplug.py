#!/usr/bin/python3
"""fedora-usb-hotplug.py (2026-11-22): event-driven USB host support for the Fedora session.

Replaces the 5 s polling loop of /data/local/tmp/usb-watch.sh (kept as a fallback).
Runs as root INSIDE the chroot, started by the GNOME supervisor with its pid; it
exits when that pid exits (pidfd, no polling).  It sleeps on kernel uevents and:

  * serial adapters (ttyACM*/ttyUSB* on a USB bus): Android's ueventd creates them
    radio:radio 0660; they are regrouped to Fedora's `dialout` (tab is a member),
    so Arduino/esptool/screen work without root.  Modem ttys are never touched
    (only nodes whose sysfs device sits under a USB device).
  * raw USB (/dev/bus/usb/BBB/DDD, libusb): ueventd's `/dev/bus/usb/*` rule does not match the nested nodes, so
    they appear root:root 0664 (tested 2026-11-22 with a phone). Each new device node (not root hubs, DDD=001) is
    regrouped to aid_usb(1018) 0660; tab is in aid_usb.
  * paired DualSense: grant Steam Input access to the registered Bluetooth
    controller's gamepad, motion and touchpad event nodes and raw HID node.
  * USB drives: vold mounts them at /mnt/media_rw/<id> in init's namespace; each
    is bind-mounted into gnome-shell's namespace at /run/media/root/<id> (shown in
    GNOME Files) and removed when vold drops it.  The block device is never
    mounted a second time.  The checks run only after block uevents (vold mounts a
    few seconds after the uevent) or, while a drive is waiting, until gnome-shell
    exists.
  * logs USB-C data-role changes and the device list on every change (ADB drops
    while an OTG device is in, so this log is how the host side learns about it).

stdout/stderr go to /data/local/tmp/usb-watch.log via the supervisor.
"""
import errno
import grp
import hashlib
import heapq
import os
from pathlib import Path
import re
import select
import socket
import stat
import subprocess
import sys
import time

NETLINK_KOBJECT_UEVENT = 15     # not exported by the socket module

R = '/data/fedora'                      # chroot root as seen from Android's namespace
MEDIA_RW = Path('/proc/1/root/mnt/media_rw')
SERIAL_RE = re.compile(r'^tty(ACM|USB)\d+$')
DRIVE_RETRIES = (1, 2, 4, 8, 15, 30)    # seconds after a block add (vold is slow)
GS_RETRY_S = 5                          # only while a drive waits for gnome-shell


def log(msg):
    print(time.strftime('%H:%M:%S'), msg, flush=True)


def parse(msg):
    fields = {}
    for part in msg.split(b'\0')[1:]:
        key, sep, value = part.partition(b'=')
        if sep:
            fields[key.decode(errors='replace')] = value.decode(errors='replace')
    return fields


# ---------------------------------------------------------------- serial nodes
try:
    DIALOUT = grp.getgrnam('dialout').gr_gid
except KeyError:
    DIALOUT = 18


def on_usb_bus(name):
    try:
        return '/usb' in os.path.realpath(f'/sys/class/tty/{name}/device')
    except OSError:
        return False


def fix_serial(name):
    path = f'/dev/{name}'
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISCHR(st.st_mode) or not on_usb_bus(name):
        return True
    if st.st_gid != DIALOUT or stat.S_IMODE(st.st_mode) != 0o660:
        os.chown(path, 0, DIALOUT)
        os.chmod(path, 0o660)
        log(f'{path}: group dialout, mode 0660')
    return True


USBDEV_RE = re.compile(r'^bus/usb/\d{3}/(\d{3})$')
USB_GID = 1018


def fix_usbdev(devname):
    m = USBDEV_RE.match(devname)
    if not m or m.group(1) == '001':          # root hubs stay root-only
        return
    path = '/dev/' + devname
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return
    if stat.S_ISCHR(st.st_mode) and (st.st_gid != USB_GID or stat.S_IMODE(st.st_mode) != 0o660):
        os.chown(path, 0, USB_GID)
        os.chmod(path, 0o660)
        log(f'{path}: group aid_usb, mode 0660')


def fix_all_usbdev():
    for p in Path('/dev/bus/usb').glob('[0-9][0-9][0-9]/[0-9][0-9][0-9]'):
        fix_usbdev(str(p.relative_to('/dev')))


def fix_all_serial():
    for p in Path('/dev').glob('tty*'):
        if SERIAL_RE.match(p.name):
            fix_serial(p.name)



# ---------------------------------------------------------------- paired controller
PAD_SYS = Path('/sys/class')
PAD_HID = re.compile(r'0005:054C:0CE6\.[0-9A-F]+')
PAD_PAIR = 'b38722ba860cb1bb960e77d9ddf3cc3bb3c6f63a258c4d1ea79e68d09677c07c'
PAD_INPUT_NAMES = {
    'DualSense Wireless Controller',
    'DualSense Wireless Controller Motion Sensors',
    'DualSense Wireless Controller Touchpad',
}


def fix_pad_node(devname, *, dry_run=False):
    if re.fullmatch(r'input/event[0-9]+', devname):
        cls = 'input'
    elif re.fullmatch(r'hidraw[0-9]+', devname):
        cls = 'hidraw'
    else:
        return
    link = PAD_SYS / cls / devname.split('/')[-1]
    try:
        device = link.resolve(strict=True)
        hid = next((p for p in device.parents if PAD_HID.fullmatch(p.name)), None)
        if hid is None:
            return
        if cls == 'input' and (device.parent / 'name').read_text().strip() not in PAD_INPUT_NAMES:
            return
        unique = next((line for line in (hid / 'uevent').read_bytes().splitlines()
                       if line.startswith(b'HID_UNIQ=')), b'')
        if not unique or hashlib.sha256(unique.partition(b'=')[2] + b'\n').hexdigest() != PAD_PAIR:
            return
        if cls == 'input':
            fix_pad_led(hid, dry_run=dry_run)
        major, minor = map(int, (device / 'dev').read_text().split(':'))
        path = '/dev/' + devname
        fd = os.open(path, os.O_PATH | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            node = os.fstat(fd)
            if not stat.S_ISCHR(node.st_mode) or node.st_rdev != os.makedev(major, minor):
                return
            if link.resolve(strict=True) != device:
                return
            if dry_run:
                log(f'{path}: paired controller, {major}:{minor}, {node.st_uid}:{node.st_gid}, {stat.S_IMODE(node.st_mode):04o}')
            elif node.st_gid != USB_GID or stat.S_IMODE(node.st_mode) != 0o660:
                pinned = f'/proc/self/fd/{fd}'
                os.chown(pinned, -1, USB_GID)
                os.chmod(pinned, 0o660)
                log(f'{path}: paired controller -> group aid_usb, mode 0660')
        finally:
            os.close(fd)
    except (FileNotFoundError, ProcessLookupError):
        pass  # A device may disappear during enumeration.
    except (OSError, ValueError) as error:
        log(f'paired controller {devname}: {error}')



def fix_pad_led(hid, *, dry_run=False):
    """Paired DualSense lightbar: let the session (aid_usb) set its colour through the
    kernel LED class (multi_intensity/brightness), so hid-playstation's own output
    reports carry the same colour instead of overwriting raw-HID writes with black."""
    for led in sorted((hid / 'leds').glob('*:rgb:indicator')):
        for attr in ('multi_intensity', 'brightness'):
            path = led / attr
            try:
                st = os.stat(path)
                if dry_run:
                    log(f'{path}: paired controller LED, {st.st_uid}:{st.st_gid}, {stat.S_IMODE(st.st_mode):04o}')
                elif st.st_gid != USB_GID or stat.S_IMODE(st.st_mode) != 0o664:
                    os.chown(path, -1, USB_GID)
                    os.chmod(path, 0o664)
                    log(f'{path}: paired controller LED -> group aid_usb, mode 0664')
            except FileNotFoundError:
                pass
            except OSError as error:
                log(f'paired controller LED {path}: {error}')

def fix_all_pads(*, dry_run=False):
    for e in Path('/dev/input').glob('event*'):
        fix_pad_node('input/' + e.name, dry_run=dry_run)
    for h in Path('/dev').glob('hidraw*'):
        fix_pad_node(h.name, dry_run=dry_run)


# ---------------------------------------------------------------- device log
def device_list():
    out = []
    for d in sorted(Path('/sys/bus/usb/devices').glob('*')):
        try:
            vid = (d / 'idVendor').read_text().strip()
            pid = (d / 'idProduct').read_text().strip()
        except OSError:
            continue
        try:
            product = (d / 'product').read_text().strip().replace(' ', '_')
        except OSError:
            product = ''
        out.append(f'{d.name}={vid}:{pid}:{product}')
    return ' '.join(out)


def data_role():
    try:
        return Path('/sys/class/typec/port0/data_role').read_text().strip()
    except OSError:
        return ''


# ---------------------------------------------------------------- drives
def gs_pid():
    me = os.stat('/')
    for comm in Path('/proc').glob('[0-9]*/comm'):
        try:
            if comm.read_text().strip() != 'gnome-shell':
                continue
            root = os.stat(comm.parent / 'root')
        except OSError:
            continue
        if (root.st_dev, root.st_ino) == (me.st_dev, me.st_ino):
            return int(comm.parent.name)
    return None


def mounted_children(parent):
    """Names of subdirectories of `parent` that are mount points.

    /proc/<pid>/mountinfo hides mounts outside the reader's root (we are
    chrooted), so compare st_dev with the parent instead; this works through
    /proc/<pid>/root for any namespace."""
    try:
        base = os.stat(parent).st_dev
        entries = list(os.scandir(parent))
    except OSError:
        return set()
    out = set()
    for e in entries:
        try:
            if e.is_dir(follow_symlinks=False) and os.stat(e.path).st_dev != base:
                out.add(e.name)
        except OSError:
            pass
    return out


def vold_drives():
    return mounted_children(MEDIA_RW)


def gs_binds(gs):
    return mounted_children(f'/proc/{gs}/root/run/media/root')


def in_gs(gs, script):
    return subprocess.run(['nsenter', '-t', str(gs), '-m', '--', '/system/bin/sh', '-c', script],
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=30)


def sync_drives():
    """Make gnome-shell's binds match vold's mounts.  True if a drive is waiting for gnome-shell."""
    drives = vold_drives()
    gs = gs_pid()
    if gs is None:
        return bool(drives)
    prefix = f'{R}/run/media/root/'
    bound = gs_binds(gs)
    for i in sorted(drives - bound):
        target = prefix + i
        r = in_gs(gs, f"mkdir -p '{target}' && mount --bind '/proc/1/root/mnt/media_rw/{i}' '{target}'")
        log(f'drive {i}: shown in GNOME at /run/media/root/{i}' if r.returncode == 0
            else f'drive {i}: bind failed: {r.stderr.strip()}')
    for i in sorted(bound - drives):
        target = prefix + i
        in_gs(gs, f"sync; umount -l '{target}'; rmdir '{target}'")
        log(f'drive {i}: removed')
    return False


# ---------------------------------------------------------------- main loop
def open_uevents():
    sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_KOBJECT_UEVENT)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
    sock.bind((0, 1))
    sock.setblocking(False)
    return sock


def main():
    sup = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else None
    try:
        with open('/proc/self/oom_score_adj', 'w') as f:
            f.write('0')
    except OSError:
        pass
    sup_fd = None
    if sup:
        try:
            sup_fd = os.pidfd_open(sup)
        except ProcessLookupError:
            log(f'supervisor {sup} already gone')
            return
    sock = open_uevents()
    log(f'usb-hotplug started (supervisor {sup}, event-only)')

    timers = []                      # heap of (deadline, kind, arg)
    def at(delay, kind, arg=None):
        heapq.heappush(timers, (time.monotonic() + delay, kind, arg))

    role = data_role()
    log(f'USB-C data role: {role}')
    devs = device_list()
    log(f'USB devices: {devs or "none"}')
    fix_all_serial()
    fix_all_usbdev()
    fix_all_pads()
    if sync_drives():
        at(GS_RETRY_S, 'drives')

    watch = [sock] + ([sup_fd] if sup_fd is not None else [])
    while True:
        timeout = max(0.0, timers[0][0] - time.monotonic()) if timers else None
        ready, _, _ = select.select(watch, [], [], timeout)
        if sup_fd is not None and sup_fd in ready:
            break
        if sock in ready:
            usb_changed = False
            while True:
                try:
                    f = parse(sock.recv(65536))
                except BlockingIOError:
                    break
                except OSError as e:
                    if e.errno != errno.ENOBUFS:
                        raise
                    usb_changed = True           # lost events: resync everything
                    at(0.3, 'serial-all')
                    at(0.3, 'usbdev-all')
                    at(0.5, 'pads-all')
                    at(1, 'drives')
                    continue
                sub, action = f.get('SUBSYSTEM'), f.get('ACTION')
                if sub == 'typec':
                    at(0.2, 'role')
                elif sub == 'usb' and f.get('DEVTYPE') == 'usb_device' and action in ('add', 'remove'):
                    if action == 'add' and f.get('DEVNAME'):
                        # after ueventd has created and chowned the node
                        at(0.3, 'usbdev', f['DEVNAME'])
                        at(1.5, 'usbdev', f['DEVNAME'])
                    usb_changed = True
                elif sub in ('input', 'hidraw') and action == 'add' and re.match(r'^(input/event|hidraw)\d+$', f.get('DEVNAME', '')):
                    # ueventd creates the node first; sibling nodes (motion/touchpad) may appear a bit later
                    at(0.3, 'pad', f['DEVNAME'])
                    at(1.5, 'pad', f['DEVNAME'])
                elif sub == 'tty' and action == 'add' and SERIAL_RE.match(f.get('DEVNAME', '')):
                    # Let ueventd create and chown the node first, then regroup it.
                    at(0.3, 'serial', f['DEVNAME'])
                    at(1.5, 'serial', f['DEVNAME'])
                elif sub == 'block' and '/usb' in f.get('DEVPATH', ''):
                    if action == 'add':
                        for d in DRIVE_RETRIES:
                            at(d, 'drives')
                    elif action == 'remove':
                        at(0.2, 'drives')
                        at(2, 'drives')
            if usb_changed:
                at(0.5, 'devlog')
        now = time.monotonic()
        due = set()
        while timers and timers[0][0] <= now:
            _, kind, arg = heapq.heappop(timers)
            due.add((kind, arg))
        for kind, arg in sorted(due, key=lambda k: (k[0], k[1] or '')):
            try:
                if kind == 'role':
                    new = data_role()
                    if new != role:
                        role = new
                        log(f'USB-C data role: {role}')
                elif kind == 'devlog':
                    new = device_list()
                    if new != devs:
                        devs = new
                        nodes = ' '.join(sorted(str(p) for p in Path('/dev').glob('tty*')
                                                if SERIAL_RE.match(p.name)))
                        log(f'USB devices: {devs or "none"}')
                        log(f'  serial nodes: {nodes or "none"}')
                elif kind == 'serial':
                    fix_serial(arg)
                elif kind == 'serial-all':
                    fix_all_serial()
                elif kind == 'usbdev':
                    fix_usbdev(arg)
                elif kind == 'usbdev-all':
                    fix_all_usbdev()
                elif kind == 'pad':
                    fix_pad_node(arg)
                elif kind == 'pads-all':
                    fix_all_pads()
                elif kind == 'drives':
                    if sync_drives() and not any(k == 'drives' for _, k, _ in timers):
                        at(GS_RETRY_S, 'drives')
            except Exception as e:      # never let one bad device kill the watcher
                log(f'{kind} {arg or ""}: {e!r}')

    # Supervisor gone: take the binds down with the session.
    gs = gs_pid()
    if gs is not None:
        for i in gs_binds(gs):
            in_gs(gs, f"umount -l '{R}/run/media/root/{i}'")
    log('usb-hotplug exiting')


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--probe-pads']:
            fix_all_pads(dry_run=True)
        else:
            main()
    except KeyboardInterrupt:
        pass
