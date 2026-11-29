#!/opt/btb-venv/bin/python
"""btd: long-running Linux Bluetooth daemon over the MediaTek /dev/stpbt node.

Owns the node through stpbt_transport (one packet per write, no auto reset, no
auto reopen). Any transport error: stop, close the node, exit non-zero. Control
socket: JSON lines on /run/btd.sock (root 0660). See REPORT.md.

b5: adds an A2DP audio source (btd_a2dp.py: AVDTP/SBC + AVRCP target; a PipeWire sink per connected audio device).

b4: adds a /dev/uhid HID host (btd_hid.py), `devices` + `agent` socket commands (GNOME shim), and stops
being discoverable / accepting inbound classic links from anyone but bonded peers (b3 left Bumble's defaults:
discoverable + connectable + accept-any).

Exit codes: 0 clean (SIGTERM/SIGINT), 1 startup/other failure, 2 transport
error, 3 SIGTERM watchdog (graceful close did not finish within 4.5 s).
"""
import argparse
import asyncio
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
VENV_SITE = '/opt/btb-venv/lib64/python3.14/site-packages'
try:
    import bumble  # noqa: F401
except ImportError:
    sys.path.append(VENV_SITE)

from bumble.core import AdvertisingData, PhysicalTransport  # noqa: E402
from bumble.device import Device  # noqa: E402
from bumble.hci import HCI_Connection_Complete_Event, HCI_Reject_Connection_Request_Command  # noqa: E402
from bumble.hci import Address, OwnAddressType  # noqa: E402
from bumble.keys import JsonKeyStore  # noqa: E402
from bumble.pairing import PairingConfig, PairingDelegate  # noqa: E402

log = logging.getLogger('btd')

NODE = '/proc/1/root/dev/stpbt'
BDADDR_FILE = '/proc/1/root/mnt/vendor/efs/bluetooth/bt_addr'
SOCK = '/run/btd.sock'
STATE_DIR = '/var/lib/btd'
KEYS = STATE_DIR + '/keys.json'
STATIC_ADDR_FILE = STATE_DIR + '/static-addr'
PIDFILE = '/run/btd.pid'
KEY_NAMESPACE = 'btd'

OPEN_TIMEOUT = 20.0
POWER_ON_TIMEOUT = 40.0
CONNECT_TIMEOUT = 20.0
PAIR_TIMEOUT = 60.0
SCAN_DEFAULT_SECONDS = 120
SCAN_MAX_SECONDS = 600
SHUTDOWN_WATCHDOG = 4.5
MAX_LINE = 8192
AGENT_TIMEOUT = 45.0
STOP_TIMEOUT = 2.0
META = STATE_DIR + '/devices.json'
HID_CACHE = STATE_DIR + '/hid-cache.json'
A2DP_CACHE = STATE_DIR + '/a2dp-cache.json'
UHID = '/dev/uhid'

MAC_RE = re.compile(r'^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$')
COMMANDS = {'status', 'scan', 'list', 'devices', 'pair', 'connect', 'disconnect', 'remove', 'events', 'agent',
            'agent_reply'}


def _watchdog_fire():
    """SIGTERM watchdog action (module level so offline tests can neutralise it: b3's Timer was never cancelled and
    would os._exit(3) the whole test runner 4.5 s after the first Daemon test).
    b5: os._exit skips every cleanup, so unload the A2DP null sinks first (sync, bounded ~1.5 s per sink)."""
    try:
        import btd_a2dp
        btd_a2dp.emergency_cleanup()
    except Exception:                                    # noqa: BLE001
        pass
    os._exit(3)


class CommandError(Exception):
    pass


def valid_mac(value):
    """Strict MAC check; returns upper-case canonical form or raises CommandError."""
    if not isinstance(value, str) or not MAC_RE.fullmatch(value):
        raise CommandError('invalid MAC address')
    value = value.upper()
    if value in ('00:00:00:00:00:00', 'FF:FF:FF:FF:FF:FF'):
        raise CommandError('invalid MAC address')
    return value


def parse_bdaddr_text(text):
    """efs bt_addr content ('AA:BB:CC:DD:EE:FF', no newline) -> canonical str or None."""
    text = text.strip()
    if re.fullmatch(r'[0-9A-Fa-f]{12}', text):
        text = ':'.join(text[i:i + 2] for i in range(0, 12, 2))
    if not MAC_RE.fullmatch(text):
        return None
    text = text.upper()
    first = int(text[:2], 16)
    if text == '00:00:00:00:00:00' or first & 1:      # all-zero or multicast: not a device address
        return None
    return text


def adv_name(data):
    for kind in (AdvertisingData.COMPLETE_LOCAL_NAME, AdvertisingData.SHORTENED_LOCAL_NAME):
        value = data.get(kind)
        if value:
            return value if isinstance(value, str) else bytes(value).decode('utf-8', 'replace')
    return None


def mac_of(address):
    return address.to_string(with_type_qualifier=False).upper()


class SecureJsonKeyStore(JsonKeyStore):
    """JsonKeyStore that keeps file 0600 and directory 0700."""

    async def save(self, db):
        self.directory_name.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.directory_name, 0o700)
        except OSError:
            pass
        await super().save(db)
        os.chmod(self.filename, 0o600)


