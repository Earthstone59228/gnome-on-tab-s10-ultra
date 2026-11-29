#!/usr/bin/env python3
"""fake_powerprofiles.py — stand-in for power-profiles-daemon on the Galaxy Tab S10 Ultra Fedora chroot.

WHY: GNOME 50's Quick Settings shows the Power Saver / Balanced / Performance toggle only when
org.freedesktop.UPower.PowerProfiles (new name; net.hadess.PowerProfiles is the legacy one) is on the system bus.
Fedora uses tuned-ppd for that, and it can't run here (no systemd, Android kernel). This daemon owns BOTH names with
the interface copied from gnome-shell 50.5's org.freedesktop.UPower.PowerProfiles.xml and maps the profiles onto the
cpufreq / Mali devfreq limits of the MediaTek SoC.

SAFETY (user constraints 2026-11-07: no overclocking, nothing experimental)
* Only values taken from the kernel's own available-frequency tables are ever written, and NEVER above the ceiling
  Android has set (scaling_max_freq at snapshot time; the snapshot is taken each time balanced is left). Performance
  only raises the FLOOR; Power Saver only lowers the CEILING; limits a profile does not target are never written.
  Balanced writes nothing except restoring limits this daemon changed.
* Restore only touches a limit if it still holds the value this daemon wrote (Android changed it otherwise: leave it).
  A floor that reads back clamped to the current ceiling still counts as ours (cpufreq/devfreq show min<=max).
* Android's thermal/perf services may rewrite limits. A watcher notices, reapplies at most MAX_REAPPLY times per
  REAPPLY_WINDOW_S, then yields (no more fighting) until the profile changes again.
* Thermal guard: any thermal zone >= HOT_C while performance is active restores the snapshot and reports
  PerformanceDegraded="high-operating-temperature"; resumes below COOL_C.
* Crash recovery: STATE_DIR/stock.json ({"stock", "applied"}) exists only while limits are modified; start-up restores
  every limit that still holds the applied value. Single instance (STATE_DIR/lock).
* Default (no saved choice) is balanced => zero writes. On SIGTERM/SIGINT/SIGHUP, when the parent (the session runner)
  exits (PR_SET_PDEATHSIG), or when the bus names are lost, the snapshot is restored and the daemon exits.
* GPU boost (2026-11-22): the Mali devfreq governor is "dummy"; MediaTek GED picks the GPU OPP, so the devfreq floor
  barely matters. Performance therefore also lowers GED's custom_boost_gpu_freq (an OPP *index* floor: 0 = fastest,
  stock 40 = 260 MHz) to GED_PERF_BOOST_IDX (10 = 1040 MHz). That is an index into the kernel's own working OPP table,
  never above Android's ceiling; it is restored like every other knob and dropped by the thermal guard.
* Opt-outs: /usr/local/etc/no-fake-powerprofiles (not started), /usr/local/etc/powerprofiles-no-gpu (CPU only).

Env (tests): POWERPROFILES_BUS=session, POWERPROFILES_DRY_RUN=1 (log, never write), POWERPROFILES_SYSFS_ROOT=<dir>
(prefix for /sys, lets a fake tree be used), POWERPROFILES_STATE_DIR.
"""
import ctypes
import fcntl
import glob
import json
import os
import signal
import sys
import time

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib
try:
    gi.require_version("GLibUnix", "2.0")
    from gi.repository import GLibUnix
except (ValueError, ImportError):
    GLibUnix = None

DRY = os.environ.get("POWERPROFILES_DRY_RUN") == "1"
ROOT = os.environ.get("POWERPROFILES_SYSFS_ROOT", "")
STATE_DIR = os.environ.get("POWERPROFILES_STATE_DIR", "/var/lib/fake-powerprofiles")
BUS_TYPE = Gio.BusType.SESSION if os.environ.get("POWERPROFILES_BUS") == "session" else Gio.BusType.SYSTEM
NO_GPU = os.path.exists("/usr/local/etc/powerprofiles-no-gpu")

CPU_GLOB = ROOT + "/sys/devices/system/cpu/cpufreq/policy[0-9]*"
GPU_DIR = ROOT + "/sys/class/devfreq/13000000.mali"
GED_DIR = ROOT + "/sys/kernel/ged/hal"
THERMAL_GLOB = ROOT + "/sys/class/thermal/thermal_zone*/temp"

