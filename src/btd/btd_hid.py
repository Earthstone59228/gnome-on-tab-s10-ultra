"""btd_hid: HID host for btd. Peer keyboards / mice / gamepads become /dev/uhid devices.

Classic (BR/EDR) HIDP over L2CAP PSM 0x11 (control) / 0x13 (interrupt); LE HID-over-GATT (HOGP, service 0x1812).
Bumble 0.0.236 ships bumble.hid (classic HIDP message encoding, Host/Device roles) but nothing for HOGP and its
hid.Host keeps ONE peer connection and registers the PSM servers itself, so only its message classes/constants are
reused here; the per-link bookkeeping, SDP/GATT discovery and the uhid side are ours (~400 lines).

Security: HID channels are only accepted from BONDED peers on an ENCRYPTED link (btd also refuses the inbound ACL
link itself from anyone else, see btd.BtdDevice). The report descriptor is capped at 4096 bytes (uhid limit).
"""
import asyncio
import errno
import json
import logging
import os
import struct
import time

from bumble import hid as bhid
from bumble import sdp
from bumble.core import UUID
from bumble.l2cap import ClassicChannelSpec

log = logging.getLogger('btd.hid')

# ---------------------------------------------------------------- uhid wire format (linux/uhid.h, packed, LE)
UHID_DESTROY, UHID_START, UHID_STOP, UHID_OPEN, UHID_CLOSE, UHID_OUTPUT = 1, 2, 3, 4, 5, 6
UHID_GET_REPORT, UHID_GET_REPORT_REPLY, UHID_CREATE2, UHID_INPUT2 = 9, 10, 11, 12
UHID_SET_REPORT, UHID_SET_REPORT_REPLY = 13, 14
UHID_FEATURE_REPORT, UHID_OUTPUT_REPORT, UHID_INPUT_REPORT = 0, 1, 2          # enum uhid_report_type
UHID_DATA_MAX = 4096
HID_MAX_DESCRIPTOR_SIZE = 4096
BUS_BLUETOOTH = 0x05
# sizeof(struct uhid_event) = 4 + sizeof(union) = 4 + 4376: the largest member (create2) is 4372 bytes but the union
# is rounded up to 8 because uhid_start_req (a __u64, not packed) forces 8-byte alignment. The tests compile
# linux/uhid.h to check this (an earlier hand count said 4376 total).
UHID_EVENT_SIZE = 4 + 4376

CREATE2_HEAD = struct.Struct('<128s64s64sHHIIII')       # name phys uniq rd_size bus vendor product version country

# HIDP (Bluetooth HID profile) header: high nibble = message type, low nibble = parameter
HIDP_HANDSHAKE, HIDP_CONTROL, HIDP_GET_REPORT, HIDP_SET_REPORT, HIDP_DATA = 0x0, 0x1, 0x4, 0x5, 0xA
HIDP_RTYPE_INPUT, HIDP_RTYPE_OUTPUT, HIDP_RTYPE_FEATURE = 1, 2, 3
UHID_TO_HIDP_RTYPE = {UHID_FEATURE_REPORT: HIDP_RTYPE_FEATURE, UHID_OUTPUT_REPORT: HIDP_RTYPE_OUTPUT,
                      UHID_INPUT_REPORT: HIDP_RTYPE_INPUT}
HID_SERVICE_CLASS = UUID.from_16_bits(0x1124, 'HID')
PNP_SERVICE_CLASS = UUID.from_16_bits(0x1200, 'PnP Information')
ATTR_SERVICE_NAME, ATTR_HID_COUNTRY, ATTR_HID_DESCRIPTOR_LIST = 0x0100, 0x0207, 0x0206
ATTR_PNP_VENDOR, ATTR_PNP_PRODUCT, ATTR_PNP_VERSION = 0x0201, 0x0202, 0x0203
REQUEST_TIMEOUT = 2.0


def mac_of(address):
    return address.to_string(with_type_qualifier=False).upper()