class BtdDevice(Device):
    """Only bonded peers may open an inbound classic ACL link (HID reconnect); everyone else is rejected
    at the HCI level. Bumble's default (classic_accept_any) would accept any page."""
    allowed_peers = frozenset()

    def on_connection_request(self, bd_addr, class_of_device, link_type):
        if link_type == HCI_Connection_Complete_Event.LinkType.ACL and mac_of(bd_addr) not in self.allowed_peers:
            log.warning('rejecting inbound classic link from non-bonded %s', mac_of(bd_addr))
            from bumble import hci, utils
            utils.AsyncRunner.spawn(self.host.send_async_command(HCI_Reject_Connection_Request_Command(
                bd_addr=bd_addr, reason=hci.HCI_CONNECTION_REJECTED_DUE_TO_SECURITY_REASONS_ERROR)))
            return
        super().on_connection_request(bd_addr, class_of_device, link_type)


class AgentConn:
    """One external pairing agent (fake_bluetooth.py on behalf of gnome-control-center) on the control socket.
    btd pushes {"event":"agent","req":N,"kind":"confirm"|"display",...}; the agent answers
    {"cmd":"agent_reply","req":N,"accept":bool} or {"cmd":"agent_reply","req":N,"fallback":true} (no D-Bus agent)."""

    def __init__(self, send):
        self.send = send
        self.pending = {}
        self.next_req = 1

    async def ask(self, kind, mac, number=None, timeout=None):
        timeout = timeout or AGENT_TIMEOUT
        req = self.next_req
        self.next_req += 1
        future = asyncio.get_running_loop().create_future()
        self.pending[req] = future
        try:
            await self.send({'event': 'agent', 'req': req, 'kind': kind, 'mac': mac, 'number': number})
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError:
            return {'accept': False, 'timeout': True}
        except (ConnectionError, OSError):
            return {'fallback': True}
        finally:
            self.pending.pop(req, None)

    async def notify(self, kind, mac, number=None):
        try:
            await self.send({'event': 'agent', 'req': 0, 'kind': kind, 'mac': mac, 'number': number})
        except (ConnectionError, OSError):
            pass

    def reply(self, req, message):
        future = self.pending.get(req)
        if future is not None and not future.done():
            future.set_result(message)

    def close(self):
        for future in self.pending.values():
            if not future.done():
                future.set_result({'fallback': True})


