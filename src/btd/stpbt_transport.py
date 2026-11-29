"""Bumble transport for the MediaTek /dev/stpbt H4 character device.

Driver contract (see BT-B-design.md section 1): exactly one whole H4 packet per
write(), reads may split/coalesce packets, never spin on empty reads, open can
block for seconds. No auto reset, no auto reopen: any fatal condition (incl. an
HCI Hardware Error event) stops the reader and terminates the transport.
"""
import asyncio
import logging
import os
import threading
import time

from bumble.transport.common import BaseSource, Transport

logger = logging.getLogger(__name__)

MAX_FRAME = 4096          # driver BT_BUFFER_SIZE, includes the H4 type byte
MAX_EMPTY_READS = 200     # CUMULATIVE over the open (driver counter is never reset by a good read
                          # and fakes a Hardware Error at ~1000 empty reads)
WRITE_RETRY_SECONDS = 2.0
OPEN_FLAGS = os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC


class ProtocolError(RuntimeError):
    pass


class HardwareError(RuntimeError):
    pass


class H4Parser:
    """Incremental controller-to-host H4 parser (copy of bridge/stpbt_vhci.py)."""

    def __init__(self, allowed=(2, 3, 4, 5)):
        self.allowed = frozenset(allowed)
        self.buffer = bytearray()

    def feed(self, data):
        self.buffer.extend(data)
        packets = []
        while self.buffer:
            kind = self.buffer[0]
            if kind not in self.allowed:
                raise ProtocolError(f"unexpected H4 type 0x{kind:02x}")
            header = {1: 4, 2: 5, 3: 4, 4: 3, 5: 5}[kind]
            if len(self.buffer) < header:
                break
            if kind in (2, 5):
                payload = int.from_bytes(self.buffer[3:5], "little")
                if kind == 5:
                    payload &= 0x3fff
            else:
                payload = self.buffer[header - 1]
            length = header + payload
            if length > MAX_FRAME:
                raise ProtocolError(f"H4 frame {length} exceeds limit {MAX_FRAME}")
            if len(self.buffer) < length:
                break
            packets.append(bytes(self.buffer[:length]))
            del self.buffer[:length]
        return packets



def fix_completed_packets(packet):
    """MediaTek quirk: HCI_Number_Of_Completed_Packets (04 13) carries extra bits in the reserved top nibble of
    each connection handle (e.g. 0x5032 for handle 0x032). Bumble then cannot match the handle and never returns
    ACL credits, so A2DP stalls after the first buffer-full. Mask each handle to 12 bits; everything else untouched."""
    if len(packet) < 4 or packet[0] != 0x04 or packet[1] != 0x13:
        return packet
    count = packet[3]
    if len(packet) != 4 + 4 * count:
        return packet
    out = bytearray(packet)
    for index in range(count):
        offset = 4 + 4 * index
        handle = int.from_bytes(out[offset:offset + 2], 'little') & 0x0FFF
        out[offset:offset + 2] = handle.to_bytes(2, 'little')
    return bytes(out)


class StpbtNode:
    """Owns the single fd. Shared by source (RX) and sink (TX)."""

    def __init__(self, fd, loop, *, sleep=time.sleep):
        self.fd = fd
        self.loop = loop
        self._sleep = sleep
        self.parser = H4Parser()
        self.source = None
        self.error = None
        self.events = []                      # ordered log, used by tests
        self.empty_reads = 0
        self.reading = False
        self.closed = False

    # ---- RX
    def start_reader(self):
        self.loop.add_reader(self.fd, self._on_readable)
        self.reading = True
        self.events.append("reader-start")

    def stop_reader(self):
        if self.reading:
            self.loop.remove_reader(self.fd)
            self.reading = False
            self.events.append("reader-stop")

    def _on_readable(self):
        if self.error or self.closed:
            return
        try:
            data = os.read(self.fd, MAX_FRAME)
        except (BlockingIOError, InterruptedError):
            self.empty_reads += 1
            logger.warning("empty read while readable (cumulative %d/%d)", self.empty_reads, MAX_EMPTY_READS)
            if self.empty_reads > MAX_EMPTY_READS:
                self.fail(ProtocolError("too many empty reads while readable"))
            return
        except OSError as error:
            self.fail(error)
            return
        if not data:
            self.fail(ProtocolError("unexpected EOF"))
            return
        # NOTE: empty_reads is deliberately NOT reset here (driver counter is cumulative).
        try:
            packets = self.parser.feed(data)
        except ProtocolError as error:
            self.fail(error)
            return
        for packet in packets:
            packet = fix_completed_packets(packet)
            sink = self.source.sink if self.source else None
            if sink is not None:
                try:
                    sink.on_packet(packet)
                except Exception:
                    logger.exception("packet sink raised")
            if packet[:2] == b"\x04\x10":
                self.fail(HardwareError("HCI Hardware Error event: " + packet.hex()))
                return

    # ---- TX
    def write_packet(self, packet):
        packet = bytes(packet)
        if self.error:
            raise ProtocolError("transport terminated") from self.error
        if self.closed:
            raise ProtocolError("transport closed")
        if not 1 < len(packet) <= MAX_FRAME:
            raise ValueError(f"bad H4 packet length {len(packet)}")
        deadline = time.monotonic() + WRITE_RETRY_SECONDS
        while True:
            try:
                count = os.write(self.fd, packet)
            except InterruptedError:
                continue
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    error = TimeoutError("packet write stayed EAGAIN")
                    self.fail(error)
                    raise error
                self._sleep(0.005)   # driver advertises POLLOUT always; do not select
                continue
            except OSError as error:
                self.fail(error)
                raise
            if count != len(packet):
                error = ProtocolError(f"short packet write {count}/{len(packet)}; no tail retry")
                self.fail(error)
                raise error
            return

    # ---- lifecycle
    def fail(self, error):
        """Fatal: stop reader, mark terminated. fd stays open until close()."""
        if self.error is None:
            self.error = error
            logger.error("stpbt transport terminated: %r", error)
            self.events.append("fail")
        self.stop_reader()
        if self.source is not None:
            self.source.on_transport_lost()

    def close_fd(self):
        self.stop_reader()
        if not self.closed:
            self.closed = True
            os.close(self.fd)
            self.events.append("fd-close")