def uhid_create2(name, phys, uniq, descriptor, vendor=0, product=0, version=0, country=0, bus=BUS_BLUETOOTH):
    if not 0 < len(descriptor) <= HID_MAX_DESCRIPTOR_SIZE:
        raise ValueError('report descriptor size %d not in 1..%d' % (len(descriptor), HID_MAX_DESCRIPTOR_SIZE))
    head = CREATE2_HEAD.pack(name.encode()[:127], phys.encode()[:63], uniq.encode()[:63], len(descriptor), bus,
                             vendor, product, version, country)
    return struct.pack('<I', UHID_CREATE2) + head + bytes(descriptor)


def uhid_input2(data):
    if len(data) > UHID_DATA_MAX:
        raise ValueError('input report too large')
    return struct.pack('<IH', UHID_INPUT2, len(data)) + bytes(data)


def uhid_destroy():
    return struct.pack('<I', UHID_DESTROY)


def uhid_get_report_reply(request_id, err, data=b''):
    return struct.pack('<IIHH', UHID_GET_REPORT_REPLY, request_id, err, len(data)) + bytes(data)


def uhid_set_report_reply(request_id, err):
    return struct.pack('<IIH', UHID_SET_REPORT_REPLY, request_id, err)


def parse_uhid_event(buf):
    """Kernel -> us. Short reads are zero-extended (uhid.h: 'user-space shall extend them with 0s')."""
    buf = bytes(buf).ljust(UHID_EVENT_SIZE, b'\0')
    (kind,) = struct.unpack_from('<I', buf)
    event = {'type': kind}
    if kind == UHID_OUTPUT:        # data[4096] size(u16) rtype(u8)
        size, rtype = struct.unpack_from('<HB', buf, 4 + UHID_DATA_MAX)
        event.update(data=buf[4:4 + min(size, UHID_DATA_MAX)], rtype=rtype)
    elif kind == UHID_GET_REPORT:  # id(u32) rnum(u8) rtype(u8)
        event['id'], event['rnum'], event['rtype'] = struct.unpack_from('<IBB', buf, 4)
    elif kind == UHID_SET_REPORT:  # id(u32) rnum(u8) rtype(u8) size(u16) data[4096]
        event['id'], event['rnum'], event['rtype'], size = struct.unpack_from('<IBBH', buf, 4)
        event['data'] = buf[12:12 + min(size, UHID_DATA_MAX)]
    elif kind == UHID_START:
        (event['dev_flags'],) = struct.unpack_from('<Q', buf, 4)
    return event


class Uhid:
    """One /dev/uhid file descriptor = one virtual HID device. `handler(event_dict)` runs on the event loop."""

    def __init__(self, fd, handler):
        self.fd = fd
        self.handler = handler
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.loop.add_reader(fd, self._readable)

    @staticmethod
    def open(path):
        return os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)

    def _readable(self):
        while not self.closed:
            try:
                buf = os.read(self.fd, UHID_EVENT_SIZE)
            except BlockingIOError:
                return
            except OSError as error:
                log.warning('uhid read: %r', error)
                self._fail()
                return
            if not buf:
                self._fail()
                return
            try:
                self.handler(parse_uhid_event(buf))
            except Exception:                                     # noqa: BLE001
                log.exception('uhid event handler')

    def _fail(self):
        self.close(destroy=False)
        self.handler({'type': UHID_STOP, 'fatal': True})

    def write(self, payload):
        if self.closed:
            return False
        try:
            os.write(self.fd, payload)
            return True
        except OSError as error:
            log.warning('uhid write failed: %r', error)
            return False

    def close(self, destroy=True):
        if self.closed:
            return
        if destroy:
            self.write(uhid_destroy())
        self.closed = True
        try:
            self.loop.remove_reader(self.fd)
        except (ValueError, OSError):
            pass
        try:
            os.close(self.fd)
        except OSError:
            pass


# ---------------------------------------------------------------- SDP (classic)
def _find(attributes, attribute_id):
    for attribute in attributes:
        if attribute.id == attribute_id:
            return attribute.value
    return None