class Hub:
    """Event fan-out to socket subscribers; slow subscribers lose oldest events."""

    def __init__(self):
        self.subscribers = set()

    def emit(self, event, **fields):
        item = {'event': event, 'time': round(time.time(), 3), **fields}
        for queue in list(self.subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(item)
        log.info('event %s', json.dumps(item))

    def subscribe(self):
        queue = asyncio.Queue(maxsize=512)
        self.subscribers.add(queue)
        return queue

    def unsubscribe(self, queue):
        self.subscribers.discard(queue)


class ControlDelegate(PairingDelegate):
    """Auto-accept (just works / numeric compare) ONLY for pairings we started from the
    control socket. Anything else (unsolicited peer request) is rejected."""

    def __init__(self, core, connection):
        super().__init__(io_capability=PairingDelegate.DISPLAY_OUTPUT_AND_YES_NO_INPUT)
        self.core = core
        self.mac = mac_of(connection.peer_address)

    def _allowed(self):
        return self.mac in self.core.initiated

    async def accept(self):
        ok = self._allowed()
        self.core.hub.emit('pairing_request', mac=self.mac, accepted=ok)
        return ok

    async def confirm(self, auto=False):
        return self._allowed()

    async def compare_numbers(self, number, digits):
        ok = self._allowed()
        text = str(number).zfill(digits)
        agent = self.core.agent
        if ok and agent is not None:
            # a registered agent (GNOME) decides; only for pairings WE started. 'fallback' = it has no D-Bus agent
            reply = await agent.ask('confirm', self.mac, text)
            if not reply.get('fallback'):
                ok = bool(reply.get('accept'))
        self.core.hub.emit('passkey', mac=self.mac, number=text, kind='numeric_compare', accepted=ok)
        return ok

    async def display_number(self, number, digits):
        text = str(number).zfill(digits)
        self.core.hub.emit('passkey', mac=self.mac, number=text, kind='display', accepted=self._allowed())
        if self.core.agent is not None and self._allowed():
            await self.core.agent.notify('display', self.mac, text)

    async def get_number(self):
        return None

    async def get_string(self, max_length):
        return None


class Core:
    """Device-level logic; independent of the node (tests drive it with emulated controllers)."""

    def __init__(self, device, hub, public_ok=True, meta_path=None, hid=None, a2dp=None):
        self.device = device
        self.hub = hub
        self.public_ok = public_ok
        self.meta_path = meta_path
        self.meta = self._load_meta()      # mac -> {name, class, appearance}: remembered for bonded devices only
        self.bonded_macs = set()
        self.identity_of = {}        # advertising address -> identity address, learned when a pairing completes
        self.agent = None            # AgentConn or None (None = built-in auto-accept for pairings we start)
        self.hid = hid
        if hid is not None:
            hid.attach(self)
        self.a2dp = a2dp
        if a2dp is not None:
            a2dp.attach(self)
        self.seen = {}               # (transport, mac) -> info
        self.initiated = set()
        self.scan_le = False
        self.scan_classic = False
        self.scan_timer = None
        self.lock = asyncio.Lock()   # serialises scan changes / connect / pair
        self.auto = None             # b6: btd_autoreconnect.AutoReconnect (set by the daemon)
        self._auto_scan_held = False
        device.on('advertisement', self._on_adv)
        device.on('inquiry_result', self._on_inquiry)
        device.on('connection', self._on_connection)
        device.pairing_config_factory = self._pairing_config

    # ---- helpers
    def _pairing_config(self, connection):
        identity = PairingConfig.AddressType.PUBLIC if self.public_ok else PairingConfig.AddressType.RANDOM
        return PairingConfig(sc=True, mitm=True, bonding=True, delegate=ControlDelegate(self, connection),
                             identity_address_type=identity)

    def _load_meta(self):
        try:
            data = json.loads(Path(self.meta_path).read_text()) if self.meta_path else {}
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_meta(self):
        if not self.meta_path:
            return
        try:
            tmp = self.meta_path + '.tmp'
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump(self.meta, output)
            os.replace(tmp, self.meta_path)
        except OSError as error:
            log.warning('cannot save %s: %r', self.meta_path, error)

    def _remember(self, mac, **fields):
        """Persist name/class/appearance of BONDED devices only (so GNOME lists them while out of range)."""
        if mac not in self.bonded_macs:
            return
        entry = self.meta.setdefault(mac, {})
        changed = False
        for key, value in fields.items():
            if value not in (None, '') and entry.get(key) != value:
                entry[key] = value
                changed = True
        if changed:
            self._save_meta()

    def _note(self, transport, mac, rssi, name, address_type, cod=None, appearance=None):
        now = time.monotonic()
        key = (transport, mac)
        info = self.seen.get(key)
        if info is None:
            info = self.seen[key] = {'last_emit': 0.0}
        if name:
            info['name'] = name
        if cod:
            info['class'] = cod
        if appearance is not None:
            info['appearance'] = appearance
        info.update(rssi=rssi, address_type=address_type, last=now)
        self._remember(mac, name=name, **{'class': cod, 'appearance': appearance})
        if now - info['last_emit'] >= 2.0:
            info['last_emit'] = now
            self.hub.emit('found', transport=transport, mac=mac, rssi=rssi, name=info.get('name'),
                          **{'class': info.get('class'), 'appearance': info.get('appearance')})

    async def _auto_hold(self):
        if self.auto is not None:
            await self.auto.pause()

    def _auto_release(self):
        if self.auto is not None:
            self.auto.resume()

    def _on_adv(self, adv):
        if self.auto is not None and self.auto.scanning and not self.scan_le:
            self.auto.on_adv(adv)        # b6: quiet background scan, not a user scan: no 'found' events
            return
        appearance = adv.data.get(AdvertisingData.APPEARANCE)
        self._note('le', mac_of(adv.address), adv.rssi, adv_name(adv.data), adv.address.address_type,
                   appearance=appearance if isinstance(appearance, int) else None)

    def _on_inquiry(self, address, class_of_device, data, rssi):
        self._note('classic', mac_of(address), rssi, adv_name(data), Address.PUBLIC_DEVICE_ADDRESS,
                   cod=class_of_device)

    def _on_connection(self, connection):
        mac = mac_of(connection.peer_address)
        transport = 'classic' if connection.transport == PhysicalTransport.BR_EDR else 'le'
        self.hub.emit('connected', mac=mac, transport=transport, handle=connection.handle)
        connection.on('disconnection', lambda reason: self.hub.emit('disconnected', mac=mac, transport=transport,
                                                                      reason=reason))
        if self.hid is not None:
            self.hid.on_connection(connection, mac, transport)
        if self.a2dp is not None:
            self.a2dp.on_connection(connection, mac, transport)

    def _connection_for(self, mac):
        for connection in self.device.connections.values():
            if mac_of(connection.peer_address) == mac:
                return connection
        return None

    def _audio_device(self, mac):
        """Known A2DP device, or a classic scan result whose Class of Device is Audio/Video (major class 4)."""
        if self.a2dp is not None and self.a2dp.knows(mac):
            return True
        info = self.seen.get(('classic', mac))
        cod = info.get('class') if info else None
        return bool(isinstance(cod, int) and (cod >> 8) & 0x1F == 4)

    def _transport_for(self, mac, requested):
        if requested in ('le', 'classic'):
            return requested
        if requested not in (None, ''):
            raise CommandError('transport must be le or classic')
        existing = self._connection_for(mac)
        if existing is not None:
            return 'classic' if existing.transport == PhysicalTransport.BR_EDR else 'le'
        if ('classic', mac) in self.seen and ('le', mac) not in self.seen:
            return 'classic'
        if self._audio_device(mac):                  # b5: dual-mode headsets (Buds): audio lives on BR/EDR
            return 'classic'
        return 'le'

    # ---- scan
    async def scan(self, on, seconds=None):
        if on and not self._auto_scan_held:
            await self._auto_hold()
            self._auto_scan_held = True
        async with self.lock:
            if self.scan_timer:
                self.scan_timer.cancel()
                self.scan_timer = None
            if on:
                if seconds is None:
                    seconds = SCAN_DEFAULT_SECONDS
                if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) \
                        or not 1 <= seconds <= SCAN_MAX_SECONDS:
                    raise CommandError('seconds must be 1..%d' % SCAN_MAX_SECONDS)
                errors = {}
                if not self.scan_le:
                    try:
                        await asyncio.wait_for(self.device.start_scanning(active=True, filter_duplicates=False), 5)
                        self.scan_le = True
                    except Exception as error:           # noqa: BLE001
                        errors['le'] = repr(error)
                if not self.scan_classic:
                    try:
                        await asyncio.wait_for(self.device.start_discovery(), 5)
                        self.scan_classic = True
                    except Exception as error:           # noqa: BLE001
                        errors['classic'] = repr(error)
                if errors:
                    self.hub.emit('scan_error', **errors)
                if not (self.scan_le or self.scan_classic):
                    if self._auto_scan_held:
                        self._auto_scan_held = False
                        self._auto_release()
                    raise CommandError('could not start any scan: %s' % errors)
                loop = asyncio.get_running_loop()
                self.scan_timer = loop.call_later(seconds, lambda: asyncio.ensure_future(self.scan(False)))
                self.hub.emit('scan', on=True, le=self.scan_le, classic=self.scan_classic, seconds=seconds)
                return {'le': self.scan_le, 'classic': self.scan_classic, 'errors': errors}
            await self._scan_stop_locked()
            return {'le': False, 'classic': False}

    async def _scan_stop_locked(self):
        """Stops both scans in parallel, each bounded by STOP_TIMEOUT (b3: 5 s each in series; `btctl scan 10`
        was seen taking 15 s on hardware, a stuck stop is the prime suspect). Timings are logged."""
        was = self.scan_le or self.scan_classic
        started = time.monotonic()

        async def stop(name, coro):
            t0 = time.monotonic()
            try:
                await asyncio.wait_for(coro, STOP_TIMEOUT)
            except Exception as error:                   # noqa: BLE001
                log.warning('stop %s failed after %.2fs: %r', name, time.monotonic() - t0, error)
            else:
                log.info('stop %s took %.2fs', name, time.monotonic() - t0)
        jobs = []
        if self.scan_le:
            jobs.append(stop('le scan', self.device.stop_scanning()))
        if self.scan_classic:
            jobs.append(stop('inquiry', self.device.stop_discovery()))
        self.scan_le = self.scan_classic = False
        if jobs:
            await asyncio.gather(*jobs)
        if self._auto_scan_held:
            self._auto_scan_held = False
            self._auto_release()
        if was:
            log.info('scan stopped in %.2fs', time.monotonic() - started)
            self.hub.emit('scan', on=False)
            asyncio.ensure_future(self._resolve_names())

    # ---- bonded / list
    async def list_bonded(self):
        keystore = self.device.keystore
        entries = []
        for name, keys in await keystore.get_all():
            data = keys.to_dict()
            mac = name.split('/')[0].upper()
            seen_name = None
            for transport in ('le', 'classic'):
                info = self.seen.get((transport, mac))
                if info and info.get('name'):
                    seen_name = info['name']
            meta = self.meta.get(mac, {})
            entries.append({'mac': mac, 'key_name': name,
                            'keys': sorted(k for k in data if k != 'address_type'),
                            'connected': self._connection_for(mac) is not None, 'name': seen_name or meta.get('name'),
                            'class': meta.get('class'), 'appearance': meta.get('appearance')})
        return entries

    async def refresh_bonded(self):
        """bonded_macs drives which peers may page us (BtdDevice.allowed_peers) and which meta is persisted."""
        self.bonded_macs = {name.split('/')[0].upper() for name, _ in await self.device.keystore.get_all()}
        if hasattr(self.device, 'allowed_peers'):
            self.device.allowed_peers = frozenset(self.bonded_macs)
        for mac in [m for m in self.meta if m not in self.bonded_macs]:
            del self.meta[mac]
            self._save_meta()

    async def sync_connectable(self):
        """Page scan (inbound classic links) only while a bonded classic HID device exists; never discoverable."""
        want = bool(self.hid and any(self.hid.knows_classic(mac) for mac in self.bonded_macs)) or \
            bool(self.a2dp and any(self.a2dp.knows(mac) for mac in self.bonded_macs))
        if getattr(self.device, 'discoverable', False):
            self.device.discoverable = False
        if bool(self.device.connectable) != want:
            try:
                await asyncio.wait_for(self.device.set_connectable(want), 5)
                log.info('connectable (page scan) -> %s', want)
            except Exception as error:               # noqa: BLE001
                log.warning('set_connectable(%s) failed: %r', want, error)

    async def devices(self):
        """Everything the GNOME shim needs, one entry per MAC: seen (scan) + bonded (+ remembered meta)."""
        now = time.monotonic()
        out = {}
        for (transport, seen_mac), info in self.seen.items():
            mac = self.identity_of.get(seen_mac, seen_mac)
            entry = out.setdefault(mac, {'mac': mac, 'name': None, 'rssi': None, 'class': None, 'appearance': None,
                                         'transports': [], 'age': None})
            entry['transports'].append(transport)
            for key in ('name', 'class', 'appearance'):
                if info.get(key) is not None:
                    entry[key] = info[key]
            age = round(now - info['last'], 1)
            if entry['age'] is None or age < entry['age']:
                entry['age'], entry['rssi'] = age, info.get('rssi')
        for bond in await self.list_bonded():
            entry = out.setdefault(bond['mac'], {'mac': bond['mac'], 'name': None, 'rssi': None, 'class': None,
                                                  'appearance': None, 'transports': [], 'age': None})
            for key in ('name', 'class', 'appearance'):
                if entry[key] is None:
                    entry[key] = bond.get(key)
        for mac, entry in out.items():
            entry['paired'] = mac in self.bonded_macs
            entry['connected'] = self._connection_for(mac) is not None
            entry['hid'] = bool(self.hid and self.hid.attached(mac))
            entry['hid_capable'] = bool(self.hid and self.hid.knows(mac))
            entry['a2dp'] = bool(self.a2dp and self.a2dp.audio_active(mac))
            entry['a2dp_capable'] = bool(self.a2dp and (self.a2dp.knows(mac) or entry.get('class') is not None
                                                        and (entry['class'] >> 8) & 0x1F == 4))
        return sorted(out.values(), key=lambda e: e['mac'])

    async def _resolve_names(self):
        """Classic inquiry results often lack an EIR name: ask for it once, after the scan, sequentially."""
        todo = [mac for (transport, mac), info in self.seen.items()
                if transport == 'classic' and not info.get('name') and not info.get('name_tried')][:8]
        for mac in todo:
            if self.scan_classic or self.device.is_scanning or self._connection_for(mac) is not None:
                return
            self.seen[('classic', mac)]['name_tried'] = True
            try:
                name = await asyncio.wait_for(self.device.request_remote_name(Address(mac, Address.PUBLIC_DEVICE_ADDRESS)), 6)
            except Exception as error:               # noqa: BLE001
                log.info('remote name of %s: %r', mac, error)
                continue
            if name:
                self.seen[('classic', mac)]['name'] = name
                self._remember(mac, name=name)
                self.hub.emit('found', transport='classic', mac=mac, rssi=self.seen[('classic', mac)].get('rssi'),
                              name=name, **{'class': self.seen[('classic', mac)].get('class'), 'appearance': None})

    # ---- connect / pair
    async def _ensure_connected(self, mac, transport):
        connection = self._connection_for(mac)
        if connection is not None:
            return connection
        if transport == 'classic':
            return await asyncio.wait_for(
                self.device.connect(Address(mac, Address.PUBLIC_DEVICE_ADDRESS), transport=PhysicalTransport.BR_EDR,
                                    timeout=CONNECT_TIMEOUT), CONNECT_TIMEOUT + 5)
        info = self.seen.get(('le', mac))
        address_type = info['address_type'] if info else Address.PUBLIC_DEVICE_ADDRESS
        own = OwnAddressType.PUBLIC if self.public_ok else OwnAddressType.RANDOM
        return await asyncio.wait_for(
            self.device.connect(Address(mac, address_type), transport=PhysicalTransport.LE, own_address_type=own,
                                timeout=CONNECT_TIMEOUT), CONNECT_TIMEOUT + 5)

    async def connect(self, mac, transport=None):
        await self._auto_hold()
        try:
            return await self._connect_inner(mac, transport)
        finally:
            self._auto_release()

    async def _connect_inner(self, mac, transport=None):
        mac = valid_mac(mac)
        transport = self._transport_for(mac, transport)
        async with self.lock:
            await self._scan_stop_locked()      # no scan/inquiry during connection setup
            try:
                connection = await self._ensure_connected(mac, transport)
            except Exception as error:           # noqa: BLE001
                raise CommandError('connect failed: %r' % (error,)) from error
        result = {'mac': mac, 'transport': transport, 'handle': connection.handle}
        identity = self.identity_of.get(mac, mac)
        if self.hid is not None and identity in self.bonded_macs:
            try:       # HID is best effort: a non-HID device (or a HID failure) never fails the connect itself
                result['hid'] = await self.hid.setup(connection, identity, transport)
            except Exception as error:           # noqa: BLE001
                log.warning('hid setup for %s failed: %r', mac, error)
                result['hid'] = False
                result['hid_error'] = repr(error)
        if self.a2dp is not None and transport == 'classic' and identity in self.bonded_macs \
                and not result.get('hid'):          # a headset, not a keyboard: A2DP is best effort too
            try:
                result.update(await self.a2dp.setup(connection, identity))
            except Exception as error:           # noqa: BLE001
                log.warning('a2dp setup for %s failed: %r', mac, error)
                result.update(a2dp=False, a2dp_error=repr(error))
        return result

    async def disconnect(self, mac):
        mac = valid_mac(mac)
        connection = self._connection_for(mac)
        if connection is None:
            raise CommandError('not connected')
        try:
            await asyncio.wait_for(connection.disconnect(), 10)
        except Exception as error:               # noqa: BLE001
            raise CommandError('disconnect failed: %r' % (error,)) from error
        return {'mac': mac}

    async def pair(self, mac, transport=None):
        await self._auto_hold()
        try:
            return await self._pair_inner(mac, transport)
        finally:
            self._auto_release()

    async def _pair_inner(self, mac, transport=None):
        mac = valid_mac(mac)
        transport = self._transport_for(mac, transport)
        async with self.lock:
            await self._scan_stop_locked()
            self.initiated.add(mac)
            connection = None
            try:
                connection = await self._ensure_connected(mac, transport)
                self.hub.emit('pairing_start', mac=mac, transport=transport)
                if transport == 'classic':
                    await asyncio.wait_for(connection.authenticate(), PAIR_TIMEOUT)
                else:
                    await asyncio.wait_for(connection.pair(), PAIR_TIMEOUT)
            except Exception as error:           # noqa: BLE001
                self.hub.emit('pairing_failed', mac=mac, transport=transport, error=repr(error))
                if connection is not None:
                    try:
                        await asyncio.wait_for(connection.disconnect(), 5)
                    except Exception:            # noqa: BLE001
                        pass
                raise CommandError('pairing failed: %r' % (error,)) from error
            finally:
                self.initiated.discard(mac)
            self.hub.emit('paired', mac=mac, transport=transport)
        await self.refresh_bonded()
        info = self.seen.get((transport, mac)) or {}
        identity = mac_of(connection.peer_address)       # Bumble swaps in the identity address after SMP
        if identity != mac:
            self.identity_of[mac] = identity
        for key in {mac, identity}:
            self._remember(key, name=info.get('name'), **{'class': info.get('class'),
                                                          'appearance': info.get('appearance')})
        await self.sync_connectable()
        return {'mac': mac, 'transport': transport, 'paired': True}

    async def remove(self, mac):
        await self._auto_hold()
        try:
            return await self._remove_inner(mac)
        finally:
            self._auto_release()

    async def _remove_inner(self, mac):
        mac = valid_mac(mac)
        connection = self._connection_for(mac)
        if connection is not None:
            try:
                await asyncio.wait_for(connection.disconnect(), 5)
            except Exception as error:           # noqa: BLE001
                log.warning('disconnect during remove failed: %r', error)
        removed = []
        for name, _ in await self.device.keystore.get_all():
            if name.split('/')[0].upper() == mac:
                await self.device.keystore.delete(name)
                removed.append(name)
        if not removed:
            raise CommandError('no bond for that address')
        if self.hid is not None:
            self.hid.forget(mac)
        if self.a2dp is not None:
            await self.a2dp.forget(mac)
        await self.refresh_bonded()
        await self.sync_connectable()
        self.hub.emit('removed', mac=mac)
        return {'mac': mac, 'removed': removed}

    async def shutdown(self):
        """Best-effort, bounded: stop scans, disconnect links. Never raises."""
        try:
            if self.scan_timer:
                self.scan_timer.cancel()
            await asyncio.wait_for(self._scan_stop_locked(), 2)
        except Exception as error:               # noqa: BLE001
            log.warning('shutdown scan stop: %r', error)
        if self.hid is not None:
            self.hid.close_all()                 # destroy uhid devices first: no stuck keys in the session
        if self.a2dp is not None:
            await self.a2dp.close_all()          # audio sinks vanish before the links drop
        connections = list(self.device.connections.values())
        if connections:
            await asyncio.wait({asyncio.ensure_future(c.disconnect()) for c in connections}, timeout=1.5)


