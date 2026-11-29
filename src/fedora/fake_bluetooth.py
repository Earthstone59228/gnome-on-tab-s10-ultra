#!/usr/bin/env python3
"""fake_bluetooth.py — GNOME's Bluetooth UI (quick-settings toggle, Settings > Bluetooth, top-bar indicator) backed
by ANDROID's Bluetooth, on the Galaxy Tab S10 Ultra Fedora session (2026-09-27).

WHY: Android owns the Bluetooth controller; BlueZ must never run here (kernel-panic hazard, doc 00 hard rules), and
gsd-rfkill is deliberately not started (it writes radio state; Android airplane mode flipped once). Without both,
gnome-shell hides its Bluetooth toggle (bluetooth.js `available` = Rfkill BluetoothHasAirplaneMode) and lists no
devices. This daemon serves the two D-Bus APIs GNOME reads, with Android as the only source of truth:

  system bus  org.bluez                       (interfaces pinned to gnome-bluetooth 47.2 lib/bluetooth-client.xml)
      /                        org.freedesktop.DBus.ObjectManager
      /org/bluez               org.bluez.AgentManager1   (accepted, no-op: pairing happens in Android)
      /org/bluez/hci0          org.bluez.Adapter1        Powered <-> Android Bluetooth on/off
      /org/bluez/hci0/dev_*    org.bluez.Device1         Android's bonded devices, Paired=True, live Connected
  session bus org.gnome.SettingsDaemon.Rfkill (interface pinned to gnome-shell 50.4 data/dbus-interfaces)
      BluetoothHasAirplaneMode=True, BluetoothAirplaneMode = !Android-BT-on; airplane mode itself is NOT offered
      (HasAirplaneMode=False) and never touched.

Android side = android-bridge.sh whitelisted requests only: bt-list (read-only dumpsys), bt-on / bt-off (the same
`cmd bluetooth_manager enable|disable` the android-bt app already uses). Nothing here opens /dev/rfkill, starts
bluetoothd, or touches Android settings.
LIMITS: Connect/Disconnect/Pair of a specific device are NOT possible from Android's shell (`cmd bluetooth_manager` has
only enable/disable) -> org.bluez.Error.NotSupported; connect/pair in Android, GNOME shows the live state. Samsung's
dumpsys masks the first 4 MAC bytes, so addresses show as XX:XX:XX:XX:ab:cd.
Opt-out: /usr/local/etc/no-fake-bluetooth (checked by the runner). Log: /fake-bluetooth.log
Env (tests only): FAKE_BT_BUS=session puts org.bluez on the session bus; FAKE_BT_BRIDGE=<file.py> replaces android-bt.

2026-11-14 (b4) BACKEND SWITCH: when btd (Linux Bluetooth mode, /run/btd.sock answers status ready=true) is running,
the SAME D-Bus surface is backed by btd instead of Android: real adapter address, StartDiscovery/StopDiscovery -> btd
scan, Device1 objects from btd's devices/events (Pair/Connect/Disconnect/RemoveDevice -> btd), Agent1 forwarding
(numeric-compare confirmation and passkey display go to the Agent1 gnome-control-center registered; no agent ->
btd's built-in auto-accept for pairings WE start). While btd owns the chip, NOTHING is sent to the Android bridge
and Powered / airplane-mode writes are ignored (Android bt-on would fight btd for the node). btd disappearing
mid-session -> the Android view again (state unknown until the next bt-list), no crash. With btd absent every code
path below is the unchanged Android backend. Env (tests only): FAKE_BT_BTD_SOCK=<path> replaces /run/btd.sock.
"""
import importlib.machinery
import importlib.util
import os
import json
import queue
import socket
import sys
import threading

import gi
gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

POLL_S = 30             # steady-state poll (one dumpsys, ~140 ms Android-side); 2026-10-04 power: was 10
FAST_POLL_S = 1.5       # after a toggle, until the state settles or FAST_WINDOW_S passes
FAST_WINDOW_S = 15
HIDDEN_NAMES = ("SPEN",)   # Samsung's internal S Pen LE link: always "connected", not a user device
ADAPTER = "/org/bluez/hci0"
BTD_SOCK = os.environ.get("FAKE_BT_BTD_SOCK", "/run/btd.sock")
PROBE_S = float(os.environ.get("FAKE_BT_PROBE_S", "3"))     # android backend: look for btd this often (a stat()
BTD_POLL_S = float(os.environ.get("FAKE_BT_POLL_S", "10"))  # btd backend: status + devices refresh / stale expiry
# fixbatch-20261120 scan filter: hide scan noise (unpaired/unconnected, no name, not a HID/audio/phone-ish device,
# or very weak). Opt-out: touch /usr/local/etc/no-bt-scan-filter. RSSI floor: number in /usr/local/etc/bt-scan-rssi-floor.
SCAN_FILTER_OFF = "/usr/local/etc/no-bt-scan-filter"
SCAN_FILTER_RSSI = "/usr/local/etc/bt-scan-rssi-floor"
STALE_UNPAIRED_S = 180   # unpaired, unconnected devices not heard for this long disappear (BlueZ does ~3 min)
SCAN_SECONDS = 120       # one btd scan request; re-armed while a client still wants discovery
HID_UUID = "00001124-0000-1000-8000-00805f9b34fb"
A2DP_SINK_UUID = "0000110b-0000-1000-8000-00805f9b34fb"      # b5: btd streams A2DP to it (btd_a2dp.py)
AGENT_IFACE = "org.bluez.Agent1"