def parse_hid_sdp(attributes):
    """HID service record attributes -> {'descriptor': bytes, 'name': str|None, 'country': int} or None."""
    listing = _find(attributes, ATTR_HID_DESCRIPTOR_LIST)
    if listing is None or listing.type != sdp.DataElement.SEQUENCE:
        return None
    descriptor = None
    for entry in listing.value:
        if entry.type == sdp.DataElement.SEQUENCE and len(entry.value) >= 2 and entry.value[0].value == 0x22 \
                and entry.value[1].type == sdp.DataElement.TEXT_STRING:
            descriptor = bytes(entry.value[1].value)
            break
    if not descriptor or len(descriptor) > HID_MAX_DESCRIPTOR_SIZE:
        return None
    name = _find(attributes, ATTR_SERVICE_NAME)
    country = _find(attributes, ATTR_HID_COUNTRY)
    return {'descriptor': descriptor,
            'name': bytes(name.value).decode('utf-8', 'replace') if name is not None else None,
            'country': int(country.value) if country is not None and isinstance(country.value, int) else 0}


async def sdp_query_hid(connection):
    """Returns the parsed HID record (+ vendor/product/version from the PnP record) or None if not a HID device."""
    client = sdp.Client(connection)
    await client.connect()
    try:
        records = await client.search_attributes([HID_SERVICE_CLASS], [(0, 0xFFFF)])
        info = None
        for attributes in records:
            info = parse_hid_sdp(attributes)
            if info:
                break
        if info is None:
            return None
        info.update(vendor=0, product=0, version=0)
        try:
            for attributes in await client.search_attributes([PNP_SERVICE_CLASS], [ATTR_PNP_VENDOR, ATTR_PNP_PRODUCT,
                                                                                   ATTR_PNP_VERSION]):
                for key, attribute_id in (('vendor', ATTR_PNP_VENDOR), ('product', ATTR_PNP_PRODUCT),
                                          ('version', ATTR_PNP_VERSION)):
                    value = _find(attributes, attribute_id)
                    if value is not None and isinstance(value.value, int):
                        info[key] = value.value
                break
        except Exception as error:                               # noqa: BLE001
            log.info('no PnP record: %r', error)
        return info
    finally:
        try:
            await client.disconnect()
        except Exception:                                        # noqa: BLE001
            pass


# ---------------------------------------------------------------- per-device link
class HidLink:
    """Common part: owns the uhid device of one peer."""

    transport = '?'

    def __init__(self, manager, connection, mac):
        self.manager, self.connection, self.mac = manager, connection, mac
        self.uhid = None
        self.info = None
        self.dead = False

    def create_uhid(self, info):
        self.info = info
        name = info.get('name') or self.manager.names.get(self.mac) or self.mac
        fd = self.manager.uhid_open()
        self.uhid = Uhid(fd, self.on_uhid_event)
        phys = 'btd/' + (self.manager.adapter or 'hci0')
        if not self.uhid.write(uhid_create2(name, phys, self.mac.lower(), info['descriptor'], info.get('vendor', 0),
                                            info.get('product', 0), info.get('version', 0), info.get('country', 0))):
            self.uhid.close(destroy=False)
            self.uhid = None
            raise RuntimeError('UHID_CREATE2 rejected')
        log.info('uhid device for %s (%s) created, descriptor %d bytes', self.mac, name, len(info['descriptor']))

    def input(self, data):
        if self.uhid is not None and not self.dead:
            self.uhid.write(uhid_input2(data))

    def on_uhid_event(self, event):
        kind = event['type']
        if kind == UHID_STOP and event.get('fatal'):
            self.manager.detach(self.mac, 'uhid failed')
        elif kind == UHID_OUTPUT:
            asyncio.ensure_future(self.send_output(event['rtype'], event['data']))
        elif kind == UHID_GET_REPORT:
            asyncio.ensure_future(self._get_report(event))
        elif kind == UHID_SET_REPORT:
            asyncio.ensure_future(self._set_report(event))
        else:
            log.debug('uhid event %s %s', self.mac, kind)

    async def _get_report(self, event):
        try:
            data = await asyncio.wait_for(self.get_report(event['rtype'], event['rnum']), REQUEST_TIMEOUT + 1)
            payload = uhid_get_report_reply(event['id'], 0, data)
        except Exception as error:                               # noqa: BLE001
            log.info('get_report failed: %r', error)
            payload = uhid_get_report_reply(event['id'], errno.EIO if not isinstance(error, asyncio.TimeoutError)
                                            else errno.ETIMEDOUT)
        if self.uhid is not None:
            self.uhid.write(payload)

    async def _set_report(self, event):
        try:
            await asyncio.wait_for(self.set_report(event['rtype'], event['rnum'], event['data']), REQUEST_TIMEOUT + 1)
            err = 0
        except Exception as error:                               # noqa: BLE001
            log.info('set_report failed: %r', error)
            err = errno.EIO
        if self.uhid is not None:
            self.uhid.write(uhid_set_report_reply(event['id'], err))

    def teardown(self):
        self.dead = True
        if self.uhid is not None:
            self.uhid.close()
            self.uhid = None