class ControlServer:
    def __init__(self, core, hub, status_extra, path):
        self.core, self.hub, self.status_extra, self.path = core, hub, status_extra, path
        self.server = None

    async def start(self):
        old = os.umask(0o117)                   # socket created 0660
        try:
            self.server = await asyncio.start_unix_server(self.handle, path=self.path, limit=MAX_LINE)
        finally:
            os.umask(old)
        os.chmod(self.path, 0o660)

    async def stop(self):
        if self.server:
            self.server.close()
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass

    async def handle(self, reader, writer):
        queue = None

        async def send(obj):
            writer.write((json.dumps(obj) + '\n').encode())
            await writer.drain()
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    await send({'ok': False, 'error': 'line too long'})
                    return
                if not line:
                    return
                try:
                    request = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    request = None
                if not isinstance(request, dict):
                    await send({'ok': False, 'error': 'bad json (request must be an object)'})
                    continue
                rid = request.get('id')
                try:
                    cmd = request.get('cmd')
                    if cmd not in COMMANDS:
                        raise CommandError('unknown command')
                    if cmd == 'events':
                        queue = self.hub.subscribe()
                        await send({'id': rid, 'ok': True, 'streaming': True})
                        eof = asyncio.ensure_future(reader.read(1))      # notice client hang-up while idle
                        try:
                            while True:
                                getter = asyncio.ensure_future(queue.get())
                                await asyncio.wait({getter, eof}, return_when=asyncio.FIRST_COMPLETED)
                                if eof.done():
                                    getter.cancel()
                                    return
                                await send(getter.result())
                        finally:
                            eof.cancel()
                    if cmd == 'agent':
                        await self.run_agent(rid, reader, send)
                        return
                    if cmd == 'agent_reply':
                        raise CommandError('agent_reply is only valid on an agent connection')
                    result = await asyncio.wait_for(self.dispatch(cmd, request), 120)
                    await send({'id': rid, 'ok': True, **result})
                except CommandError as error:
                    await send({'id': rid, 'ok': False, 'error': str(error)})
                except asyncio.TimeoutError:
                    await send({'id': rid, 'ok': False, 'error': 'command timed out'})
                except (ConnectionError, asyncio.CancelledError):
                    raise
                except Exception as error:       # noqa: BLE001
                    log.exception('command failed')
                    await send({'id': rid, 'ok': False, 'error': repr(error)})
        except (ConnectionError, asyncio.CancelledError):
            pass
        finally:
            if queue is not None:
                self.hub.unsubscribe(queue)
            writer.close()

    async def run_agent(self, rid, reader, send):
        """Connection turns into the (single) pairing agent channel until it closes. A newer agent replaces
        an older one; when the agent goes away btd falls back to its built-in auto-accept."""
        agent = AgentConn(send)
        old, self.core.agent = self.core.agent, agent
        if old is not None:
            old.close()
        await send({'id': rid, 'ok': True, 'agent': True})
        log.info('pairing agent registered')
        try:
            while True:
                try:
                    line = await reader.readline()
                except (ValueError, asyncio.LimitOverrunError):
                    return
                if not line:
                    return
                try:
                    message = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(message, dict) and message.get('cmd') == 'agent_reply' \
                        and isinstance(message.get('req'), int):
                    agent.reply(message['req'], message)
        finally:
            agent.close()
            if self.core.agent is agent:
                self.core.agent = None
            log.info('pairing agent gone')

    async def dispatch(self, cmd, request):
        core = self.core
        if cmd == 'status':
            return {'status': self.status_extra()}
        if cmd == 'scan':
            mode = request.get('mode')
            if mode not in ('on', 'off'):
                raise CommandError('mode must be on or off')
            return await core.scan(mode == 'on', request.get('seconds'))
        if cmd == 'list':
            return {'bonded': await core.list_bonded()}
        if cmd == 'devices':
            return {'devices': await core.devices()}
        if cmd in ('pair', 'connect'):
            return await getattr(core, cmd)(request.get('mac'), request.get('transport'))
        if cmd in ('disconnect', 'remove'):
            return await getattr(core, cmd)(request.get('mac'))
        raise CommandError('unknown command')