BLUEZ_XML = """
<node>
  <interface name="org.freedesktop.DBus.ObjectManager">
    <method name="GetManagedObjects"><arg name="objects" type="a{oa{sa{sv}}}" direction="out"/></method>
    <signal name="InterfacesAdded"><arg name="object" type="o"/><arg name="interfaces" type="a{sa{sv}}"/></signal>
    <signal name="InterfacesRemoved"><arg name="object" type="o"/><arg name="interfaces" type="as"/></signal>
  </interface>
  <interface name="org.bluez.AgentManager1">
    <method name="RegisterAgent"><arg name="agent" type="o" direction="in"/><arg name="capability" type="s" direction="in"/></method>
    <method name="UnregisterAgent"><arg name="agent" type="o" direction="in"/></method>
    <method name="RequestDefaultAgent"><arg name="agent" type="o" direction="in"/></method>
  </interface>
  <interface name="org.bluez.Adapter1">
    <method name="StartDiscovery"/>
    <method name="StopDiscovery"/>
    <method name="RemoveDevice"><arg name="device" type="o" direction="in"/></method>
    <method name="SetDiscoveryFilter"><arg name="properties" type="a{sv}" direction="in"/></method>
    <property name="Address" type="s" access="read"/>
    <property name="AddressType" type="s" access="read"/>
    <property name="Name" type="s" access="read"/>
    <property name="Alias" type="s" access="readwrite"/>
    <property name="Class" type="u" access="read"/>
    <property name="Powered" type="b" access="readwrite"/>
    <property name="PowerState" type="s" access="read"/>
    <property name="Discoverable" type="b" access="readwrite"/>
    <property name="DiscoverableTimeout" type="u" access="readwrite"/>
    <property name="Pairable" type="b" access="readwrite"/>
    <property name="PairableTimeout" type="u" access="readwrite"/>
    <property name="Discovering" type="b" access="read"/>
    <property name="UUIDs" type="as" access="read"/>
    <property name="Modalias" type="s" access="read"/>
  </interface>
  <interface name="org.bluez.Device1">
    <method name="Disconnect"/>
    <method name="Connect"/>
    <method name="ConnectProfile"><arg name="UUID" type="s" direction="in"/></method>
    <method name="DisconnectProfile"><arg name="UUID" type="s" direction="in"/></method>
    <method name="Pair"/>
    <method name="CancelPairing"/>
    <property name="Address" type="s" access="read"/>
    <property name="AddressType" type="s" access="read"/>
    <property name="Name" type="s" access="read"/>
    <property name="Alias" type="s" access="readwrite"/>
    <property name="Class" type="u" access="read"/>
    <property name="Appearance" type="q" access="read"/>
    <property name="Icon" type="s" access="read"/>
    <property name="RSSI" type="n" access="read"/>
    <property name="Paired" type="b" access="read"/>
    <property name="Bonded" type="b" access="read"/>
    <property name="Trusted" type="b" access="readwrite"/>
    <property name="Blocked" type="b" access="readwrite"/>
    <property name="LegacyPairing" type="b" access="read"/>
    <property name="Connected" type="b" access="read"/>
    <property name="ServicesResolved" type="b" access="read"/>
    <property name="UUIDs" type="as" access="read"/>
    <property name="Modalias" type="s" access="read"/>
    <property name="Adapter" type="o" access="read"/>
  </interface>
</node>
"""

RFKILL_XML = """
<node>
  <interface name="org.gnome.SettingsDaemon.Rfkill">
    <property name="AirplaneMode" type="b" access="readwrite"/>
    <property name="HasAirplaneMode" type="b" access="read"/>
    <property name="HardwareAirplaneMode" type="b" access="read"/>
    <property name="BluetoothAirplaneMode" type="b" access="readwrite"/>
    <property name="BluetoothHasAirplaneMode" type="b" access="read"/>
    <property name="BluetoothHardwareAirplaneMode" type="b" access="readwrite"/>
    <property name="ShouldShowAirplaneMode" type="b" access="read"/>
  </interface>
</node>
"""
RFKILL_PATH = "/org/gnome/SettingsDaemon/Rfkill"
RFKILL_IFACE = "org.gnome.SettingsDaemon.Rfkill"


def log(msg):
    print("[fake-bluetooth] %s" % msg, flush=True)


def load_bridge():
    """android-bt's request() (file-drop RPC to android-bridge.sh), loaded the same way android-camera does."""
    ldr = importlib.machinery.SourceFileLoader("android_bt", os.environ.get("FAKE_BT_BRIDGE", "/usr/local/bin/android-bt"))
    spec = importlib.util.spec_from_loader("android_bt", ldr)
    mod = importlib.util.module_from_spec(spec)
    ldr.exec_module(mod)
    return mod


def icon_for_class(cod):
    """Bluetooth Class of Device -> freedesktop icon name (major class bits 8-12, minor bits 2-7)."""
    major = (cod >> 8) & 0x1F
    minor = (cod >> 2) & 0x3F
    if major == 1:
        return "computer"
    if major == 2:
        return "phone"
    if major == 4:
        return "audio-headphones" if minor in (1, 2, 6) else "audio-card"
    if major == 5:
        if minor & 0x10:
            return "input-keyboard"
        if minor & 0x20:
            return "input-mouse"
        if (minor & 0x0F) in (1, 2):
            return "input-gaming"
        return "input-tablet"
    return "bluetooth"


def parse_list(text):
    """bt-list reply -> (state, adapter_addr, adapter_name, {path: dev}). Same-named entries (e.g. a dual-mode
    headset bonded as LE + BR/EDR) are merged; Connected is OR-ed."""
    state, addr, name, by_name = None, "00:00:00:00:00:00", "Android", {}
    for line in text.splitlines():
        parts = line.split(" ", 1)
        if len(parts) != 2:
            continue
        key, rest = parts
        if key == "state":
            state = rest.strip()
        elif key == "adapter":
            addr = rest.strip()
        elif key == "adaptername":
            name = rest.strip()
        elif key == "dev":
            f = rest.split(" ", 3)
            if len(f) != 4 or len(f[0]) != 17:
                continue
            daddr, conn, cod_s, dname = f[0], f[1] == "1", f[2], f[3].strip()
            if not dname or dname.startswith(HIDDEN_NAMES):
                continue
            try:
                cod = int(cod_s, 16)
            except ValueError:
                cod = 0
            if dname in by_name:
                by_name[dname]["connected"] = by_name[dname]["connected"] or conn
                continue
            by_name[dname] = {"address": daddr, "name": dname, "connected": conn, "class": cod}
    devs, used = {}, set()
    for d in by_name.values():
        base = ADAPTER + "/dev_" + d["address"].replace(":", "_")
        path, i = base, 2
        while path in used:
            path, i = "%s_%d" % (base, i), i + 1
        used.add(path)
        devs[path] = d
    return state, addr, name, devs