class StpbtSource(BaseSource):
    def __init__(self, node):
        super().__init__()
        self.node = node
        node.source = self

    def close(self):
        self.node.stop_reader()


class StpbtSink:
    def __init__(self, node):
        self.node = node

    def on_packet(self, packet):
        self.node.write_packet(packet)

    def close(self):
        self.node.close_fd()


class StpbtTransport(Transport):
    def __init__(self, node):
        self.node = node
        super().__init__(StpbtSource(node), StpbtSink(node))

    @property
    def error(self):
        return self.node.error

    async def close(self):
        self.source.close()      # 1. stop the reader
        self.sink.close()        # 2. then close the fd


def _open_in_thread(path, loop, result, state, opener):
    try:
        fd = opener(path, OPEN_FLAGS)
        error = None
    except BaseException as caught:   # noqa: BLE001
        fd, error = None, caught
    with state["lock"]:
        if state["abandoned"]:
            if fd is not None:
                os.close(fd)
            return
    loop.call_soon_threadsafe(lambda: result.done() or (
        result.set_exception(error) if error else result.set_result(fd)))


async def open_stpbt_transport(path, *, open_timeout=None, opener=os.open, on_open_attempt=None):
    """Open path in a daemon thread (may block in the kernel) and return a Transport.

    On timeout/cancel the opener is abandoned; if it later returns an fd it is closed.
    """
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    state = {"lock": threading.Lock(), "abandoned": False}
    if on_open_attempt:
        on_open_attempt()
    threading.Thread(target=_open_in_thread, args=(path, loop, result, state, opener),
                     daemon=True, name="stpbt-open").start()
    try:
        fd = await asyncio.wait_for(asyncio.shield(result), open_timeout)
    except BaseException:
        with state["lock"]:
            state["abandoned"] = True
        if result.done() and not result.cancelled() and result.exception() is None:
            os.close(result.result())    # opener finished just before we gave up
        elif result.done() and not result.cancelled():
            result.exception()           # mark retrieved
        raise
    node = StpbtNode(fd, loop)
    transport = StpbtTransport(node)
    node.start_reader()
    return transport


# ---- BD_ADDR (MediaTek vendor command 0xFC1A, evidence in REPORT.md) ----
MTK_SET_BD_ADDR_OPCODE = 0xFC1A


def bd_addr_command_params(addr):
    """addr 'AA:BB:CC:DD:EE:FF' (display order) -> 6 bytes little-endian on the wire."""
    parts = addr.split(":")
    if len(parts) != 6:
        raise ValueError("need 6 octets")
    raw = bytes(int(p, 16) for p in parts)
    if raw == bytes(6):
        raise ValueError("refusing all-zero address")
    return raw[::-1]


async def set_public_address(device, addr):
    """Send MTK vendor Set_BD_ADDR. Expects Command Complete status 0.
    Hardware behaviour UNVERIFIED (ordering vs HCI_Reset not confirmed)."""
    from bumble import hci
    params = bd_addr_command_params(addr)
    command = hci.HCI_Command(op_code=MTK_SET_BD_ADDR_OPCODE, parameters=params)
    return await device.host.send_sync_command(command)