PROFILES = ("power-saver", "balanced", "performance")
# Per-cluster targets (kHz), expressed per policy dir name. Values must exist in scaling_available_frequencies.
SAVER_MAX_KHZ = {"policy0": 1200000, "policy4": 1500000, "policy7": 1500000}
PERF_MIN_KHZ = {"policy0": 1400000, "policy4": 1500000, "policy7": 1500000}
GPU_SAVER_MAX_HZ = 780000000
GPU_PERF_MIN_HZ = 520000000
GED_PERF_BOOST_IDX = 10   # GED OPP floor in performance: 1040 MHz (stack table: idx = (1300 MHz - f) / 26 MHz)

HOT_C = 80.0
COOL_C = 72.0
WATCH_S = 20
MAX_REAPPLY = 4
REAPPLY_WINDOW_S = 600
MAX_HOLDS = 32
VERSION = "0.31-fake-mtk"

IFACES = ("org.freedesktop.UPower.PowerProfiles", "net.hadess.PowerProfiles")
PATHS = {"org.freedesktop.UPower.PowerProfiles": "/org/freedesktop/UPower/PowerProfiles",
         "net.hadess.PowerProfiles": "/net/hadess/PowerProfiles"}

XML = """
<node>
  <interface name="@IFACE@">
    <method name="HoldProfile">
      <arg name="profile" type="s" direction="in"/><arg name="reason" type="s" direction="in"/>
      <arg name="application_id" type="s" direction="in"/><arg name="cookie" type="u" direction="out"/>
    </method>
    <method name="ReleaseProfile"><arg name="cookie" type="u" direction="in"/></method>
    <signal name="ProfileReleased"><arg name="cookie" type="u"/></signal>
    <property name="ActiveProfile" type="s" access="readwrite"/>
    <property name="PerformanceInhibited" type="s" access="read"/>
    <property name="PerformanceDegraded" type="s" access="read"/>
    <property name="Profiles" type="aa{sv}" access="read"/>
    <property name="Actions" type="as" access="read"/>
    <property name="ActiveProfileHolds" type="aa{sv}" access="read"/>
    <property name="Version" type="s" access="read"/>
  </interface>
</node>
"""


def log(msg):
    print("%s fake_powerprofiles: %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


def read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path):
    t = read_text(path)
    try:
        return int(t.split()[0]) if t else None
    except (ValueError, IndexError):
        return None


SETTLE_POLLS = 30
SETTLE_STEP_S = 0.05      # up to 1.5 s per write; the usual success path returns on the first read


def write_int(path, value):
    """Write one limit; returns True only if the readback matches."""
    if DRY:
        log("DRY-RUN write %s <- %d" % (path, value))
        return True
    try:
        with open(path, "w") as f:
            f.write("%d\n" % value)
    except OSError as e:
        log("write %s <- %d failed: %s" % (path, value, e))
        return False
    # On the real device (MediaTek cpufreq/GED) the new limit shows up in the readback a moment AFTER the write returns:
    # judging it immediately made a write that did land look failed, and the daemon then forgot a floor it had raised.
    back = read_int(path)
    for _ in range(0 if DRY else SETTLE_POLLS):
        if back == value:
            break
        time.sleep(SETTLE_STEP_S)
        back = read_int(path)
    if back != value:
        log("write %s <- %d did not stick (reads %s)" % (path, value, back))
        return False
    return True


def atomic_write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


def boot_id():
    return read_text("/proc/sys/kernel/random/boot_id") or ""


def max_temp_c():
    best = None
    for p in glob.glob(THERMAL_GLOB):
        v = read_int(p)
        if v is None:
            continue
        c = v / 1000.0 if abs(v) > 1000 else float(v)
        if 0 < c < 150 and (best is None or c > best):
            best = c
    return best