def icon_for_appearance(appearance):
    """GAP appearance (category = value >> 6) -> freedesktop icon name, like BlueZ's gap_appearance_to_icon."""
    return {0x03C1: "input-keyboard", 0x03C2: "input-mouse", 0x03C3: "input-gaming", 0x03C4: "input-gaming",
            0x03C5: "input-tablet"}.get(appearance) or \
        {0x0001: "phone", 0x0002: "computer", 0x000F: "input-keyboard"}.get(appearance >> 6)


class BtdLink:
    """Client side of btd's control socket (JSON lines). `call` is one blocking request (use it from a worker
    thread); `start` opens the long-lived events stream and the pairing-agent channel, delivering their lines to
    the GLib main loop via idle_add. on_lost fires (once) when the events stream ends."""

    def __init__(self, on_event, on_lost, on_agent):
        self.on_event, self.on_lost, self.on_agent = on_event, on_lost, on_agent
        self.stopped = False
        self.socks = []
        self.agent_sock = None
        self.agent_lock = threading.Lock()

    @staticmethod
    def call(payload, timeout=10):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(BTD_SOCK)
            sock.sendall((json.dumps(dict(payload, id=1)) + "\n").encode())
            line = sock.makefile("rb").readline()
        finally:
            sock.close()
        if not line:
            raise OSError("btd closed the connection")
        return json.loads(line)

    def start(self):
        threading.Thread(target=self._events, daemon=True).start()
        threading.Thread(target=self._agent, daemon=True).start()

    def stop(self):
        self.stopped = True
        for sock in list(self.socks):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _open(self, command):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5)
        sock.connect(BTD_SOCK)
        self.socks.append(sock)
        stream = sock.makefile("rb")
        sock.sendall((json.dumps({"id": 1, "cmd": command}) + "\n").encode())
        ack = json.loads(stream.readline())
        sock.settimeout(None)
        return sock, stream, ack

    def _events(self):
        try:
            sock, stream, ack = self._open("events")
            if not ack.get("ok"):
                return
            for line in stream:
                GLib.idle_add(self.on_event, self, json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            if not self.stopped:
                GLib.idle_add(self.on_lost, self)

    def _agent(self):
        while not self.stopped:
            try:
                sock, stream, ack = self._open("agent")
                if not ack.get("ok"):
                    return                          # btd without agent support: built-in auto-accept stays
                self.agent_sock = sock
                for line in stream:
                    GLib.idle_add(self.on_agent, self, json.loads(line))
            except (OSError, ValueError):
                pass
            self.agent_sock = None
            for _ in range(10):                     # re-register after a btd restart / hiccup
                if self.stopped:
                    return
                threading.Event().wait(0.5)

    def agent_reply(self, req, **fields):
        sock = self.agent_sock
        if sock is None:
            return
        with self.agent_lock:
            try:
                sock.sendall((json.dumps(dict(fields, cmd="agent_reply", req=req)) + "\n").encode())
            except OSError:
                pass


class Service:
    def __init__(self, bridge):
        self.bridge = bridge
        self.sys_conn = None
        self.ses_conn = None
        self.state = None           # Android adapter state string; None = unknown (bridge not answering yet)
        self.addr = "00:00:00:00:00:00"
        self.name = "Android"
        self.devs = {}              # object path -> dict
        self.dev_reg = {}           # object path -> registration id
        self.fast_until = 0.0       # poll every FAST_POLL_S until then (set after an on/off request)
        self.last_poll = 0.0
        self.pending = None         # last on/off target sent, cleared when Android reports it or it fails
        self.jobs = queue.Queue()
        self.busy = False
        # btd backend (b4); backend == "android" keeps every field above exactly as before
        self.backend = "android"
        self.btd = None             # BtdLink while backend == "btd"
        self.btd_info = {}          # last btd status dict
        self.btd_scanning = False
        self.btd_probing = False
        self.btd_polling = False
        self.btd_poll_fail = 0
        self.last_probe = 0.0
        self.last_btd_poll = 0.0
        self.refresh_pending = False
        self.pairing = set()
        self.agents = []            # [(bus name, object path)] registered org.bluez.Agent1, default last
        self.agent_watch = {}       # bus name -> watch id
        self.inflight = {}          # device address -> (bus name, path) agent call awaiting an answer
        self.discovery_clients = {} # bus name -> watch id (BlueZ counts discovery per client)
        self.last_rearm = 0.0
        threading.Thread(target=self.worker, daemon=True).start()

    # ---- Android side (worker thread; results back on the GLib main loop) ---------------------------------
    def worker(self):
        while True:
            word = self.jobs.get()
            try:
                out = self.bridge.request(word)
                ok = True
            except Exception as e:      # RuntimeError from the bridge, or anything unexpected
                out, ok = str(e), False
            GLib.idle_add(self.on_reply, word, ok, out)

    def submit(self, word):
        self.busy = True
        self.jobs.put(word)

    def on_reply(self, word, ok, out):
        self.busy = False
        if self.backend != "android":      # btd owns the chip: late bridge replies are dropped
            return False
        if word in ("bt-on", "bt-off") and not ok:
            self.pending = None
        if not ok:
            log("bridge %s failed: %s" % (word, out.strip()))
        elif word == "bt-list":
            self.apply(*parse_list(out))
        else:
            log("bridge %s -> %s" % (word, out.strip()))
            self.fast_until = now_s() + FAST_WINDOW_S
            self.submit("bt-list")
        return False

    def tick(self):
        now = now_s()
        if self.backend == "btd":
            return self.btd_tick(now)
        if now - self.last_probe >= PROBE_S:
            self.last_probe = now
            self.probe_btd()
        if self.btd_probing:       # decide the backend before the next Android poll (no bridge call if btd wins)
            return True
        fast = now < self.fast_until or self.state is None   # also until the bridge first answers
        if not self.busy and (fast or now - self.last_poll >= POLL_S):
            self.last_poll = now
            self.submit("bt-list")
        return True

    def set_android_power(self, on):
        target = "ON" if on else "OFF"
        if self.state == target or self.pending == target:
            return
        self.pending = target       # audit fix: repeated clicks must not queue duplicate bt-on/bt-off jobs
        log("user request: Android Bluetooth %s" % target.lower())
        self.submit("bt-on" if on else "bt-off")

    # ---- state model -------------------------------------------------------------------------------------------
    @property
    def powered(self):
        if self.backend == "btd":
            return True
        return self.state in ("ON", "TURNING_OFF")

    @property
    def power_state(self):
        if self.backend == "btd":
            return "on"
        return {"ON": "on", "TURNING_ON": "off-enabling", "TURNING_OFF": "on-disabling"}.get(self.state, "off")

    def apply(self, state, addr, name, devs):
        # audit fix: a bt-list reply can beat the bus_acquired callback; drop it (the 1.5 s unknown-state poll
        # retries) instead of recording devices whose D-Bus objects could not be registered yet
        if state is None or self.sys_conn is None or self.backend != "android":
            return
        old_powered, old_ps = self.powered, self.power_state
        first = self.state is None
        self.state, self.addr, self.name = state, addr, name
        if self.pending == state or (self.pending and now_s() >= self.fast_until):
            self.pending = None
        if first:
            log("Android Bluetooth state %s, %d paired device(s)" % (state, len(devs)))
        # audit F16: also announce the FIRST snapshot. Until it arrives the interface exposes state=None
        # (Powered=false, PowerState=off, airplane-mode=true); clients that cached those values must be told when
        # the first real reply differs, not only on later changes.
        if self.powered != old_powered or self.power_state != old_ps:
            if not first:
                log("Android Bluetooth state -> %s" % state)
            self.props_changed(self.sys_conn, ADAPTER, "org.bluez.Adapter1",
                               {"Powered": GLib.Variant("b", self.powered),
                                "PowerState": GLib.Variant("s", self.power_state)})
            self.props_changed(self.ses_conn, RFKILL_PATH, RFKILL_IFACE,
                               {"BluetoothAirplaneMode": GLib.Variant("b", not self.powered)})
        for path in [p for p in self.devs if p not in devs]:
            self.remove_device(path)
        for path, d in devs.items():
            old = self.devs.get(path)
            if old is None:
                self.add_device(path, d)
            elif old["connected"] != d["connected"]:
                old["connected"] = d["connected"]
                log("%s %s" % (d["name"], "connected" if d["connected"] else "disconnected"))
                self.props_changed(self.sys_conn, path, "org.bluez.Device1",
                                   {"Connected": GLib.Variant("b", d["connected"]),
                                    "ServicesResolved": GLib.Variant("b", d["connected"])})

    # ---- D-Bus: properties --------------------------------------------------------------------------------------
    def adapter_props(self):
        props = {
            "Address": GLib.Variant("s", self.addr),
            "AddressType": GLib.Variant("s", "public"),
            "Name": GLib.Variant("s", self.name),
            "Alias": GLib.Variant("s", self.name),
            "Class": GLib.Variant("u", 0),
            "Powered": GLib.Variant("b", self.powered),
            "PowerState": GLib.Variant("s", self.power_state),
            "Discoverable": GLib.Variant("b", False),
            "DiscoverableTimeout": GLib.Variant("u", 180),
            "Pairable": GLib.Variant("b", False),
            "PairableTimeout": GLib.Variant("u", 0),
            "Discovering": GLib.Variant("b", False),
            "UUIDs": GLib.Variant("as", []),
            "Modalias": GLib.Variant("s", ""),
        }
        if self.backend == "btd":
            info = self.btd_info
            host = socket.gethostname() or "tablet"
            props.update({
                "Address": GLib.Variant("s", info.get("address") or "00:00:00:00:00:00"),
                "AddressType": GLib.Variant("s", "public" if (info.get("address_info") or {}).get("verified")
                                            else "random"),
                "Name": GLib.Variant("s", host), "Alias": GLib.Variant("s", host),
                "Discovering": GLib.Variant("b", self.btd_scanning),
            })
        return props

    def device_props(self, d):
        props = self._device_props(d)
        if d.get("btd"):
            props.update(self.btd_device_props(d))
        return props

    def _device_props(self, d):
        return {
            "Address": GLib.Variant("s", d["address"]),
            "AddressType": GLib.Variant("s", "public"),
            "Name": GLib.Variant("s", d["name"]),
            "Alias": GLib.Variant("s", d["name"]),
            "Class": GLib.Variant("u", d["class"]),
            "Appearance": GLib.Variant("q", 0),
            "Icon": GLib.Variant("s", icon_for_class(d["class"])),
            "Paired": GLib.Variant("b", True),
            "Bonded": GLib.Variant("b", True),
            "Trusted": GLib.Variant("b", True),
            "Blocked": GLib.Variant("b", False),
            "LegacyPairing": GLib.Variant("b", False),
            "Connected": GLib.Variant("b", d["connected"]),
            "ServicesResolved": GLib.Variant("b", d["connected"]),
            "UUIDs": GLib.Variant("as", []),
            "Modalias": GLib.Variant("s", ""),
            "Adapter": GLib.Variant("o", ADAPTER),
        }

    def rfkill_props(self):
        known = self.state is not None
        return {
            "AirplaneMode": GLib.Variant("b", False),
            "HasAirplaneMode": GLib.Variant("b", False),
            "HardwareAirplaneMode": GLib.Variant("b", False),
            "BluetoothAirplaneMode": GLib.Variant("b", known and not self.powered),
            "BluetoothHasAirplaneMode": GLib.Variant("b", True),
            "BluetoothHardwareAirplaneMode": GLib.Variant("b", False),
            "ShouldShowAirplaneMode": GLib.Variant("b", False),
        }

    def get_property(self, conn, sender, path, iface, name):
        if iface == "org.bluez.Adapter1":
            return self.adapter_props().get(name)
        if iface == "org.bluez.Device1" and path in self.devs:
            return self.device_props(self.devs[path]).get(name)
        if iface == RFKILL_IFACE:
            return self.rfkill_props().get(name)
        return None

    def set_property(self, conn, sender, path, iface, name, value):
        v = value.unpack()
        if self.backend == "btd":
            return self.btd_set_property(path, iface, name, v)
        if iface == "org.bluez.Adapter1" and name == "Powered":
            self.set_android_power(bool(v))
            return True
        if iface == RFKILL_IFACE and name == "BluetoothAirplaneMode":
            self.set_android_power(not v)
            return True
        # Alias / Discoverable / Pairable / Trusted / Blocked / AirplaneMode: not controllable from here
        log("ignored write %s.%s=%r" % (iface, name, v))
        return False

    def props_changed(self, conn, path, iface, changed):
        if conn is None or not changed:
            return
        try:
            conn.emit_signal(None, path, "org.freedesktop.DBus.Properties", "PropertiesChanged",
                             GLib.Variant("(sa{sv}as)", (iface, changed, [])))
        except GLib.Error as e:
            log("emit failed: %s" % e.message)

    # ---- D-Bus: objects ----------------------------------------------------------------------------------------
    def managed_objects(self):
        objs = {
            "/org/bluez": {"org.bluez.AgentManager1": {}},
            ADAPTER: {"org.bluez.Adapter1": self.adapter_props()},
        }
        for path, d in self.devs.items():
            objs[path] = {"org.bluez.Device1": self.device_props(d)}
        return objs

    def add_device(self, path, d):
        self.devs[path] = d
        self.dev_reg[path] = self.sys_conn.register_object(path, self.dev_info, self.method_call,
                                                           self.get_property, self.set_property)
        self.sys_conn.emit_signal(None, "/", "org.freedesktop.DBus.ObjectManager", "InterfacesAdded",
                                  GLib.Variant("(oa{sa{sv}})", (path, {"org.bluez.Device1": self.device_props(d)})))

    def remove_device(self, path):
        d = self.devs.pop(path)
        reg = self.dev_reg.pop(path, None)
        if reg:
            self.sys_conn.unregister_object(reg)
        self.sys_conn.emit_signal(None, "/", "org.freedesktop.DBus.ObjectManager", "InterfacesRemoved",
                                  GLib.Variant("(oas)", (path, ["org.bluez.Device1"])))
        log("device gone: %s" % d["name"])

    def method_call(self, conn, sender, path, iface, method, params, invocation):
        if self.backend == "btd" and self.btd_method(sender, path, iface, method, params, invocation):
            return
        if iface == "org.freedesktop.DBus.ObjectManager" and method == "GetManagedObjects":
            invocation.return_value(GLib.Variant("(a{oa{sa{sv}}})", (self.managed_objects(),)))
        elif iface == "org.bluez.AgentManager1":
            self.agent_manager(sender, method, params)      # bookkeeping only; Android pairs in Android
            invocation.return_value(None)       # pairing happens in Android; GNOME's agent is never called
        elif iface == "org.bluez.Adapter1" and method in ("StopDiscovery", "SetDiscoveryFilter"):
            invocation.return_value(None)
        elif iface == "org.bluez.Device1" and method in ("Connect", "Disconnect", "ConnectProfile", "DisconnectProfile"):
            invocation.return_dbus_error("org.bluez.Error.NotSupported",
                                         "connect or disconnect this device in Android (Bluetooth is Android-owned)")
        else:
            invocation.return_dbus_error("org.bluez.Error.NotSupported",
                                         "%s: pairing and discovery happen in Android" % method)

    # ---- btd backend (b4) --------------------------------------------------------------------------------------
    @staticmethod
    def dev_path(mac):
        return ADAPTER + "/dev_" + mac.replace(":", "_")

    def btd_device_props(self, d):
        icon = (icon_for_class(d["class"]) if d["class"] else None) or \
            (icon_for_appearance(d["appearance"]) if d.get("appearance") else None) or "bluetooth"
        props = {
            "Alias": GLib.Variant("s", d.get("alias") or d["name"]),
            "Appearance": GLib.Variant("q", d.get("appearance") or 0),
            "Icon": GLib.Variant("s", icon),
            "Paired": GLib.Variant("b", d["paired"]),
            "Bonded": GLib.Variant("b", d["paired"]),
            "Trusted": GLib.Variant("b", d["paired"] or d.get("trusted", False)),
            "UUIDs": GLib.Variant("as", ([HID_UUID] if d.get("hid_capable") else []) +
                                  ([A2DP_SINK_UUID] if d.get("a2dp_capable") else [])),
        }
        if d.get("rssi") is not None:
            props["RSSI"] = GLib.Variant("n", max(-127, min(20, int(d["rssi"]))))
        return props

    def btd_noise(self, e):
        """fixbatch-20261120: True = do not show this scan result (never hides paired/connected/HID/audio devices)."""
        try:
            if os.path.exists(SCAN_FILTER_OFF) or e.get("paired") or e.get("connected") \
                    or e.get("hid") or e.get("hid_capable") or e.get("a2dp") or e.get("a2dp_capable"):
                return False
            mac = e.get("mac") or ""
            name = e.get("name")
            named = bool(name) and name != mac.replace(":", "-") and name != mac
            floor = -85
            try:
                floor = int(open(SCAN_FILTER_RSSI).read().strip())
            except (OSError, ValueError):
                pass
            rssi = e.get("rssi")
            if rssi is not None and rssi < floor:
                noisy = True
            else:
                major = ((e.get("class") or 0) >> 8) & 0x1f          # 1 computer 2 phone 4 audio/video 5 peripheral 7 wearable
                app = (e.get("appearance") or 0) >> 6                 # 1 phone 2 computer 3 watch 15 HID 16 glucose ...
                interesting = major in (1, 2, 4, 5, 7) or app in (1, 2, 3, 15)
                noisy = not named and not interesting
            if noisy:
                self.noise_hidden = getattr(self, "noise_hidden", 0) + 1
                if self.noise_hidden % 50 == 1:
                    log("scan filter: hidden %d unnamed/weak scan results so far (latest %s rssi=%s)" % (self.noise_hidden, mac, rssi))
            return noisy
        except Exception as ex:      # never let the filter break the device list
            log("scan filter error: %r" % (ex,))
            return False

    def btd_dev_dict(self, e, old=None):
        mac = e["mac"]
        return {"btd": True, "address": mac, "name": e.get("name") or mac.replace(":", "-"),
                "connected": bool(e.get("connected")), "class": e.get("class") or 0,
                "appearance": e.get("appearance") or 0, "paired": bool(e.get("paired")), "rssi": e.get("rssi"),
                "hid_capable": bool(e.get("hid_capable") or e.get("hid")),
                "a2dp_capable": bool(e.get("a2dp_capable") or e.get("a2dp")),
                "alias": old.get("alias") if old else None, "trusted": old.get("trusted", False) if old else False,
                "transports": e.get("transports", [])}

    def emit_adapter_diff(self, old):
        new = self.adapter_props()
        changed = {k: v for k, v in new.items() if k not in old or old[k] != v}
        self.props_changed(self.sys_conn, ADAPTER, "org.bluez.Adapter1", changed)
        self.props_changed(self.ses_conn, RFKILL_PATH, RFKILL_IFACE,
                           {"BluetoothAirplaneMode": GLib.Variant("b", not self.powered)})

    def probe_btd(self):
        if self.btd_probing or self.sys_conn is None or not os.path.exists(BTD_SOCK):
            return
        self.btd_probing = True

        def run():
            try:
                reply = BtdLink.call({"cmd": "status"}, 3)
            except (OSError, ValueError):
                reply = None
            GLib.idle_add(self.on_probe, reply)
        threading.Thread(target=run, daemon=True).start()

    def on_probe(self, reply):
        self.btd_probing = False
        status = reply.get("status") if isinstance(reply, dict) and reply.get("ok") else None
        if status and status.get("ready") and self.backend == "android":
            self.switch_to_btd(status)
        return False

    def switch_to_btd(self, status):
        log("btd is ready (address %s): switching to the btd backend" % status.get("address"))
        old = self.adapter_props()
        for path in list(self.devs):
            self.remove_device(path)
        self.backend, self.btd_info, self.pending = "btd", status, None
        self.btd_scanning = bool(any((status.get("scanning") or {}).values()))
        self.btd_poll_fail, self.last_btd_poll = 0, now_s()
        self.emit_adapter_diff(old)
        self.btd = BtdLink(self.on_btd_event, self.on_btd_lost, self.on_btd_agent)
        self.btd.start()
        self.refresh_devices(now=True)

    def on_btd_lost(self, link):
        if link is not self.btd:
            return False
        log("btd went away: back to the Android backend")
        link.stop()
        self.btd = None
        old = self.adapter_props()
        for path in list(self.devs):
            self.remove_device(path)
        for sender in list(self.discovery_clients):
            Gio.bus_unwatch_name(self.discovery_clients.pop(sender))
        self.backend, self.state, self.btd_scanning, self.pairing = "android", None, False, set()
        self.last_poll, self.fast_until, self.last_probe = 0.0, 0.0, now_s() + 2 * PROBE_S
        self.emit_adapter_diff(old)
        return False

    def btd_tick(self, now):
        if self.btd is None:
            return True
        if not self.btd_polling and now - self.last_btd_poll >= BTD_POLL_S:
            self.last_btd_poll = now
            self.btd_polling = True
            link = self.btd

            def run():
                try:
                    reply = BtdLink.call({"cmd": "status"}, 5)
                except (OSError, ValueError):
                    reply = None
                GLib.idle_add(self.on_btd_poll, link, reply)
            threading.Thread(target=run, daemon=True).start()
        return True

    def on_btd_poll(self, link, reply):
        self.btd_polling = False
        if link is not self.btd:
            return False
        status = reply.get("status") if isinstance(reply, dict) and reply.get("ok") else None
        if not status or not status.get("ready"):
            self.btd_poll_fail += 1
            if self.btd_poll_fail >= 2 or not os.path.exists(BTD_SOCK):
                self.on_btd_lost(link)
            return False
        self.btd_poll_fail = 0
        old = self.adapter_props()
        self.btd_info = status
        self.btd_scanning = bool(any((status.get("scanning") or {}).values()))
        self.emit_adapter_diff(old)
        self.refresh_devices(now=True)
        return False

    # -- devices
    def refresh_devices(self, now=False):
        if self.btd is None or self.refresh_pending:
            return
        self.refresh_pending = True
        link = self.btd

        def run():
            try:
                reply = BtdLink.call({"cmd": "devices"}, 10)
            except (OSError, ValueError):
                reply = None
            GLib.idle_add(self.on_devices, link, reply)
        if now:
            threading.Thread(target=run, daemon=True).start()
        else:       # debounce bursts of events
            GLib.timeout_add(200, lambda: threading.Thread(target=run, daemon=True).start() and False)

    def on_devices(self, link, reply):
        self.refresh_pending = False
        if link is not self.btd or not isinstance(reply, dict) or not reply.get("ok"):
            return False
        keep = set()
        for e in reply.get("devices", []):
            if not (e.get("paired") or e.get("connected")) and (e.get("age") or 0) > STALE_UNPAIRED_S:
                continue
            if self.dev_path(e["mac"]) not in self.devs and self.btd_noise(e):
                continue
            path = self.dev_path(e["mac"])
            keep.add(path)
            if path in self.devs:
                self.update_device(path, self.btd_dev_dict(e, self.devs[path]))
            else:
                self.add_device(path, self.btd_dev_dict(e))
        for path in [p for p in self.devs if p not in keep]:
            self.remove_device(path)
        return False

    def update_device(self, path, d):
        old = self.device_props(self.devs[path])
        self.devs[path] = d
        changed = {k: v for k, v in self.device_props(d).items() if k not in old or old[k] != v}
        if "Connected" in changed:
            changed["ServicesResolved"] = GLib.Variant("b", d["connected"])
        if changed:
            self.props_changed(self.sys_conn, path, "org.bluez.Device1", changed)

    def on_btd_event(self, link, ev):
        if link is not self.btd or not isinstance(ev, dict):
            return False
        kind, mac = ev.get("event"), ev.get("mac")
        if kind == "scan":
            old = self.adapter_props()
            self.btd_scanning = bool(ev.get("on"))
            self.emit_adapter_diff(old)
            if not ev.get("on") and self.discovery_clients and now_s() - self.last_rearm > 5:
                self.last_rearm = now_s()       # a client still wants discovery: btd's 120 s window ended
                self.btd_scan(True)
        elif kind == "found" and mac:
            path = self.dev_path(mac)
            old = self.devs.get(path)
            e = {"mac": mac, "name": ev.get("name"), "rssi": ev.get("rssi"), "class": ev.get("class"),
                 "appearance": ev.get("appearance"), "paired": old["paired"] if old else False,
                 "connected": old["connected"] if old else False,
                 "hid_capable": old.get("hid_capable") if old else False,
                 "a2dp_capable": old.get("a2dp_capable") if old else False}
            if old:
                e["name"] = ev.get("name") or (old["name"] if old["name"] != mac.replace(":", "-") else None)
                e["class"] = ev.get("class") or old["class"]
                e["appearance"] = ev.get("appearance") or old["appearance"]
                self.update_device(path, self.btd_dev_dict(e, old))
            elif not self.btd_noise(e):
                self.add_device(path, self.btd_dev_dict(e))
        elif kind in ("connected", "disconnected", "paired", "removed", "pairing_failed", "hid_attached",
                      "hid_detached", "hid_unplug", "a2dp_attached", "a2dp_detached"):
            if kind in ("paired", "pairing_failed", "removed") and mac in self.inflight:
                self.cancel_agent(mac)
            self.refresh_devices()
        return False

    # -- discovery
    def btd_scan(self, on):
        payload = {"cmd": "scan", "mode": "on", "seconds": SCAN_SECONDS} if on else {"cmd": "scan", "mode": "off"}
        self.btd_call(payload, 15, lambda reply: log("btd scan %s -> %s" % ("on" if on else "off",
                                                                         (reply or {}).get("error") or "ok")))

    def discovery_start(self, sender):
        if sender not in self.discovery_clients:
            self.discovery_clients[sender] = Gio.bus_watch_name_on_connection(
                self.sys_conn, sender, Gio.BusNameWatcherFlags.NONE, None, lambda c, n: self.discovery_stop(n))
        if not self.btd_scanning:
            self.btd_scan(True)

    def discovery_stop(self, sender):
        watch = self.discovery_clients.pop(sender, None)
        if watch is not None:
            Gio.bus_unwatch_name(watch)
        if not self.discovery_clients and self.btd_scanning:
            self.btd_scan(False)

    # -- calls into btd (worker thread, answer on the main loop)
    def btd_call(self, payload, timeout, done):
        link = self.btd
        if link is None:
            done(None)
            return

        def run():
            try:
                reply = BtdLink.call(payload, timeout)
            except (OSError, ValueError) as e:
                reply = {"ok": False, "error": "btd unreachable: %r" % (e,)}
            GLib.idle_add(lambda: done(reply) and False)
        threading.Thread(target=run, daemon=True).start()

    def btd_method(self, sender, path, iface, method, params, invocation):
        if iface == "org.bluez.Adapter1":
            if method == "StartDiscovery":
                self.discovery_start(sender)
            elif method == "StopDiscovery":
                self.discovery_stop(sender)
            elif method == "SetDiscoveryFilter":
                pass
            elif method == "RemoveDevice":
                self.btd_remove(params.unpack()[0], invocation)
                return True
            else:
                return False
            invocation.return_value(None)
            return True
        if iface == "org.bluez.Device1" and path in self.devs:
            mac = self.devs[path]["address"]
            if method == "Pair":
                self.btd_device_op(mac, path, invocation, "pair", 75, "org.bluez.Error.AuthenticationFailed")
            elif method == "Connect":
                self.btd_device_op(mac, path, invocation, "connect", 45, "org.bluez.Error.Failed")
            elif method in ("Disconnect", "CancelPairing"):
                self.btd_device_op(mac, path, invocation, "disconnect", 15, "org.bluez.Error.Failed")
            else:
                invocation.return_dbus_error("org.bluez.Error.NotSupported", "%s: not supported by btd yet" % method)
            return True
        return False

    def btd_device_op(self, mac, path, invocation, cmd, timeout, error):
        if cmd == "pair":
            if mac in self.pairing:
                invocation.return_dbus_error("org.bluez.Error.InProgress", "pairing already in progress")
                return
            self.pairing.add(mac)
        d = self.devs[path]
        payload = {"cmd": cmd, "mac": mac}
        if cmd in ("pair", "connect") and d.get("transports") and len(d["transports"]) == 1:
            payload["transport"] = d["transports"][0]

        def done(reply):
            self.pairing.discard(mac)
            if reply and reply.get("ok") and cmd == "connect" and reply.get("a2dp_error"):
                # audio device connected (ACL up) but the A2DP stream could not be set up: tell GNOME it failed
                invocation.return_dbus_error(error, "A2DP: %s" % reply["a2dp_error"])
            elif reply and reply.get("ok"):
                invocation.return_value(None)
            elif cmd == "disconnect" and reply and reply.get("error") == "not connected":
                invocation.return_value(None)
            else:
                invocation.return_dbus_error(error, (reply or {}).get("error", "btd not available"))
            self.refresh_devices()
        self.btd_call(payload, timeout, done)

    def btd_remove(self, path, invocation):
        d = self.devs.get(path)
        if d is None:
            invocation.return_dbus_error("org.bluez.Error.DoesNotExist", "no such device")
            return

        def done(reply):
            if reply and reply.get("ok") or (reply or {}).get("error") == "no bond for that address":
                if path in self.devs:           # unpaired: BlueZ forgets the object too (it reappears if heard)
                    self.remove_device(path)
                invocation.return_value(None)
            else:
                invocation.return_dbus_error("org.bluez.Error.Failed", (reply or {}).get("error", "btd not available"))
            self.refresh_devices()
        self.btd_call({"cmd": "remove", "mac": d["address"]}, 15, done)

    def btd_set_property(self, path, iface, name, v):
        if iface == "org.bluez.Device1" and path in self.devs and name in ("Trusted", "Alias"):
            d = dict(self.devs[path])
            d["trusted" if name == "Trusted" else "alias"] = bool(v) if name == "Trusted" else (str(v) or None)
            self.update_device(path, d)
            return True
        # Powered / airplane mode: btd owns the chip and there is no Android bt-on here. Snap the UI back.
        if (iface == "org.bluez.Adapter1" and name == "Powered") or \
                (iface == RFKILL_IFACE and name == "BluetoothAirplaneMode"):
            log("ignored %s.%s=%r (btd is the Bluetooth owner; switch with bt-mode)" % (iface, name, v))
            GLib.idle_add(lambda: self.emit_adapter_diff({}) and False)
            return True
        log("ignored write %s.%s=%r" % (iface, name, v))
        return False

    # -- pairing agent
    def agent_manager(self, sender, method, params):
        args = params.unpack()
        if method == "RegisterAgent":
            entry = (sender, args[0])
            if entry not in self.agents:
                self.agents.append(entry)
            if sender not in self.agent_watch and self.sys_conn is not None:
                self.agent_watch[sender] = Gio.bus_watch_name_on_connection(
                    self.sys_conn, sender, Gio.BusNameWatcherFlags.NONE, None, lambda c, n: self.agent_gone(n))
        elif method == "RequestDefaultAgent":
            entry = (sender, args[0])
            if entry in self.agents:
                self.agents.remove(entry)
            self.agents.append(entry)
        elif method == "UnregisterAgent":
            if (sender, args[0]) in self.agents:
                self.agents.remove((sender, args[0]))

    def agent_gone(self, sender):
        self.agents = [a for a in self.agents if a[0] != sender]
        watch = self.agent_watch.pop(sender, None)
        if watch is not None:
            Gio.bus_unwatch_name(watch)

    def on_btd_agent(self, link, ev):
        """btd asks for a decision ({'event':'agent','req','kind','mac','number'}); req 0 = notification only."""
        if link is not self.btd or not isinstance(ev, dict) or ev.get("event") != "agent":
            return False
        req, kind, mac, number = ev.get("req"), ev.get("kind"), ev.get("mac"), ev.get("number")
        agent = self.agents[-1] if self.agents else None
        path = self.dev_path(mac) if isinstance(mac, str) else None
        if agent is None or path not in self.devs or self.sys_conn is None:
            if req:
                link.agent_reply(req, fallback=True)       # no D-Bus agent: btd's built-in auto-accept
            return False
        try:
            passkey = int(number)
        except (TypeError, ValueError):
            passkey = 0
        if kind == "confirm" and req:
            self.inflight[mac] = agent

            def done(conn, res):
                self.inflight.pop(mac, None)
                try:
                    conn.call_finish(res)
                    accept = True
                except GLib.Error as e:
                    log("agent rejected/failed pairing confirmation for %s: %s" % (mac, e.message))
                    accept = False
                link.agent_reply(req, accept=accept)
            self.sys_conn.call(agent[0], agent[1], AGENT_IFACE, "RequestConfirmation",
                               GLib.Variant("(ou)", (path, passkey)), None, Gio.DBusCallFlags.NONE, 60000, None, done)
        elif kind == "display":
            self.sys_conn.call(agent[0], agent[1], AGENT_IFACE, "DisplayPasskey",
                               GLib.Variant("(ouq)", (path, passkey, 0)), None, Gio.DBusCallFlags.NONE, 5000, None,
                               lambda conn, res: None)
        elif req:
            link.agent_reply(req, fallback=True)
        return False

    def cancel_agent(self, mac):
        agent = self.inflight.pop(mac, None)
        if agent and self.sys_conn is not None:
            self.sys_conn.call(agent[0], agent[1], AGENT_IFACE, "Cancel", None, None, Gio.DBusCallFlags.NONE, 2000,
                               None, lambda conn, res: None)

    # ---- bus setup ---------------------------------------------------------------------------------------------
    def on_system_bus(self, conn, name):
        self.sys_conn = conn
        node = Gio.DBusNodeInfo.new_for_xml(BLUEZ_XML)
        infos = {i.name: i for i in node.interfaces}
        self.dev_info = infos["org.bluez.Device1"]
        conn.register_object("/", infos["org.freedesktop.DBus.ObjectManager"], self.method_call, None, None)
        conn.register_object("/org/bluez", infos["org.bluez.AgentManager1"], self.method_call, None, None)
        conn.register_object(ADAPTER, infos["org.bluez.Adapter1"], self.method_call,
                             self.get_property, self.set_property)

    def on_session_bus(self, conn, name):
        self.ses_conn = conn
        info = Gio.DBusNodeInfo.new_for_xml(RFKILL_XML).interfaces[0]
        conn.register_object(RFKILL_PATH, info, None, self.get_property, self.set_property)


def now_s():
    return GLib.get_monotonic_time() / 1e6


def main():
    try:
        bridge = load_bridge()
    except Exception as e:
        log("cannot load /usr/local/bin/android-bt: %r — exiting" % (e,))
        sys.exit(1)
    svc = Service(bridge)

    def lost(conn, name):
        log("lost/could not own %s — exiting (a real bluetoothd must never run here)" % name)
        sys.exit(1)

    sys_bus = Gio.BusType.SESSION if os.environ.get("FAKE_BT_BUS") == "session" else Gio.BusType.SYSTEM
    Gio.bus_own_name(sys_bus, "org.bluez", Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                     svc.on_system_bus, lambda c, n: log("owned org.bluez"), lost)
    Gio.bus_own_name(Gio.BusType.SESSION, "org.gnome.SettingsDaemon.Rfkill", Gio.BusNameOwnerFlags.DO_NOT_QUEUE,
                     svc.on_session_bus, lambda c, n: log("owned org.gnome.SettingsDaemon.Rfkill"), lost)
    if not os.path.exists(BTD_SOCK):       # with btd up the Android bridge stays untouched (the probe decides)
        svc.submit("bt-list")
    GLib.timeout_add(int(FAST_POLL_S * 1000), svc.tick)
    GLib.MainLoop().run()


if __name__ == "__main__":
    main()