async def _quiet_disconnect(channel):
    try:
        await asyncio.wait_for(channel.disconnect(), 3)
    except Exception:                                            # noqa: BLE001
        pass


class ClassicHidLink(HidLink):
    transport = 'classic'

    def __init__(self, manager, connection, mac):
        super().__init__(manager, connection, mac)
        self.ctrl = None
        self.intr = None
        self.pending = None      # future for the outstanding GET_REPORT / SET_REPORT answer on the control channel
        self.starting = False

    def set_channel(self, psm, channel):
        if psm == bhid.HID_CONTROL_PSM:
            self.ctrl = channel
            channel.sink = self.on_ctrl
        else:
            self.intr = channel
            channel.sink = self.on_intr
        channel.on('close', lambda: self.manager.detach(self.mac, 'l2cap channel closed'))

    def teardown(self):
        super().teardown()
        channels, self.ctrl, self.intr = (self.ctrl, self.intr), None, None
        for channel in channels:                      # no half-open HID channels left behind a failed setup
            if channel is not None:
                asyncio.ensure_future(_quiet_disconnect(channel))

    # HIDP --------------------------------------------------------------------------------------------
    def on_intr(self, pdu):
        if not pdu:
            return
        if pdu[0] >> 4 == HIDP_DATA and pdu[0] & 0x0F == HIDP_RTYPE_INPUT:
            self.input(pdu[1:])

    def on_ctrl(self, pdu):
        if not pdu:
            return
        kind, param = pdu[0] >> 4, pdu[0] & 0x0F
        if kind == HIDP_CONTROL and param == bhid.Message.ControlCommand.VIRTUAL_CABLE_UNPLUG:
            log.info('%s sent VIRTUAL_CABLE_UNPLUG', self.mac)
            self.manager.hub.emit('hid_unplug', mac=self.mac)
            self.manager.detach(self.mac, 'virtual cable unplug')
            asyncio.ensure_future(self.manager.disconnect(self.connection))
        elif self.pending is not None and not self.pending.done() and kind in (HIDP_HANDSHAKE, HIDP_DATA):
            self.pending.set_result((kind, param, bytes(pdu[1:])))

    async def _request(self, message):
        if self.ctrl is None:
            raise RuntimeError('no control channel')
        if self.pending is not None and not self.pending.done():
            raise RuntimeError('request already pending')
        self.pending = asyncio.get_running_loop().create_future()
        try:
            self.ctrl.write(bytes(message))
            return await asyncio.wait_for(self.pending, REQUEST_TIMEOUT)
        finally:
            self.pending = None

    async def get_report(self, uhid_rtype, report_id):
        hidp_type = UHID_TO_HIDP_RTYPE.get(uhid_rtype, HIDP_RTYPE_FEATURE)
        kind, param, data = await self._request(
            bhid.GetReportMessage(report_type=hidp_type, report_id=report_id, buffer_size=UHID_DATA_MAX // 8))
        if kind != HIDP_DATA:
            raise RuntimeError('handshake %d' % param)
        return data

    async def set_report(self, uhid_rtype, report_id, data):
        hidp_type = UHID_TO_HIDP_RTYPE.get(uhid_rtype, HIDP_RTYPE_FEATURE)
        kind, param, _ = await self._request(bhid.SetReportMessage(report_type=hidp_type, data=bytes(data)))
        if kind != HIDP_HANDSHAKE or param != bhid.Message.Handshake.SUCCESSFUL:
            raise RuntimeError('handshake %d' % param)

    async def send_output(self, rtype, data):
        """uhid OUTPUT (e.g. keyboard LEDs): rtype OUTPUT -> interrupt channel DATA|OUTPUT; others via SET_REPORT."""
        if rtype == UHID_OUTPUT_REPORT and self.intr is not None:
            self.intr.write(bytes([(HIDP_DATA << 4) | HIDP_RTYPE_OUTPUT]) + bytes(data))
        else:
            await self.set_report(rtype, data[0] if data else 0, data)


class LeHidLink(HidLink):
    """HID over GATT (HOGP). Reports are GATT 'Report' characteristics (0x2A4D) tagged by a Report Reference
    descriptor (id, type)."""
    transport = 'le'

    def __init__(self, manager, connection, mac):
        super().__init__(manager, connection, mac)
        self.reports = {}        # (type, id) -> characteristic proxy

    async def discover(self):
        from bumble import gatt
        client = self.connection.gatt_client
        services = await client.discover_service(gatt.GATT_HUMAN_INTERFACE_DEVICE_SERVICE)
        if not services:
            return None
        service = services[0]
        chars = await client.discover_characteristics([], service)
        by_uuid = {}
        for char in chars:
            by_uuid.setdefault(char.uuid, []).append(char)
        if gatt.GATT_REPORT_MAP_CHARACTERISTIC not in by_uuid:
            return None
        descriptor = bytes(await client.read_value(by_uuid[gatt.GATT_REPORT_MAP_CHARACTERISTIC][0]))
        if not descriptor or len(descriptor) > HID_MAX_DESCRIPTOR_SIZE:
            raise RuntimeError('bad Report Map size %d' % len(descriptor))
        country = 0
        for char in by_uuid.get(gatt.GATT_HID_INFORMATION_CHARACTERISTIC, [])[:1]:
            value = bytes(await client.read_value(char))
            if len(value) >= 3:
                country = value[2]
        for char in by_uuid.get(gatt.GATT_PROTOCOL_MODE_CHARACTERISTIC, [])[:1]:
            try:
                await client.write_value(char, b'\x01', with_response=False)      # Report Protocol Mode
            except Exception as error:                                           # noqa: BLE001
                log.info('protocol mode write: %r', error)
        for char in by_uuid.get(gatt.GATT_REPORT_CHARACTERISTIC, []):
            await client.discover_descriptors(char)
            reference = char.get_descriptor(gatt.GATT_REPORT_REFERENCE_DESCRIPTOR)
            if reference is None:
                continue
            value = bytes(await client.read_value(reference))
            if len(value) >= 2:
                self.reports[(value[1], value[0])] = char
        self.control_point = (by_uuid.get(gatt.GATT_HID_CONTROL_POINT_CHARACTERISTIC) or [None])[0]
        return {'descriptor': descriptor, 'country': country, 'name': None, 'vendor': 0, 'product': 0, 'version': 0}

    async def start_notifications(self):
        for (rtype, report_id), char in self.reports.items():
            if rtype != HIDP_RTYPE_INPUT:
                continue

            def on_value(value, report_id=report_id):
                self.input((bytes([report_id]) if report_id else b'') + bytes(value))
            await char.subscribe(on_value)
        if self.control_point is not None:
            try:
                await self.connection.gatt_client.write_value(self.control_point, b'\x01', with_response=False)
            except Exception as error:                                           # noqa: BLE001
                log.info('control point (exit suspend): %r', error)

    def _char(self, hidp_type, report_id):
        char = self.reports.get((hidp_type, report_id))
        if char is None:
            raise RuntimeError('no report type=%d id=%d' % (hidp_type, report_id))
        return char

    @staticmethod
    def _split(report_id, data):
        data = bytes(data)
        return data[1:] if report_id and data[:1] == bytes([report_id]) else data

    async def get_report(self, uhid_rtype, report_id):
        char = self._char(UHID_TO_HIDP_RTYPE.get(uhid_rtype, HIDP_RTYPE_FEATURE), report_id)
        value = bytes(await self.connection.gatt_client.read_value(char))
        return (bytes([report_id]) if report_id else b'') + value

    async def set_report(self, uhid_rtype, report_id, data):
        char = self._char(UHID_TO_HIDP_RTYPE.get(uhid_rtype, HIDP_RTYPE_FEATURE), report_id)
        await self.connection.gatt_client.write_value(char, self._split(report_id, data), with_response=True)

    async def send_output(self, rtype, data):
        report_id = data[0] if data and (HIDP_RTYPE_OUTPUT, data[0]) in self.reports else 0
        char = self._char(HIDP_RTYPE_OUTPUT, report_id)
        await self.connection.gatt_client.write_value(char, self._split(report_id, data), with_response=False)


# ---------------------------------------------------------------- manager
class HidManager:
    def __init__(self, hub, uhid_open, cache_path=None):
        self.hub = hub
        self.uhid_open = uhid_open
        self.cache_path = cache_path
        self.cache = self._load()           # mac -> {transport, name, descriptor(hex), vendor, product, version, country}
        self.names = {}
        self.links = {}                     # mac -> HidLink (attached or being set up)
        self.locks = {}
        self.core = None
        self.adapter = None

    # core glue ---------------------------------------------------------------------------------------
    def attach(self, core):
        self.core = core
        spec_ctrl, spec_intr = ClassicChannelSpec(bhid.HID_CONTROL_PSM), ClassicChannelSpec(bhid.HID_INTERRUPT_PSM)
        core.device.create_l2cap_server(spec_ctrl, self._on_l2cap)
        core.device.create_l2cap_server(spec_intr, self._on_l2cap)

    def _lock(self, mac):
        return self.locks.setdefault(mac, asyncio.Lock())

    def knows(self, mac):
        return mac in self.cache or mac in self.links

    def knows_classic(self, mac):
        return self.cache.get(mac, {}).get('transport') == 'classic'

    def attached(self, mac):
        link = self.links.get(mac)
        return link is not None and link.uhid is not None and not link.dead

    def status(self):
        return {'attached': sorted(mac for mac in self.links if self.attached(mac)), 'cached': sorted(self.cache)}

    def _load(self):
        try:
            with open(self.cache_path) as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, TypeError, ValueError):
            return {}

    def _save(self):
        if not self.cache_path:
            return
        try:
            tmp = self.cache_path + '.tmp'
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump(self.cache, output)
            os.replace(tmp, self.cache_path)
        except OSError as error:
            log.warning('cannot save %s: %r', self.cache_path, error)

    def _remember(self, mac, transport, info, name):
        self.cache[mac] = {'transport': transport, 'name': name, 'descriptor': info['descriptor'].hex(),
                           **{k: info.get(k, 0) for k in ('vendor', 'product', 'version', 'country')}}
        self._save()

    def _cached_info(self, mac):
        entry = self.cache.get(mac)
        if not entry:
            return None
        try:
            return {'descriptor': bytes.fromhex(entry['descriptor']), 'name': entry.get('name'),
                    **{k: entry.get(k, 0) for k in ('vendor', 'product', 'version', 'country')}}
        except (ValueError, KeyError):
            return None

    def _name_for(self, mac, info):
        core = self.core
        name = None
        if core is not None:
            for transport in ('classic', 'le'):
                seen = core.seen.get((transport, mac))
                if seen and seen.get('name'):
                    name = seen['name']
            name = name or core.meta.get(mac, {}).get('name')
        return name or info.get('name') or mac

    # connection lifecycle -----------------------------------------------------------------------------
    def on_connection(self, connection, mac, transport):
        connection.on('disconnection', lambda reason: self.detach(mac, 'disconnected'))

    async def disconnect(self, connection):
        try:
            await asyncio.wait_for(connection.disconnect(), 5)
        except Exception:                                        # noqa: BLE001
            pass

    def detach(self, mac, why):
        link = self.links.pop(mac, None)
        if link is None:
            return
        was = link.uhid is not None
        link.teardown()
        log.info('hid %s detached: %s', mac, why)
        if was:
            self.hub.emit('hid_detached', mac=mac, reason=why)

    def forget(self, mac):
        self.detach(mac, 'bond removed')
        if self.cache.pop(mac, None) is not None:
            self._save()

    def close_all(self):
        for mac in list(self.links):
            self.detach(mac, 'btd shutdown')

    async def _bonded(self, mac):
        if self.core is None:
            return False
        await self.core.refresh_bonded()
        return mac in self.core.bonded_macs

    async def _encrypted(self, connection, wait=3.0):
        end = time.monotonic() + wait
        while not connection.is_encrypted:
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.05)
        return True

    # inbound (classic): the bonded keyboard reconnects and opens PSM 0x11 then 0x13 --------------------------
    def _on_l2cap(self, channel):
        channel.on('open', lambda: asyncio.ensure_future(self._inbound_open(channel)))

    async def _inbound_open(self, channel):
        connection = channel.connection
        mac = mac_of(connection.peer_address)
        if not await self._bonded(mac) or not await self._encrypted(connection):
            log.warning('refusing HID channel psm=0x%x from %s (bonded=%s encrypted=%s)', channel.psm, mac,
                        mac in (self.core.bonded_macs if self.core else ()), connection.is_encrypted)
            await self.disconnect_channel(channel)
            return
        async with self._lock(mac):
            link = self.links.get(mac)
            if not isinstance(link, ClassicHidLink):
                link = self.links[mac] = ClassicHidLink(self, connection, mac)
            link.set_channel(channel.psm, channel)
            if link.ctrl is not None and link.intr is not None and link.uhid is None and not link.starting:
                link.starting = True
                try:
                    await self._start_classic(link)
                except Exception as error:                       # noqa: BLE001
                    log.warning('inbound HID start for %s failed: %r', mac, error)
                    self.detach(mac, 'start failed: %r' % (error,))

    @staticmethod
    async def disconnect_channel(channel):
        try:
            await asyncio.wait_for(channel.disconnect(), 3)
        except Exception:                                        # noqa: BLE001
            pass

    async def _start_classic(self, link):
        info = self._cached_info(link.mac)
        if info is None:
            info = await asyncio.wait_for(sdp_query_hid(link.connection), 10)
            if info is None:
                raise RuntimeError('peer has no HID SDP record')
        else:
            info['name'] = self._name_for(link.mac, info)
        info['name'] = self._name_for(link.mac, info)
        link.create_uhid(info)
        self._remember(link.mac, 'classic', info, info['name'])
        self.hub.emit('hid_attached', mac=link.mac, transport='classic', name=info['name'])
        if self.core is not None:
            await self.core.sync_connectable()

    # outbound (user `connect`) ---------------------------------------------------------------------------
    async def setup(self, connection, mac, transport):
        """After btd connected to a BONDED peer: True if it is (now) attached as a HID device."""
        async with self._lock(mac):
            if self.attached(mac):
                return True
            if transport == 'classic':
                return await self._setup_classic(connection, mac)
            return await self._setup_le(connection, mac)

    async def _setup_classic(self, connection, mac):
        if not connection.is_encrypted:
            await asyncio.wait_for(connection.authenticate(), 20)
        info = await asyncio.wait_for(sdp_query_hid(connection), 10)
        if info is None:
            return False                                          # a bonded device that is not HID (phone, ...)
        link = self.links.get(mac)
        if not isinstance(link, ClassicHidLink):
            link = self.links[mac] = ClassicHidLink(self, connection, mac)
        try:
            if link.ctrl is None:
                link.set_channel(bhid.HID_CONTROL_PSM, await connection.create_l2cap_channel(
                    ClassicChannelSpec(bhid.HID_CONTROL_PSM)))
            if link.intr is None:
                link.set_channel(bhid.HID_INTERRUPT_PSM, await connection.create_l2cap_channel(
                    ClassicChannelSpec(bhid.HID_INTERRUPT_PSM)))
            info['name'] = self._name_for(mac, info)
            link.create_uhid(info)
        except Exception:
            self.detach(mac, 'setup failed')
            raise
        self._remember(mac, 'classic', info, info['name'])
        self.hub.emit('hid_attached', mac=mac, transport='classic', name=info['name'])
        await self.core.sync_connectable()
        return True

    async def _setup_le(self, connection, mac):
        if not connection.is_encrypted:
            await asyncio.wait_for(connection.encrypt(), 20)      # bonded: re-encrypt with the stored LTK
        link = LeHidLink(self, connection, mac)
        info = await asyncio.wait_for(link.discover(), 30)
        if info is None:
            return False
        self.links[mac] = link
        try:
            info['name'] = self._name_for(mac, info)
            link.create_uhid(info)
            await asyncio.wait_for(link.start_notifications(), 15)
        except Exception:
            self.detach(mac, 'setup failed')
            raise
        self._remember(mac, 'le', info, info['name'])
        self.hub.emit('hid_attached', mac=mac, transport='le', name=info['name'])
        return True