class Knob:
    """One writable limit: a cpufreq policy min/max or the Mali devfreq min/max."""

    def __init__(self, name, path, table, kind, scale_ok):
        self.name, self.path, self.table, self.kind = name, path, table, kind  # kind: 'min' | 'max'
        self.stock = read_int(path)  # value to restore; re-taken by snapshot() when balanced is left
        self.applied = None       # last value this daemon wrote (None = untouched)
        self.ok = self.stock is not None and scale_ok

    def current(self):
        return read_int(self.path)

    def snapshot(self):
        cur = self.current()
        self.stock = cur if cur in self.table else None    # off-table / unreadable: knob not used this time


def discover():
    knobs = {}
    for d in sorted(glob.glob(CPU_GLOB)):
        pol = os.path.basename(d)
        table = [int(x) for x in (read_text(d + "/scaling_available_frequencies") or "").split() if x.isdigit()]
        if not table:
            continue
        for kind in ("min", "max"):
            k = Knob("%s.%s" % (pol, kind), "%s/scaling_%s_freq" % (d, kind), table, kind, True)
            knobs[k.name] = k
    if not NO_GPU and os.path.isdir(GPU_DIR):
        table = [int(x) for x in (read_text(GPU_DIR + "/available_frequencies") or "").split() if x.isdigit()]
        if table:
            for kind in ("min", "max"):
                k = Knob("gpu.%s" % kind, "%s/%s_freq" % (GPU_DIR, kind), table, kind, True)
                knobs[k.name] = k
    if not NO_GPU and os.path.isfile(GED_DIR + "/custom_boost_gpu_freq"):
        count = read_int(GED_DIR + "/total_gpu_freq_level_count")
        if count and count > GED_PERF_BOOST_IDX:
            k = Knob("ged.boost", GED_DIR + "/custom_boost_gpu_freq", list(range(count)), "boost", True)
            knobs[k.name] = k
    return {n: k for n, k in knobs.items() if k.ok}


def snap_down(table, value):
    """Largest table entry <= value (None if none)."""
    c = [t for t in table if t <= value]
    return max(c) if c else None


def desired(profile, knobs):
    """Targets for the knobs `profile` changes (others: absent = not written), derived from the stock snapshot.
    Never above stock max, never a non-table value."""
    out = {}
    if profile == "power-saver":
        for n, k in knobs.items():
            if k.kind != "max" or k.stock is None:
                continue
            cap = GPU_SAVER_MAX_HZ if n.startswith("gpu.") else SAVER_MAX_KHZ.get(n.split(".")[0])
            if cap is None:
                continue
            v = snap_down(k.table, min(k.stock, cap))
            mn = knobs.get(n.replace(".max", ".min"))
            if v is not None and v < k.stock and (mn is None or (mn.stock is not None and v >= mn.stock)):
                out[n] = v
    elif profile == "performance":
        for n, k in knobs.items():
            if k.kind == "boost" and k.stock is not None:
                if GED_PERF_BOOST_IDX < k.stock:   # a lower index is a higher floor: floors only ever go up
                    out[n] = GED_PERF_BOOST_IDX
                continue
            if k.kind != "min" or k.stock is None:
                continue
            floor = GPU_PERF_MIN_HZ if n.startswith("gpu.") else PERF_MIN_KHZ.get(n.split(".")[0])
            if floor is None:
                continue
            mx = knobs.get(n.replace(".min", ".max"))
            ceiling = mx.stock if mx else floor
            if ceiling is None:
                continue
            v = snap_down(k.table, min(floor, ceiling))
            if v is not None and v > k.stock:      # floors only ever go up
                out[n] = v
    return out