# ---------------------------------------------------------------- process-level glue
def read_ticks(pid):
    return int(Path('/proc/%d/stat' % pid).read_text().rsplit(')', 1)[1].split()[19])


def take_pidfile(path):
    """Single-instance lock held for the process lifetime. Returns the open fd."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise SystemExit('another btd instance holds ' + path)
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps({'pid': os.getpid(), 'start_ticks': read_ticks(os.getpid())}).encode())
    return fd


def socket_alive(path):
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(1)
    try:
        probe.connect(path)
        return True
    except OSError:
        return False
    finally:
        probe.close()


def load_static_address(path):
    try:
        text = Path(path).read_text().strip()
        if MAC_RE.fullmatch(text):
            return Address(text, Address.RANDOM_DEVICE_ADDRESS)
    except OSError:
        pass
    address = Address.generate_static_address()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, 'w') as output:
        output.write(mac_of(address) + '\n')
    return address


class Daemon:
    def __init__(self, args, open_transport=None):
        self.args = args
        self.open_transport = open_transport
        self.hub = Hub()
        self.transport = None
        self.device = None
        self.core = None
        self.server = None
        self.stop_event = asyncio.Event()
        self.exit_code = 0
        self.started = time.time()
        self.addr_info = {'source': None, 'requested': None, 'verified': False, 'reason': None}
        self.ready = False
        self.stop_requested_at = None

    def request_stop(self, code, why):
        if not self.stop_event.is_set():
            log.warning('stop requested: %s (exit %d)', why, code)
            self.exit_code = code
            self.stop_requested_at = time.monotonic()
            self.stop_event.set()

    def status(self):
        node = self.transport.node if self.transport else None
        return {'ready': self.ready, 'pid': os.getpid(), 'uptime': round(time.time() - self.started, 1),
                'address': mac_of(self.device.public_address) if self.device else None,
                'address_info': self.addr_info,
                'scanning': {'le': self.core.scan_le, 'classic': self.core.scan_classic} if self.core else None,
                'connections': [mac_of(c.peer_address) for c in self.device.connections.values()] if self.device else [],
                'connectable': bool(self.device.connectable) if self.device else None,
                'discoverable': bool(self.device.discoverable) if self.device else None,
                'agent': bool(self.core and self.core.agent),
                'hid': self.core.hid.status() if self.core and self.core.hid else None,
                'a2dp': self.core.a2dp.status() if self.core and self.core.a2dp else None,
                'empty_reads': node.empty_reads if node else None,
                'transport_error': repr(self.transport.error) if self.transport and self.transport.error else None}

    async def _read_bdaddr(self):
        try:
            text = Path(self.args.bdaddr_file).read_text()
        except OSError as error:
            self.addr_info.update(source='fallback', reason='cannot read bt_addr: %r' % (error,))
            return None
        address = parse_bdaddr_text(text)
        if address is None:
            self.addr_info.update(source='fallback', reason='bt_addr content invalid')
        return address

    def _install_address_hook(self, wanted):
        """Set the MTK public address right after the power-on HCI reset, before Read_BD_ADDR."""
        from stpbt_transport import set_public_address
        host = self.device.host
        original = host.reset

        async def reset_then_set(*a, **k):
            await original(*a, **k)
            if wanted is None:
                return
            try:
                await asyncio.wait_for(set_public_address(self.device, wanted), 5)
                self.addr_info.update(source='efs', requested=wanted)
            except Exception as error:           # noqa: BLE001
                if self.transport.error:
                    raise
                self.addr_info.update(source='fallback', reason='set_bd_addr failed: %r' % (error,))
                log.error('MTK Set_BD_ADDR failed, falling back: %r', error)
        host.reset = reset_then_set

    async def run(self):
        args = self.args
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda s=sig: self.request_stop(0, 'signal %d' % s))
        if self.open_transport is None:
            from stpbt_transport import open_stpbt_transport as opener
            self.open_transport = opener
        os.makedirs(os.path.dirname(args.keys), mode=0o700, exist_ok=True)
        watcher = None
        try:
            if os.path.exists(args.sock):
                if socket_alive(args.sock):
                    raise RuntimeError('control socket already live')
                os.unlink(args.sock)
            wanted = await self._read_bdaddr()
            log.info('opening %s', args.node)
            self.transport = await self.open_transport(args.node, open_timeout=OPEN_TIMEOUT)
            log.info('node open')
            watcher = asyncio.ensure_future(self._watch_transport())
            source, sink = self.transport
            self.device = BtdDevice.with_hci('tablet-bt', load_static_address(args.static_addr), source, sink)
            self.device.classic_enabled = True
            self.device.discoverable = False      # Bumble defaults are True/True/accept-any: b3 was discoverable
            self.device.connectable = False       # page scan is only enabled by Core.sync_connectable()
            self.device.keystore = SecureJsonKeyStore(KEY_NAMESPACE, args.keys)
            self._install_address_hook(wanted)
            power = asyncio.ensure_future(self.device.power_on())
            done, _ = await asyncio.wait({power, asyncio.ensure_future(self.stop_event.wait())},
                                         timeout=POWER_ON_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            if power not in done:
                power.cancel()
                raise RuntimeError('power_on interrupted or timed out')
            power.result()
            public_ok = False
            if self.addr_info['source'] == 'efs':
                actual = mac_of(self.device.public_address)
                if actual == self.addr_info['requested']:
                    self.addr_info['verified'] = True
                    public_ok = True
                else:
                    self.addr_info.update(source='fallback',
                                          reason='Read_BD_ADDR %s != requested %s' % (actual, self.addr_info['requested']))
            if not public_ok:
                log.error('PUBLIC ADDRESS NOT SET (%s): LE uses static random %s; classic keeps the chip default %s',
                          self.addr_info['reason'], mac_of(self.device.static_address),
                          mac_of(self.device.public_address))
            else:
                log.info('public address %s verified', mac_of(self.device.public_address))
            import btd_hid
            hid = btd_hid.HidManager(self.hub, uhid_open=lambda: btd_hid.Uhid.open(args.uhid),
                                     cache_path=args.hid_cache)
            a2dp = None
            if not args.no_a2dp:
                import btd_a2dp
                a2dp = btd_a2dp.A2dpManager(self.hub, cache_path=args.a2dp_cache,
                                            pulse=btd_a2dp.Pulse(pactl=args.pactl, parec=args.parec))
                await a2dp.startup()                 # orphan sinks of a crashed previous btd
            self.core = Core(self.device, self.hub, public_ok=public_ok, meta_path=args.meta, hid=hid, a2dp=a2dp)
            try:                                 # b6: auto-reconnect of bonded LE HID devices (opt-out flag file)
                import btd_autoreconnect
                self.core.auto = btd_autoreconnect.AutoReconnect(
                    self.core, mac_of, lambda: OwnAddressType.PUBLIC if public_ok else OwnAddressType.RANDOM,
                    PhysicalTransport.LE)
                self.core.auto.start()
            except Exception as error:           # noqa: BLE001
                log.warning('auto-reconnect unavailable: %r', error)
            await self.core.refresh_bonded()
            await self.core.sync_connectable()
            self.server = ControlServer(self.core, self.hub, self.status, args.sock)
            await self.server.start()
            self.ready = True
            log.info('READY')
            await self.stop_event.wait()
        except BaseException as error:           # noqa: BLE001
            if not isinstance(error, asyncio.CancelledError):
                log.error('fatal: %r', error)
            if self.exit_code == 0 and not self.stop_event.is_set():
                self.exit_code = 2 if (self.transport and self.transport.error) else 1
        finally:
            await self._close(watcher)
        return self.exit_code

    async def _watch_transport(self):
        while True:
            if self.transport.error:
                self.request_stop(2, 'transport error: %r' % (self.transport.error,))
                return
            await asyncio.sleep(0.1)

    async def _close(self, watcher):
        self.ready = False
        if self.stop_requested_at is None:
            self.stop_requested_at = time.monotonic()
        timer = threading.Timer(SHUTDOWN_WATCHDOG, lambda: _watchdog_fire())   # watchdog: fd closes at process exit
        timer.daemon = True
        timer.start()
        if self.core is not None and self.core.auto is not None and self.core.auto.task is not None:
            self.core.auto.task.cancel()         # b6: no new scans/connects while shutting down
        if self.core is not None and self.core.hid is not None:
            self.core.hid.close_all()            # virtual input devices vanish even if the transport is dead
        if self.core is not None and self.core.a2dp is not None:
            try:                                 # audio sinks vanish too (bounded; the watchdog backs this up)
                await asyncio.wait_for(self.core.a2dp.close_all(), 3.5)
            except Exception as error:           # noqa: BLE001
                log.error('a2dp close failed: %r', error)
        if self.server:
            await self.server.stop()
        if self.core and not (self.transport and self.transport.error):
            await self.core.shutdown()
        if watcher:
            watcher.cancel()
        if self.transport is not None:
            try:
                await self.transport.close()
                log.info('node closed')
            except Exception as error:           # noqa: BLE001
                log.error('close failed: %r', error)
                self.exit_code = self.exit_code or 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--node', default=os.environ.get('BTD_NODE', NODE))
    parser.add_argument('--sock', default=SOCK)
    parser.add_argument('--keys', default=KEYS)
    parser.add_argument('--static-addr', default=STATIC_ADDR_FILE)
    parser.add_argument('--bdaddr-file', default=BDADDR_FILE)
    parser.add_argument('--pidfile', default=PIDFILE)
    parser.add_argument('--uhid', default=os.environ.get('BTD_UHID', UHID))
    parser.add_argument('--hid-cache', default=HID_CACHE)
    parser.add_argument('--meta', default=META)
    parser.add_argument('--a2dp-cache', default=A2DP_CACHE)
    parser.add_argument('--pactl', default=os.environ.get('BTD_PACTL', 'pactl'))
    parser.add_argument('--parec', default=os.environ.get('BTD_PAREC', 'parec'))
    parser.add_argument('--no-a2dp', action='store_true', help='disable the A2DP source')
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    lock_fd = take_pidfile(args.pidfile)         # before touching the node
    try:
        code = asyncio.run(Daemon(args).run())
    finally:
        try:
            os.unlink(args.pidfile)
        except OSError:
            pass
        os.close(lock_fd)
    return code


if __name__ == '__main__':
    sys.exit(main())
