"""b6 (2026-11-20): auto-reconnect of bonded LE HID devices (mice/keyboards that were switched off and on again).

Before b6 btd only connected on an explicit command, so a bonded LE mouse that restarted advertised into the void and the
user had to pair again. This module keeps a QUIET, LOW-DUTY passive LE scan running while a bonded LE HID device is not
connected; when an advertisement is the bonded device (its identity address, or a resolvable private address that its
stored IRK resolves to) it stops the scan, connects to that exact address, re-encrypts with the stored LTK and attaches
the HID (hid.setup). Nothing else in btd sees these advertisements (no 'found' events, no device-list noise).

Power: the scan only runs while a bonded LE HID device is missing, passive, ~SCAN_WINDOW/SCAN_INTERVAL duty. Opt-out:
touch /usr/local/etc/no-btd-autoreconnect (checked every tick, no restart needed).
Explicit commands (scan/connect/pair/remove) pause it first and resume afterwards (Core calls pause()/resume()).
"""
import asyncio
import logging
import os
import time

log = logging.getLogger('btd.auto')

FLAG_OFF = '/usr/local/etc/no-btd-autoreconnect'
SCAN_INTERVAL_MS = 1280.0
SCAN_WINDOW_MS = 128.0           # 10 % duty
TICK_S = 4.0
CONNECT_TIMEOUT = 15.0
SETUP_TIMEOUT = 60.0
BACKOFF = (2.0, 5.0, 10.0, 30.0)


class AutoReconnect:
    def __init__(self, core, mac_of, own_type, transport, flag_path=FLAG_OFF):
        self.core = core
        self.mac_of = mac_of         # Address -> 'AA:BB:..' (btd.mac_of)
        self.own_type = own_type     # () -> OwnAddressType
        self.transport = transport   # LE PhysicalTransport
        self.flag_path = flag_path
        self.holds = 0               # explicit commands in progress
        self.scanning = False
        self.busy = None             # mac being connected
        self.task = None
        self.fail = {}               # mac -> (count, not_before)
        self.hits = 0

    # ---- lifecycle
    def start(self):
        self.task = asyncio.ensure_future(self._run())

    async def stop(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except BaseException:    # noqa: BLE001
                pass
        await self._scan_off()

    async def pause(self):
        self.holds += 1
        await self._scan_off()
        # a connection attempt of ours in flight must finish before the radio is used by someone else
        for _ in range(200):
            if self.busy is None:
                break
            await asyncio.sleep(0.1)

    def resume(self):
        self.holds = max(0, self.holds - 1)

    # ---- targets
    def targets(self):
        """Bonded LE HID devices that are not connected right now."""
        hid = self.core.hid
        if hid is None:
            return set()
        out = set()
        for mac in self.core.bonded_macs:
            if hid.cache.get(mac, {}).get('transport') != 'le':
                continue
            if self.core._connection_for(mac) is not None:
                continue
            out.add(mac)
        return out

    def _enabled(self):
        return self.holds == 0 and not os.path.exists(self.flag_path) \
            and not (self.core.scan_le or self.core.scan_classic)

    # ---- scan control
    async def _scan_on(self):
        if self.scanning:
            return
        try:
            await asyncio.wait_for(self.core.device.start_scanning(
                active=False, scan_interval=SCAN_INTERVAL_MS, scan_window=SCAN_WINDOW_MS, filter_duplicates=False,
                own_address_type=self.own_type()), 5)
            self.scanning = True
            log.info('auto-reconnect scan on (%.0f/%.0f ms) for %s', SCAN_WINDOW_MS, SCAN_INTERVAL_MS,
                     sorted(self.targets()))
        except Exception as error:   # noqa: BLE001
            log.warning('auto-reconnect scan start failed: %r', error)

    async def _scan_off(self):
        if not self.scanning:
            return
        self.scanning = False
        try:
            await asyncio.wait_for(self.core.device.stop_scanning(), 5)
            log.info('auto-reconnect scan off')
        except Exception as error:   # noqa: BLE001
            log.warning('auto-reconnect scan stop failed: %r', error)

    async def _run(self):
        while True:
            try:
                await asyncio.sleep(TICK_S)
                want = self._enabled() and self.busy is None and bool(self.targets())
                if want and not self.scanning:
                    await self._scan_on()
                elif not want and self.scanning and self.busy is None:
                    await self._scan_off()
            except asyncio.CancelledError:
                raise
            except Exception as error:   # noqa: BLE001
                log.warning('auto-reconnect tick: %r', error)

    # ---- advertisement hook (called by Core._on_adv; synchronous, must be cheap)
    def match(self, adv):
        """Identity MAC of the bonded target this advertisement belongs to, or None."""
        if not self.scanning or self.busy is not None:
            return None
        address = adv.address
        targets = self.targets()
        from_mac = self.mac_of(address)
        if from_mac in targets:
            return from_mac
        resolver = getattr(self.core.device, 'address_resolver', None)
        if resolver is not None and getattr(address, 'is_resolvable', False):
            try:
                resolved = resolver.resolve(address)
            except Exception:        # noqa: BLE001
                resolved = None
            if resolved is not None and self.mac_of(resolved) in targets:
                return self.mac_of(resolved)
        return None

    def on_adv(self, adv):
        if not getattr(adv, 'is_connectable', True):
            return
        identity = self.match(adv)
        if identity is None:
            return
        count, not_before = self.fail.get(identity, (0, 0.0))
        if time.monotonic() < not_before:
            return
        self.busy = identity
        self.hits += 1
        asyncio.ensure_future(self._reconnect(identity, adv.address))

    async def _reconnect(self, identity, address):
        started = time.monotonic()
        ok = False
        connection = None
        try:
            await self._scan_off()
            log.info('auto-reconnect: %s advertising as %s, connecting', identity, address)
            connection = await asyncio.wait_for(self.core.device.connect(
                address, transport=self.transport, own_address_type=self.own_type(),
                timeout=CONNECT_TIMEOUT), CONNECT_TIMEOUT + 5)
            hid = self.core.hid
            result = await asyncio.wait_for(hid.setup(connection, identity, 'le'), SETUP_TIMEOUT)
            ok = bool(result)
            log.info('auto-reconnect: %s hid attached=%s in %.1fs', identity, ok, time.monotonic() - started)
        except asyncio.CancelledError:
            raise
        except Exception as error:   # noqa: BLE001
            log.warning('auto-reconnect: %s failed after %.1fs: %r', identity, time.monotonic() - started, error)
        finally:
            if ok:
                self.fail.pop(identity, None)
            else:
                count = self.fail.get(identity, (0, 0.0))[0] + 1
                self.fail[identity] = (count, time.monotonic() + BACKOFF[min(count, len(BACKOFF)) - 1])
                if connection is not None:
                    try:
                        await asyncio.wait_for(connection.disconnect(), 5)
                    except Exception:    # noqa: BLE001
                        pass
            self.busy = None