class Daemon:
    def __init__(self):
        self.knobs = {}
        self.profile = "balanced"        # user's saved choice
        self.holds = {}                  # cookie -> dict(ApplicationId, Profile, Reason, sender, watch)
        self.next_cookie = 1
        self.degraded = ""
        self.deg_changed = False
        self.modified = False
        self.yielded = False
        self.reapplies = []              # monotonic timestamps
        self.conns = {}                  # iface -> connection
        self.ppid = os.getppid()
        self.done = False
        self.state_profile = os.path.join(STATE_DIR, "profile")
        self.state_stock = os.path.join(STATE_DIR, "stock.json")
        self.infos = {i: Gio.DBusNodeInfo.new_for_xml(XML.replace("@IFACE@", i)).interfaces[0] for i in IFACES}

    # ---- limits -------------------------------------------------------------------------------------------
    def recover_crash(self):
        t = read_text(self.state_stock)
        if not t:
            return
        try:
            snap = json.loads(t)
            stock, applied = snap["stock"], snap["applied"]
            if snap.get("boot") not in (None, boot_id()):    # sysfs was reset by a reboot: nothing of ours is left
                log("stale stock.json is from another boot: discarding")
                stock, applied = {}, {}
        except (ValueError, KeyError, TypeError):
            stock, applied = {}, {}
        log("stale stock.json found: restoring limits that still hold our values")
        for n, k in self.knobs.items():
            v, a = stock.get(n), applied.get(n)
            if not (isinstance(v, int) and v in k.table and isinstance(a, int)):
                continue
            k.applied = a
            if self.held(k) and k.current() != v:
                write_int(k.path, v)
            k.applied = None
        try:
            os.unlink(self.state_stock)
        except OSError:
            pass

    def held(self, k):
        """True while knob k still holds the value this daemon wrote."""
        cur = k.current()
        if cur is None or k.applied is None:
            return False
        if cur == k.applied:
            return True
        # a floor reads back clamped to the effective ceiling (thermal cap, Android max): the request is still ours
        mx = self.knobs.get(k.name[:-4] + ".max") if k.kind == "min" else None
        return mx is not None and cur < k.applied and cur == mx.current()

    def persist(self, plan=None):
        plan = plan or {}
        atomic_write(self.state_stock, json.dumps({
            "boot": boot_id(),
            "stock": {n: k.stock for n, k in self.knobs.items() if k.stock is not None},
            "applied": {n: plan.get(n, k.applied) for n, k in self.knobs.items()
                        if plan.get(n, k.applied) is not None}}))

    def effective(self):
        if self.holds:
            profs = {h["Profile"] for h in self.holds.values()}
            if "power-saver" in profs:
                return "power-saver"
            if "performance" in profs:
                return "performance"
        return self.profile

    def apply(self, profile, reason):
        """Move the knobs `profile` targets; restore (where still ours) every other knob this daemon changed."""
        if not self.knobs:
            return
        if profile != "balanced":
            for k in self.knobs.values():
                if k.applied is None:            # not ours right now: take Android's current value (floor/ceiling basis)
                    k.snapshot()
        target = desired(profile, self.knobs) if profile != "balanced" else {}
        if target:
            try:
                self.persist(target)            # written BEFORE touching anything (crash recovery)
            except OSError as e:
                log("cannot persist stock snapshot (%s): not applying" % e)
                target = {}
        restore = {}
        for n, k in self.knobs.items():
            if n in target or k.applied is None:
                continue
            if self.held(k):
                restore[n] = k.stock
            else:
                log("%s changed by Android (%s != %s): leaving it" % (n, k.current(), k.applied))
                k.applied = None
        plan = dict(restore, **target)
        for pol in sorted({k.name.split(".")[0] for k in self.knobs.values()}):
            mn, mx = self.knobs.get(pol + ".min"), self.knobs.get(pol + ".max")
            seq = [x for x in (mn, mx) if x and x.name in plan]
            if mn is None and mx is None:       # single knobs (ged.boost)
                seq = [k for k in self.knobs.values() if k.name.split(".")[0] == pol and k.name in plan]
            if len(seq) == 2 and plan[mx.name] >= (mn.current() or 0):
                seq = [mx, mn]                  # raise/keep the ceiling first, else lower the floor first
            for k in seq:
                cur, want = k.current(), plan[k.name]
                if k.name in restore:
                    if cur == want or write_int(k.path, want):
                        k.applied = None
                    continue                    # failed restore: stays applied, retried on the next refresh
                if cur == want or write_int(k.path, want):
                    k.applied = want
                    continue
                k.applied = want
                if not self.held(k):            # neither stuck nor clamped: undo whatever the write did
                    k.applied = None
                    if cur is not None and k.current() != cur:
                        write_int(k.path, cur)
        self.modified = any(k.applied is not None for k in self.knobs.values())
        try:
            if self.modified:
                self.persist()
            else:
                os.unlink(self.state_stock)
        except OSError:
            pass
        log("profile=%s (%s): %s" % (profile, reason,
            ", ".join("%s=%s" % (n, k.current()) for n, k in sorted(self.knobs.items()))))

    def refresh(self, reason):
        eff = self.effective()
        if self.degraded and eff != "performance":     # user/hold moved away from performance: nothing left to degrade
            self.degraded = ""
            self.deg_changed = True
        if self.degraded:
            eff = "balanced"
        self.yielded = False
        self.reapplies = []
        self.apply(eff, reason)

    # ---- watcher ------------------------------------------------------------------------------------------
    def watch(self):
        try:
            self.watch_once()
        except Exception as e:             # never let one bad read kill the watcher timer
            log("watcher error: %r" % (e,))
        return True

    def watch_once(self):
        if self.ppid != 1 and os.getppid() != self.ppid:   # backup for PR_SET_PDEATHSIG
            log("parent exited")
            self.shutdown()
            return
        t = max_temp_c()
        want_degrade = ""
        if t is not None and self.effective() == "performance":
            if t >= HOT_C or (self.degraded and t >= COOL_C):
                want_degrade = "high-operating-temperature"
        if want_degrade != self.degraded:
            self.degraded = want_degrade
            log("thermal guard %s (%.1f C)" % ("ENGAGED" if want_degrade else "released", t or 0))
            self.refresh("thermal")
            self.emit_changed(("PerformanceDegraded", "ActiveProfile"))
        elif self.modified and not self.yielded and not self.degraded:
            drift = [k for k in self.knobs.values() if k.applied is not None and not self.held(k)]
            if drift:
                now = time.monotonic()
                self.reapplies = [x for x in self.reapplies if now - x < REAPPLY_WINDOW_S]
                if len(self.reapplies) >= MAX_REAPPLY:
                    log("Android keeps resetting %s: yielding until the profile changes" % [k.name for k in drift])
                    self.yielded = True
                else:
                    self.reapplies.append(now)
                    log("limits reset by Android (%s): reapplying" % [k.name for k in drift])
                    self.apply(self.effective(), "reapply")

    # ---- D-Bus --------------------------------------------------------------------------------------------
    def props(self):
        return {
            "ActiveProfile": GLib.Variant("s", self.effective()),
            "PerformanceInhibited": GLib.Variant("s", ""),
            "PerformanceDegraded": GLib.Variant("s", self.degraded),
            "Profiles": GLib.Variant("aa{sv}", [{"Profile": GLib.Variant("s", p), "Driver": GLib.Variant("s", "mtk-cpufreq")}
                                                for p in PROFILES]),
            "Actions": GLib.Variant("as", []),
            "ActiveProfileHolds": GLib.Variant("aa{sv}", [
                {"ApplicationId": GLib.Variant("s", h["ApplicationId"]), "Profile": GLib.Variant("s", h["Profile"]),
                 "Reason": GLib.Variant("s", h["Reason"])} for h in self.holds.values()]),
            "Version": GLib.Variant("s", VERSION),
        }

    def get_property(self, conn, sender, path, iface, name):
        return self.props().get(name)

    def emit_changed(self, names):
        if self.deg_changed and "PerformanceDegraded" not in names:
            names = tuple(names) + ("PerformanceDegraded",)
        self.deg_changed = False
        p = self.props()
        for iface, conn in self.conns.items():
            try:
                conn.emit_signal(None, PATHS[iface], "org.freedesktop.DBus.Properties", "PropertiesChanged",
                                 GLib.Variant("(sa{sv}as)", (iface, {n: p[n] for n in names}, [])))
            except GLib.Error as e:
                log("emit failed: %s" % e)

    def set_property(self, conn, sender, path, iface, name, value):
        if name != "ActiveProfile" or value.get_string() not in PROFILES:
            return False
        new = value.get_string()
        for c, h in list(self.holds.items()):
            self.drop_hold(c, signal=True)
        self.profile = new
        try:
            atomic_write(self.state_profile, new)
        except OSError as e:
            log("cannot save profile choice: %s" % e)
        self.refresh("user")
        self.emit_changed(("ActiveProfile", "ActiveProfileHolds"))
        return True

    def drop_hold(self, cookie, signal=False):
        h = self.holds.pop(cookie, None)
        if not h:
            return
        if h.get("watch"):
            Gio.bus_unwatch_name(h["watch"])
        if signal:
            for iface, conn in self.conns.items():
                try:
                    conn.emit_signal(h["sender"], PATHS[iface], iface, "ProfileReleased", GLib.Variant("(u)", (cookie,)))
                except GLib.Error:
                    pass

    def method_call(self, conn, sender, path, iface, method, params, invocation):
        if method == "HoldProfile":
            profile, reason, app = params.unpack()
            if profile not in ("power-saver", "performance"):
                invocation.return_dbus_error("org.freedesktop.DBus.Error.InvalidArgs", "profile must be power-saver or performance")
                return
            if len(self.holds) >= MAX_HOLDS:
                invocation.return_dbus_error("org.freedesktop.DBus.Error.LimitsExceeded", "too many holds")
                return
            cookie = self.next_cookie
            self.next_cookie += 1
            watch = Gio.bus_watch_name_on_connection(conn, sender, Gio.BusNameWatcherFlags.NONE, None,
                                                     lambda c, n, ck=cookie: self.on_vanished(ck))
            self.holds[cookie] = {"ApplicationId": app[:256], "Profile": profile, "Reason": reason[:256],
                                  "sender": sender, "watch": watch}
            self.refresh("hold")
            self.emit_changed(("ActiveProfile", "ActiveProfileHolds"))
            invocation.return_value(GLib.Variant("(u)", (cookie,)))
        elif method == "ReleaseProfile":
            (cookie,) = params.unpack()
            h = self.holds.get(cookie)
            if not h or h["sender"] != sender:
                invocation.return_dbus_error("org.freedesktop.DBus.Error.InvalidArgs", "unknown cookie")
                return
            self.drop_hold(cookie)
            self.refresh("release")
            self.emit_changed(("ActiveProfile", "ActiveProfileHolds"))
            invocation.return_value(None)
        else:
            invocation.return_dbus_error("org.freedesktop.DBus.Error.UnknownMethod", method)

    def on_vanished(self, cookie):
        if cookie in self.holds:
            self.drop_hold(cookie)
            self.refresh("hold owner exited")
            self.emit_changed(("ActiveProfile", "ActiveProfileHolds"))

    # ---- lifecycle ----------------------------------------------------------------------------------------
    def start(self):
        self.knobs = discover()
        log("knobs: %s (dry_run=%s)" % (sorted(self.knobs), DRY))
        saved = read_text(self.state_profile)
        if saved in PROFILES:
            self.profile = saved
        self.recover_crash()                # stock itself is re-snapshotted by apply() whenever balanced is left
        if self.profile != "balanced":
            self.refresh("startup")
        GLib.timeout_add_seconds(WATCH_S, self.watch)

    def shutdown(self):
        if self.done:
            return False
        self.done = True
        log("shutting down: restoring snapshot")
        try:
            self.holds.clear()
            self.apply("balanced", "shutdown")
        finally:
            loop.quit()
        return False


loop = GLib.MainLoop()


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(os.path.join(STATE_DIR, "lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another instance holds %s/lock: exiting" % STATE_DIR)
        return 0
    d = Daemon()
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):    # handled by the main loop, so before any write
        (GLibUnix.signal_add if GLibUnix else GLib.unix_signal_add)(GLib.PRIORITY_DEFAULT, s, d.shutdown)
    try:                                        # restore + exit when the session runner goes away
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGTERM, 0, 0, 0)    # PR_SET_PDEATHSIG
    except (OSError, AttributeError):
        pass
    if os.getppid() != d.ppid:                  # parent died before prctl took effect
        return 0
    d.start()
    owned = []

    def make_on_bus(iface):
        def on_bus(connection, name):
            d.conns[iface] = connection
            connection.register_object(PATHS[iface], d.infos[iface], d.method_call, d.get_property, d.set_property)
            log("owning %s" % iface)
        return on_bus

    lost = set()

    def on_lost(connection, name):
        log("lost/denied bus name %s" % name)
        lost.add(name)
        if len(lost) >= len(IFACES):        # bus gone or both names taken over: nothing left to serve
            d.shutdown()

    for iface in IFACES:
        owned.append(Gio.bus_own_name(BUS_TYPE, iface, Gio.BusNameOwnerFlags.NONE, make_on_bus(iface), None, on_lost))
    loop.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
