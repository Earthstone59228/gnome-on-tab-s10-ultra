"""btd_a2dp: A2DP audio SOURCE (SBC) + minimal AVRCP target for btd (b5).

Fedora audio -> Bluetooth headphones, Linux mode, over Bumble's AVDTP.

Audio path (see REPORT.md for the why):
  apps -> PipeWire sink "btd_a2dp_<MAC>" (module-null-sink via pipewire-pulse, description
  "Bluetooth (Linux): <name>") -> `parec -d <sink>.monitor` (S16LE stereo at the negotiated rate, 20 ms capture
  latency) -> SbcPump (libsbc via ctypes) -> AVDTP media packets on the RTP L2CAP channel.
The sink exists only while the device has an open AVDTP stream; the parec reader and the AVDTP stream run only while
something plays into the sink (+ a short grace), so an idle headset costs no CPU and keeps the PipeWire graph asleep.

Everything external (pactl, parec, playerctl, dbus-send) is a configurable command, so offline tests substitute fakes.
"""
import asyncio
import collections
import ctypes
import ctypes.util
import json
import logging
import os
import re
import shutil
import signal
import time

from bumble import a2dp, avctp, avdtp, avrcp, sdp
from bumble.avc import PassThroughFrame
from bumble.core import (BT_ADVANCED_AUDIO_DISTRIBUTION_SERVICE, BT_AUDIO_SINK_SERVICE, UUID)
from bumble.l2cap import ClassicChannelSpec
from bumble.rtp import MediaPacket

log = logging.getLogger('btd.a2dp')

SINK_PREFIX = 'btd_a2dp_'
DESCRIPTION_PREFIX = ''  # RUN29: plain device name in GNOME
A2DP_SINK_UUID = '0000110b-0000-1000-8000-00805f9b34fb'
AVRCP_TARGET_RECORD_HANDLE = 0x10011
A2DP_SOURCE_RECORD_HANDLE = 0x10010

DEFAULT_XDG = '/run/xdg'
# run18-btfix: non-root session (runner flag) -> pipewire-pulse belongs to uid 41000 and refuses root's libpulse
# (runtime dir owned by another uid, cookie). btd then runs every pactl/parec through setpriv as that user.
SESSION_FLAG = '/usr/local/etc/session-nonroot'
SESSION_UID = 41000
SESSION_HOME = '/root'
SETPRIV = '/usr/bin/setpriv'
IDLE_GRACE = 5.0                # seconds without a playing stream before the reader stops and AVDTP is suspended
SETUP_TIMEOUT = 20.0            # whole A2DP setup (SDP + AVDTP + sink) from a user connect
PACTL_TIMEOUT = 4.0
MAX_FRAMES_PER_PACKET = 5       # 5 x 2.67 ms (48 kHz, 16 blocks, 8 subbands) = 13.3 ms per RTP packet
BACKLOG_MAX_S = 0.16            # buffered PCM beyond this is dropped (oldest first): latency stays bounded
BACKLOG_KEEP_S = 0.08
MAX_ACL_PENDING = 24            # host->controller ACL packets queued/in flight above this: the radio stalled, drop PCM
STARVE_SLACK_S = 0.06           # no PCM this long after a packet was due: send silence (underrun)
MAX_SILENCE_S = 3.0             # ... but never more than this in a row; after that stay quiet until PCM returns
AVRCP_CONNECT_DELAY = 2.5       # initiate AVRCP ourselves if the headset has not opened it this long after A2DP
AUTO_SETUP_DELAY = 3.0          # inbound ACL from a bonded audio device: wait this long for ITS AVDTP before ours


# ======================================================================================================== SBC
SBC_FREQ_INDEX = {16000: 0, 32000: 1, 44100: 2, 48000: 3}
SBC_MODE_INDEX = {'mono': 0, 'dual': 1, 'stereo': 2, 'joint': 3}
SbcParams = collections.namedtuple('SbcParams', 'rate mode blocks subbands alloc bitpool min_bitpool')

SF = a2dp.SbcMediaCodecInformation.SamplingFrequency
CM = a2dp.SbcMediaCodecInformation.ChannelMode
BL = a2dp.SbcMediaCodecInformation.BlockLength
SB = a2dp.SbcMediaCodecInformation.Subbands
AM = a2dp.SbcMediaCodecInformation.AllocationMethod
BITPOOL_CAP = {48000: 51, 44100: 53}        # the usual "high quality" joint-stereo bitpools: 345 / 328 kbit/s


def sbc_frame_length(rate, mode, blocks, subbands, bitpool):
    """A2DP 1.3 SBC frame length in bytes (also the libsbc self-check)."""
    channels = 1 if mode == 'mono' else 2
    length = 4 + (4 * subbands * channels) // 8
    if mode in ('mono', 'dual'):
        return length + (blocks * channels * bitpool + 7) // 8
    return length + ((1 if mode == 'joint' else 0) * subbands + blocks * bitpool + 7) // 8


def choose_config(remote):
    """Pick one SBC configuration out of the peer's capabilities (SbcMediaCodecInformation) or None.
    48 kHz > 44.1 kHz, joint stereo > stereo, 16 blocks, 8 subbands, loudness; bitpool as high as the peer allows
    up to 51 (48 kHz) / 53 (44.1 kHz). Also used to normalise a configuration chosen BY the peer (acceptor path)."""
    if remote.sampling_frequency & SF.SF_48000:
        freq, rate = SF.SF_48000, 48000
    elif remote.sampling_frequency & SF.SF_44100:
        freq, rate = SF.SF_44100, 44100
    else:
        return None
    if remote.channel_mode & CM.JOINT_STEREO:
        mode = CM.JOINT_STEREO
    elif remote.channel_mode & CM.STEREO:
        mode = CM.STEREO
    else:
        return None
    for flag in (BL.BL_16, BL.BL_12, BL.BL_8, BL.BL_4):
        if remote.block_length & flag:
            blocks = flag
            break
    else:
        return None
    if remote.subbands & SB.S_8:
        subbands = SB.S_8
    elif remote.subbands & SB.S_4:
        subbands = SB.S_4
    else:
        return None
    if remote.allocation_method & AM.LOUDNESS:
        alloc = AM.LOUDNESS
    elif remote.allocation_method & AM.SNR:
        alloc = AM.SNR
    else:
        return None
    low, high = remote.minimum_bitpool_value, remote.maximum_bitpool_value
    if low > high or high < 2:
        return None
    bitpool = max(low, min(high, BITPOOL_CAP[rate]))
    return a2dp.SbcMediaCodecInformation(freq, mode, blocks, subbands, alloc, low, bitpool)


def params_of(info):
    """A single-valued SbcMediaCodecInformation -> SbcParams (bitpool = the configured maximum)."""
    rate = {SF.SF_48000: 48000, SF.SF_44100: 44100, SF.SF_32000: 32000, SF.SF_16000: 16000}[info.sampling_frequency]
    mode = {CM.JOINT_STEREO: 'joint', CM.STEREO: 'stereo', CM.DUAL_CHANNEL: 'dual', CM.MONO: 'mono'}[info.channel_mode]
    blocks = {BL.BL_16: 16, BL.BL_12: 12, BL.BL_8: 8, BL.BL_4: 4}[info.block_length]
    subbands = {SB.S_8: 8, SB.S_4: 4}[info.subbands]
    alloc = {AM.LOUDNESS: 'loudness', AM.SNR: 'snr'}[info.allocation_method]
    return SbcParams(rate, mode, blocks, subbands, alloc, info.maximum_bitpool_value, info.minimum_bitpool_value)


class _SbcStruct(ctypes.Structure):
    """sbc_t from <sbc/sbc.h> (libsbc 1.x). Padded: sbc_init only ever touches the real 32 bytes."""
    _fields_ = [('flags', ctypes.c_ulong), ('frequency', ctypes.c_uint8), ('blocks', ctypes.c_uint8),
                ('subbands', ctypes.c_uint8), ('mode', ctypes.c_uint8), ('allocation', ctypes.c_uint8),
                ('bitpool', ctypes.c_uint8), ('endian', ctypes.c_uint8), ('priv', ctypes.c_void_p),
                ('priv_alloc_base', ctypes.c_void_p), ('_pad', ctypes.c_ubyte * 64)]


_LIBSBC = None


def load_libsbc(path=None):
    global _LIBSBC
    if _LIBSBC is not None and path is None:
        return _LIBSBC
    candidates = [path] if path else [ctypes.util.find_library('sbc'), 'libsbc.so.1', 'libsbc.so']
    last = None
    for name in candidates:
        if not name:
            continue
        try:
            lib = ctypes.CDLL(name)
            lib.sbc_init.argtypes = [ctypes.POINTER(_SbcStruct), ctypes.c_ulong]
            lib.sbc_init.restype = ctypes.c_int
            lib.sbc_finish.argtypes = [ctypes.POINTER(_SbcStruct)]
            lib.sbc_finish.restype = None
            lib.sbc_encode.argtypes = [ctypes.POINTER(_SbcStruct), ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p,
                                       ctypes.c_size_t, ctypes.POINTER(ctypes.c_ssize_t)]
            lib.sbc_encode.restype = ctypes.c_ssize_t
            lib.sbc_decode.argtypes = lib.sbc_encode.argtypes
            lib.sbc_decode.restype = ctypes.c_ssize_t
            for fn in ('sbc_get_frame_length', 'sbc_get_codesize'):
                getattr(lib, fn).argtypes = [ctypes.POINTER(_SbcStruct)]
                getattr(lib, fn).restype = ctypes.c_size_t
            if path is None:
                _LIBSBC = lib
            return lib
        except (OSError, AttributeError) as error:
            last = error
    raise RuntimeError('libsbc not available: %r (install the "sbc" package)' % (last,))


class SbcCodec:
    """libsbc encoder (or decoder, for tests) for one configuration."""

    def __init__(self, params, lib=None):
        self.params = params
        self.lib = lib or load_libsbc()
        self.sbc = _SbcStruct()
        if self.lib.sbc_init(ctypes.byref(self.sbc), 0) != 0:
            raise RuntimeError('sbc_init failed')
        self.alive = True
        self.sbc.frequency = SBC_FREQ_INDEX[params.rate]
        self.sbc.blocks = {4: 0, 8: 1, 12: 2, 16: 3}[params.blocks]
        self.sbc.subbands = 1 if params.subbands == 8 else 0
        self.sbc.mode = SBC_MODE_INDEX[params.mode]
        self.sbc.allocation = 1 if params.alloc == 'snr' else 0
        self.sbc.bitpool = params.bitpool
        self.frame_len = self.lib.sbc_get_frame_length(ctypes.byref(self.sbc))
        self.codesize = self.lib.sbc_get_codesize(ctypes.byref(self.sbc))
        want = sbc_frame_length(params.rate, params.mode, params.blocks, params.subbands, params.bitpool)
        channels = 1 if params.mode == 'mono' else 2
        if self.frame_len != want or self.codesize != params.blocks * params.subbands * 2 * channels:
            self.close()
            raise RuntimeError('libsbc struct layout/self-check failed: frame_len=%d (want %d)' % (self.frame_len, want))
        self.samples_per_frame = params.blocks * params.subbands
        self.channels = channels

    def encode(self, pcm):
        """PCM bytes (multiple of codesize) -> list of SBC frames."""
        frames = []
        out = ctypes.create_string_buffer(self.frame_len)
        written = ctypes.c_ssize_t(0)
        for offset in range(0, len(pcm) - self.codesize + 1, self.codesize):
            used = self.lib.sbc_encode(ctypes.byref(self.sbc), pcm[offset:offset + self.codesize], self.codesize,
                                       out, self.frame_len, ctypes.byref(written))
            if used != self.codesize or written.value != self.frame_len:
                raise RuntimeError('sbc_encode returned %d/%d' % (used, written.value))
            frames.append(out.raw[:self.frame_len])
        return frames

    def decode(self, data):
        """SBC frames bytes -> PCM bytes (tests)."""
        out, offset = [], 0
        buf = ctypes.create_string_buffer(self.codesize)
        written = ctypes.c_ssize_t(0)
        while offset < len(data):
            used = self.lib.sbc_decode(ctypes.byref(self.sbc), data[offset:], len(data) - offset, buf, self.codesize,
                                       ctypes.byref(written))
            if used <= 0:
                raise RuntimeError('sbc_decode failed at %d' % offset)
            out.append(buf.raw[:written.value])
            offset += used
        return b''.join(out)

    def close(self):
        if self.alive:
            self.alive = False
            self.lib.sbc_finish(ctypes.byref(self.sbc))


def sbc_available():
    try:
        load_libsbc()
        return True
    except RuntimeError:
        return False


# =================================================================================================== PulseAudio
def _pdeathsig():
    try:
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)       # PR_SET_PDEATHSIG: helpers die with btd
    except Exception:                                                     # noqa: BLE001
        pass


def find_process_env(names=('pipewire-pulse', 'gnome-shell'), proc='/proc', keys=('XDG_RUNTIME_DIR',
                                                                                   'DBUS_SESSION_BUS_ADDRESS')):
    """btd is started by bt-mode, possibly without the desktop session's environment: read XDG_RUNTIME_DIR /
    DBUS_SESSION_BUS_ADDRESS from the session's own processes (root can)."""
    found = {}
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return found
    for pid in pids:
        try:
            with open('%s/%s/comm' % (proc, pid)) as handle:
                comm = handle.read().strip()
            if comm not in names:
                continue
            with open('%s/%s/environ' % (proc, pid), 'rb') as handle:
                env = dict(item.split(b'=', 1) for item in handle.read().split(b'\0') if b'=' in item)
        except OSError:
            continue
        for key in keys:
            value = env.get(key.encode())
            if value and key not in found:
                found[key] = value.decode('utf-8', 'replace')
    return found


def desktop_env(base=None, proc='/proc'):
    env = dict(os.environ if base is None else base)
    missing = [k for k in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS') if not env.get(k)]
    if missing:
        for key, value in find_process_env(proc=proc).items():
            env.setdefault(key, value)
    env.setdefault('XDG_RUNTIME_DIR', DEFAULT_XDG)
    return env


def session_user(flag=SESSION_FLAG, xdg=DEFAULT_XDG, uid=SESSION_UID, euid=None):
    """uid to run pulse clients as, or None (= unchanged root behaviour). Only when we are root, the session-nonroot
    flag exists AND the session runtime dir really belongs to that uid (a flag-but-root fallback session keeps root)."""
    if (os.geteuid() if euid is None else euid) != 0 or not os.path.exists(flag):
        return None
    try:
        owner = os.stat(xdg).st_uid
    except OSError:
        return None
    return uid if owner == uid else None


def session_prefix(uid, setpriv=SETPRIV):
    # --pdeathsig: setresuid clears the PR_SET_PDEATHSIG set in preexec, setpriv re-arms it after the switch
    return [setpriv, '--reuid=%d' % uid, '--regid=%d' % uid, '--init-groups', '--inh-caps=-all', '--pdeathsig=KILL',
            '--']


def session_env(env, xdg=DEFAULT_XDG, home=SESSION_HOME, user='tab'):
    env = dict(env)
    env.update({'XDG_RUNTIME_DIR': xdg, 'PULSE_SERVER': 'unix:%s/pulse/native' % xdg, 'HOME': home, 'USER': user,
                'LOGNAME': user})
    return env


def clean_description(text):
    """Keep module args parseable by pipewire-pulse: no quotes, backslashes or control characters."""
    text = re.sub(r"['\"\\\x00-\x1f\x7f]", ' ', text or '')
    return re.sub(r'\s+', ' ', text).strip() or 'device'


_LOADED = {}        # module id -> (pactl argv incl. setpriv prefix, env): last-resort cleanup for crash/watchdog exits


def emergency_cleanup():
    """Synchronous best effort: unload every null sink we loaded. Used where the event loop is gone (os._exit)."""
    import subprocess
    for module_id, (pactl, env) in list(_LOADED.items()):
        argv = [pactl] if isinstance(pactl, str) else list(pactl)
        try:
            subprocess.run(argv + ['unload-module', str(module_id)], env=env, timeout=1.5, capture_output=True)
        except Exception:                                                 # noqa: BLE001
            pass
        _LOADED.pop(module_id, None)


class Pulse:
    def __init__(self, pactl='pactl', parec='parec', env=None, prefix=None):
        self.pactl, self.parec = pactl, parec
        self.env = env if env is not None else desktop_env()
        if prefix is None:
            uid = session_user()
            prefix = session_prefix(uid) if uid is not None else []
            if uid is not None:
                self.env = session_env(self.env)
                log.info('non-root session: pactl/parec run as uid %d via setpriv', uid)
        self.prefix = list(prefix)
        self.children = set()

    async def spawn(self, argv, stdout=asyncio.subprocess.PIPE):
        argv = self.prefix + list(argv)
        proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL, stdout=stdout,
                                                    stderr=asyncio.subprocess.DEVNULL, env=self.env,
                                                    preexec_fn=_pdeathsig)
        self.children.add(proc)
        return proc

    async def reap(self, proc, wait=1.0):
        self.children.discard(proc)
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await asyncio.wait_for(proc.wait(), wait)
        except (asyncio.TimeoutError, Exception):                         # noqa: BLE001
            pass

    async def run(self, *args, timeout=PACTL_TIMEOUT):
        """-> (returncode, stdout text). Never raises: (-1, '') on spawn failure / timeout."""
        try:
            proc = await self.spawn([self.pactl] + list(args))
        except OSError as error:
            log.warning('cannot run %s: %r', self.pactl, error)
            return -1, ''
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            log.warning('pactl %s timed out', ' '.join(args))
            await self.reap(proc)
            return -1, ''
        finally:
            self.children.discard(proc)
        return proc.returncode, out.decode('utf-8', 'replace')

    async def load_null_sink(self, name, description):
        rc, out = await self.run('load-module', 'module-null-sink', 'sink_name=' + name, 'rate=48000', 'channels=2',
                                 'channel_map=front-left,front-right',
                                 "sink_properties='device.description=\"%s\"'" % clean_description(description))
        module = out.strip()
        if rc != 0 or not module.isdigit():
            raise RuntimeError('load-module module-null-sink failed (rc=%s)' % rc)
        _LOADED[module] = (self.prefix + [self.pactl], self.env)
        return module

    async def unload(self, module):
        rc, _ = await self.run('unload-module', str(module))
        _LOADED.pop(str(module), None)
        return rc == 0

    async def stale_modules(self, prefix=SINK_PREFIX):
        rc, out = await self.run('list', 'short', 'modules')
        found = []
        if rc == 0:
            for line in out.splitlines():
                fields = line.split('\t')
                if len(fields) >= 3 and fields[1] == 'module-null-sink' and ('sink_name=' + prefix) in fields[2]:
                    found.append(fields[0])
        return found

    async def cleanup_stale(self, prefix=SINK_PREFIX, only=None):
        count = 0
        for module in await self.stale_modules(prefix):
            if only is not None and module not in only:
                continue
            if await self.unload(module):
                count += 1
                log.info('removed stale null sink module %s', module)
        return count

    async def sink_index(self, name):
        rc, out = await self.run('list', 'short', 'sinks')
        if rc != 0:
            return None
        for line in out.splitlines():
            fields = line.split('\t')
            if len(fields) >= 2 and fields[1] == name:
                return fields[0]
        return -1                                                          # query worked, sink is not there

    async def playing_inputs(self, name):
        """Number of non-corked streams playing into sink `name`; None if it could not be determined;
        -1 if the sink no longer exists."""
        index = await self.sink_index(name)
        if index is None:
            return None
        if index == -1:
            return -1
        rc, out = await self.run('-f', 'json', 'list', 'sink-inputs')
        if rc != 0:
            return None
        try:
            entries = json.loads(out or '[]')
            return sum(1 for e in entries if str(e.get('sink')) == str(index) and not e.get('corked'))
        except (ValueError, AttributeError, TypeError):
            return None

    async def set_volume(self, name, delta_percent):
        await self.run('set-sink-volume', name, '%+d%%' % delta_percent)

    def reader_argv(self, sink, rate, latency_ms=20):
        return [self.parec, '-d', sink + '.monitor', '--rate=%d' % rate, '--format=s16le', '--channels=2',
                '--channel-map=front-left,front-right', '--latency-msec=%d' % latency_ms,
                '--client-name=btd-a2dp', '--stream-name=btd-a2dp-reader',
                '--property=node.dont-move=true', '--property=node.dont-reconnect=true']


class AudioBridge:
    """One virtual sink per connected audio device + its activity watcher + the monitor reader."""

    def __init__(self, pulse, mac, description, on_active_change, idle_grace=IDLE_GRACE, poll_interval=2.0):
        self.pulse = pulse
        self.mac = mac
        self.name = SINK_PREFIX + mac.replace(':', '')
        self.description = description
        self.on_active_change = on_active_change     # coroutine function(active: bool)
        self.idle_grace = idle_grace
        self.poll_interval = poll_interval
        self.module = None
        self._load_task = None
        self.active = False
        self.closed = False
        self.dirty = asyncio.Event()
        self._tasks = []
        self._idle_task = None
        self._reader = None                          # (proc, task, rate)
        self._reader_lock = asyncio.Lock()
        self._subscribe = None
        self.on_pcm = None
        self.on_reader_died = None
        self.lost = False

    async def create(self):
        await self.pulse.cleanup_stale(self.name)                     # same-named leftover (crash) first
        # The load runs as its own task: a disconnect (cancelling us) or destroy() while pactl is mid-flight must still
        # find and unload the sink that pactl is about to create.
        self._load_task = asyncio.ensure_future(self.pulse.load_null_sink(self.name, self.description))
        self._load_task.add_done_callback(lambda t: t.cancelled() or t.exception())      # never "unretrieved"
        module = await asyncio.shield(self._load_task)
        if self.closed:                                               # destroyed while loading
            await self.pulse.unload(module)
            raise RuntimeError('sink %s closed while it was being created' % self.name)
        self.module = module
        log.info('sink %s ready (module %s): %s', self.name, self.module, self.description)
        self._tasks = [asyncio.ensure_future(self._watch()), asyncio.ensure_future(self._poller())]
        self.dirty.set()

    # ---- activity
    async def _watch(self):
        while not self.closed:
            proc = None
            try:
                proc = self._subscribe = await self.pulse.spawn([self.pulse.pactl, 'subscribe'])
                self.dirty.set()
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    if b'sink-input' in line or b" sink " in line or b'sink #' in line:
                        self.dirty.set()
            except asyncio.CancelledError:
                raise
            except Exception as error:                                # noqa: BLE001
                log.warning('pactl subscribe: %r', error)
            finally:
                if proc is not None:
                    await self.pulse.reap(proc)
                self._subscribe = None
            if self.closed:
                return
            await asyncio.sleep(2.0)                                  # pipewire-pulse restarted? re-attach

    async def _poller(self):
        while not self.closed:
            try:
                await asyncio.wait_for(self.dirty.wait(), self.poll_interval if self.active else None)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(0.2)                                  # debounce event bursts
            self.dirty.clear()
            if self.closed:
                return
            try:
                await self._poll()
            except asyncio.CancelledError:
                raise
            except Exception as error:                                # noqa: BLE001
                log.warning('activity poll failed: %r', error)

    async def _poll(self):
        count = await self.pulse.playing_inputs(self.name)
        if count is None:
            return
        if count == -1:
            log.warning('sink %s vanished (pipewire-pulse restarted?)', self.name)
            await self._emit_lost()
            return
        if count > 0:
            if self._idle_task is not None:
                self._idle_task.cancel()
                self._idle_task = None
            if not self.active:
                self.active = True
                self._notify(True)
        elif self.active and self._idle_task is None:
            self._idle_task = asyncio.ensure_future(self._idle_timer())

    async def _idle_timer(self):
        try:
            await asyncio.sleep(self.idle_grace)
            count = await self.pulse.playing_inputs(self.name)
            if count and count > 0:
                return
            self.active = False
            self._notify(False)
        except asyncio.CancelledError:
            pass
        finally:
            self._idle_task = None

    def _notify(self, active):
        async def call():
            try:
                await self.on_active_change(active)
            except asyncio.CancelledError:
                raise
            except Exception:                                         # noqa: BLE001
                log.exception('audio activity handler failed')
        asyncio.ensure_future(call())

    async def _emit_lost(self):
        self.lost = True
        if self.on_reader_died:
            self.on_reader_died('sink vanished')

    # ---- monitor reader
    @property
    def reading(self):
        return self._reader is not None

    async def start_reader(self, rate, on_pcm):
        async with self._reader_lock:                       # start/stop come from several tasks: never two parecs
            if self.closed:
                return
            if self._reader is not None:
                if self._reader[2] == rate:
                    return
                await self._stop_reader_locked()
            proc = await self.pulse.spawn(self.pulse.reader_argv(self.name, rate))
            task = asyncio.ensure_future(self._read_loop(proc, on_pcm))
            self._reader = (proc, task, rate)
            log.info('reader started (%d Hz)', rate)

    async def _read_loop(self, proc, on_pcm):
        try:
            while True:
                data = await proc.stdout.read(4096)
                if not data:
                    break
                on_pcm(data)
        except asyncio.CancelledError:
            return
        except Exception as error:                                    # noqa: BLE001
            log.warning('reader: %r', error)
        # EOF / error while still registered: the reader died on its own
        if self._reader is not None and self._reader[0] is proc and not self.closed:
            self._reader = None
            await self.pulse.reap(proc)
            log.warning('parec exited unexpectedly')
            if self.on_reader_died:
                self.on_reader_died('parec exited')

    async def stop_reader(self):
        async with self._reader_lock:
            await self._stop_reader_locked()

    async def _stop_reader_locked(self):
        reader, self._reader = self._reader, None
        if reader is None:
            return
        proc, task, _ = reader
        if task is not asyncio.current_task():
            task.cancel()
        await self.pulse.reap(proc)
        log.info('reader stopped')

    async def destroy(self):
        """Idempotent; unloads the sink last. Bounded: a few pactl calls, each with a timeout."""
        self.closed = True
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        if self._idle_task is not None:
            self._idle_task.cancel()
        await self.stop_reader()
        if self._subscribe is not None:
            await self.pulse.reap(self._subscribe)
        for task in self._tasks:
            if task is not asyncio.current_task():
                try:
                    await asyncio.wait_for(asyncio.shield(task), 1.0)
                except (asyncio.CancelledError, asyncio.TimeoutError, Exception):    # noqa: BLE001
                    pass
        self._tasks = []
        load = self._load_task
        if self.module is None and load is not None and not load.done():
            try:                                                      # let an in-flight `pactl load-module` finish
                await asyncio.wait_for(asyncio.shield(load), PACTL_TIMEOUT + 1.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):    # noqa: BLE001
                pass
        if self.module is None and load is not None and load.done() and not load.cancelled() \
                and load.exception() is None:
            self.module = load.result()
        module, self.module = self.module, None
        if module is not None:
            if not await self.pulse.unload(module):
                await self.pulse.cleanup_stale(self.name)             # by name, in case the id was wrong
            log.info('sink %s removed', self.name)
        self.active = False


# ====================================================================================================== pump
class SbcPump:
    """Stands in for Bumble's MediaPacketPump (start(rtp_channel)/stop() are driven by AVDTP Start/Suspend).
    PCM in via feed(); SBC media packets out on the RTP channel, paced by the arrival of PCM (the PipeWire graph is
    the clock). Underrun: silence for a while, then quiet. Overrun: oldest PCM dropped."""

    def __init__(self, get_params, on_started=None, on_stopped=None, on_failed=None, lib=None):
        self.get_params = get_params
        self.on_started, self.on_stopped, self.on_failed = on_started, on_stopped, on_failed
        self.lib = lib
        self.channel = None
        self.encoder = None
        self.params = None
        self.task = None
        self.running = False
        self.buf = bytearray()
        self.data = asyncio.Event()
        self.stats = {'packets': 0, 'frames': 0, 'silence_packets': 0, 'dropped_ms': 0, 'write_errors': 0,
                      'congested_drops': 0}
        self.sequence = 0
        self.timestamp = 0

    async def start(self, rtp_channel):
        if self.running:
            return
        self.params = self.get_params()
        self.encoder = SbcCodec(self.params, self.lib)
        self.channel = rtp_channel
        self.buf = bytearray()
        self.data.clear()
        self.running = True
        self.task = asyncio.ensure_future(self._run())
        log.info('AVDTP stream started: %s, frame %d bytes', self.params, self.encoder.frame_len)
        if self.on_started:
            self.on_started()

    async def stop(self):
        was = self.running
        self.running = False
        task, self.task = self.task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):               # noqa: BLE001
                pass
        if self.encoder is not None:
            self.encoder.close()
            self.encoder = None
        self.channel = None
        self.buf = bytearray()
        if was:
            log.info('AVDTP stream stopped (%s)', self.stats)
            if self.on_stopped:
                self.on_stopped()

    def feed(self, pcm):
        if not self.running:
            return
        self.buf += pcm
        cap = int(BACKLOG_MAX_S * self.params.rate) * 4
        if len(self.buf) > cap:
            keep = int(BACKLOG_KEEP_S * self.params.rate) * 4
            dropped = len(self.buf) - keep
            dropped -= dropped % 4
            del self.buf[:dropped]
            self.stats['dropped_ms'] += int(1000 * (dropped // 4) / self.params.rate)
        self.data.set()

    def _frames_per_packet(self):
        mtu = getattr(self.channel, 'peer_mtu', 672) or 672
        return max(1, min(MAX_FRAMES_PER_PACKET, (mtu - 13) // self.encoder.frame_len))

    def _congested(self):
        """True while the controller's ACL queue is backed up (weak radio link, headset out of range): sending on would
        only add latency, so the PCM is dropped instead (bounded latency beats a long catch-up)."""
        try:
            queue = self.channel.connection.device.host.acl_packet_queue
            return queue is not None and queue.pending > MAX_ACL_PENDING
        except AttributeError:
            return False

    def _skip(self, frames):
        self.timestamp = (self.timestamp + len(frames) * self.encoder.samples_per_frame) & 0xFFFFFFFF
        self.stats['congested_drops'] += 1
        self.stats['dropped_ms'] += int(1000 * len(frames) * self.encoder.samples_per_frame / self.params.rate)

    def _send(self, frames):
        if self._congested():
            self._skip(frames)
            return
        payload = bytes([len(frames) & 0x0F]) + b''.join(frames)
        packet = MediaPacket(2, 0, 0, 0, self.sequence, self.timestamp, 0, [], 96, payload)
        try:
            self.channel.write(bytes(packet))
        except Exception as error:                                    # noqa: BLE001
            self.stats['write_errors'] += 1
            raise RuntimeError('RTP write failed: %r' % (error,)) from error
        self.sequence = (self.sequence + 1) & 0xFFFF
        self.timestamp = (self.timestamp + len(frames) * self.encoder.samples_per_frame) & 0xFFFFFFFF
        self.stats['packets'] += 1
        self.stats['frames'] += len(frames)

    async def _run(self):
        try:
            encoder = self.encoder
            fpp = self._frames_per_packet()
            need = fpp * encoder.codesize
            dt = fpp * encoder.samples_per_frame / self.params.rate
            silence = encoder.encode(bytes(need))
            loop = asyncio.get_running_loop()
            next_t = None
            silent_for = 0.0
            while True:
                if len(self.buf) >= need:
                    chunk = bytes(self.buf[:need])
                    del self.buf[:need]
                    self._send(encoder.encode(chunk))
                    silent_for = 0.0
                else:
                    self.data.clear()
                    if next_t is None:
                        await self.data.wait()
                        next_t = loop.time()
                        continue
                    wait = next_t + STARVE_SLACK_S - loop.time()
                    if wait > 0:
                        try:
                            await asyncio.wait_for(self.data.wait(), wait)
                            continue
                        except asyncio.TimeoutError:
                            pass
                    if silent_for >= MAX_SILENCE_S:
                        next_t = None                                  # nothing playing: go quiet, restart the clock
                        continue
                    if next_t > loop.time():
                        await asyncio.sleep(next_t - loop.time())
                    self._send(silence)
                    self.stats['silence_packets'] += 1
                    silent_for += dt
                now = loop.time()
                next_t = (next_t if next_t is not None else now) + dt
                if now - next_t > 0.1:                                 # fell behind (stall): restart the schedule
                    next_t = now + dt
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as error:                                     # noqa: BLE001
            log.error('pump failed: %r', error)
            self.running = False
            if self.on_failed:
                self.on_failed(error)


# ===================================================================================================== AVRCP
class Mpris:
    """AVRCP passthrough -> MPRIS on the desktop session bus. playerctl when installed, else dbus-send."""
    OPS = {'play': 'Play', 'pause': 'Pause', 'stop': 'Stop', 'next': 'Next', 'previous': 'Previous'}

    def __init__(self, playerctl=None, dbus_send=None, env=None):
        self.playerctl = playerctl if playerctl is not None else shutil.which('playerctl')
        self.dbus_send = dbus_send if dbus_send is not None else shutil.which('dbus-send')
        self.env = env
        self.log = []                                                  # (op, result) for tests / status

    def _env(self):
        if self.env is None:
            self.env = desktop_env()
        return self.env

    async def _run(self, argv, timeout=3.0):
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.DEVNULL, env=self._env(),
                                                        preexec_fn=_pdeathsig)
        except OSError as error:
            return -1, str(error)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return -1, 'timeout'
        return proc.returncode, out.decode('utf-8', 'replace')

    async def _players(self):
        rc, out = await self._run([self.dbus_send, '--session', '--print-reply', '--dest=org.freedesktop.DBus',
                                   '/org/freedesktop/DBus', 'org.freedesktop.DBus.ListNames'])
        return re.findall(r'"(org\.mpris\.MediaPlayer2\.[^"]+)"', out) if rc == 0 else []

    async def _status(self, name):
        rc, out = await self._run([self.dbus_send, '--session', '--print-reply', '--dest=' + name,
                                   '/org/mpris/MediaPlayer2', 'org.freedesktop.DBus.Properties.Get',
                                   'string:org.mpris.MediaPlayer2.Player', 'string:PlaybackStatus'])
        match = re.search(r'string "(\w+)"', out) if rc == 0 else None
        return match.group(1) if match else None

    async def command(self, op):
        method = self.OPS.get(op)
        if method is None:
            return False
        if self.playerctl:
            rc, out = await self._run([self.playerctl, op])
            ok = rc == 0
        elif self.dbus_send:
            players = await self._players()
            statuses = {name: await self._status(name) for name in players}
            want = 'Paused' if op == 'play' else 'Playing'
            ordered = sorted(players, key=lambda n: 0 if statuses[n] == want else 1)
            ok = False
            if ordered:
                rc, out = await self._run([self.dbus_send, '--session', '--type=method_call',
                                           '--dest=' + ordered[0], '/org/mpris/MediaPlayer2',
                                           'org.mpris.MediaPlayer2.Player.' + method])
                ok = rc == 0
        else:
            ok = False
        self.log.append((op, ok))
        del self.log[:-20]
        if not ok:
            log.info('AVRCP %s: no MPRIS player / tool could handle it', op)
        return ok


KEY_OPS = {PassThroughFrame.OperationId.PLAY: 'play', PassThroughFrame.OperationId.PAUSE: 'pause',
           PassThroughFrame.OperationId.STOP: 'stop', PassThroughFrame.OperationId.FORWARD: 'next',
           PassThroughFrame.OperationId.BACKWARD: 'previous'}


class TargetDelegate(avrcp.Delegate):
    """AVRCP target: passthrough keys -> MPRIS (press only), VOLUME_UP/DOWN -> the BT sink volume, playback status
    reported to the headset (so its play/pause button sends the right key)."""

    def __init__(self, link):
        super().__init__(supported_events=[avrcp.EventId.PLAYBACK_STATUS_CHANGED])
        self.link = link
        self.playback_status = avrcp.PlayStatus.STOPPED

    async def on_key_event(self, key, pressed, data):
        log.info('AVRCP key %s %s from %s', getattr(key, 'name', key), 'down' if pressed else 'up', self.link.mac)
        self.link.mgr.hub.emit('avrcp_key', mac=self.link.mac, key=getattr(key, 'name', str(key)), pressed=pressed)
        if not pressed:
            return
        op = KEY_OPS.get(key)
        if op is not None:
            await self.link.mgr.mpris.command(op)
            return
        if key in (PassThroughFrame.OperationId.VOLUME_UP, PassThroughFrame.OperationId.VOLUME_DOWN):
            if self.link.bridge is not None:
                step = 5 if key == PassThroughFrame.OperationId.VOLUME_UP else -5
                await self.link.mgr.pulse.set_volume(self.link.bridge.name, step)
            return
        raise avrcp.Delegate.AvcError(avrcp.avc.ResponseFrame.ResponseCode.NOT_IMPLEMENTED)


# ============================================================================================ SDP + per link
async def sdp_query_a2dp_sink(connection):
    """AVDTP version tuple if the peer has an A2DP Audio Sink record, else None."""
    client = sdp.Client(connection)
    await client.connect()
    try:
        records = await client.search_attributes([BT_AUDIO_SINK_SERVICE],
                                                 [sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID,
                                                  sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID])
        if not records:
            return None
        version = (1, 3)
        for attributes in records:
            profiles = sdp.ServiceAttribute.find_attribute_in_list(
                attributes, sdp.SDP_BLUETOOTH_PROFILE_DESCRIPTOR_LIST_ATTRIBUTE_ID)
            for descriptor in (profiles.value if profiles is not None else []):
                if descriptor.type == sdp.DataElement.SEQUENCE and len(descriptor.value) >= 2 \
                        and isinstance(descriptor.value[1].value, int):
                    version = (descriptor.value[1].value >> 8, descriptor.value[1].value & 0xFF)
        return version
    finally:
        try:
            await client.disconnect()
        except Exception:                                              # noqa: BLE001
            pass


def mac_of(address):
    return address.to_string(with_type_qualifier=False).upper()


def sbc_info_of(configuration):
    for capability in configuration or []:
        if isinstance(capability, avdtp.MediaCodecCapabilities) \
                and capability.media_codec_type == a2dp.CodecType.SBC \
                and isinstance(capability.media_codec_information, a2dp.SbcMediaCodecInformation):
            return capability.media_codec_information
    return None


class A2dpLink:
    def __init__(self, mgr, connection, mac, name):
        self.mgr, self.connection, self.mac, self.name = mgr, connection, mac, name
        self.protocol = None
        self.source = None
        self._stream = None
        self.acceptor = False
        self.pump = None
        self.bridge = None
        self.closed = False
        self.failures = 0
        self.op_lock = asyncio.Lock()
        self.avrcp = None
        self.avrcp_delegate = None
        self.params = None
        self.tasks = []
        self.pump_failed = None

    @property
    def stream(self):
        """Our AVDTP Stream: created by us (initiator) or by Bumble when the peer configured our source."""
        if self._stream is not None:
            return self._stream
        if self.protocol is not None and self.protocol.streams:
            return next(iter(self.protocol.streams.values()))
        return None

    @stream.setter
    def stream(self, value):
        self._stream = value

    # ---- construction (initiator): SDP is done by the manager; this is AVDTP
    def _params(self):
        info = choose_config(sbc_info_of(self.source.configuration))
        if info is None:
            raise RuntimeError('no usable SBC configuration')
        return params_of(info)

    def _make_pump(self):
        return SbcPump(self._params, on_started=self._pump_started, on_stopped=self._pump_stopped,
                       on_failed=self._pump_failed, lib=self.mgr.lib)

    async def open_initiator(self, version):
        self.protocol = await avdtp.Protocol.connect(self.connection, version)
        self.protocol.on(avdtp.Protocol.EVENT_CLOSE, lambda: self._avdtp_lost('AVDTP signalling channel closed'))
        endpoints = await self.protocol.discover_remote_endpoints()
        sink = self.protocol.find_remote_sink_by_codec(avdtp.AVDTP_AUDIO_MEDIA_TYPE, a2dp.CodecType.SBC)
        if sink is None:
            raise RuntimeError('peer has no free SBC sink endpoint (%d endpoints)' % len(list(endpoints)))
        remote = sbc_info_of([c for c in sink.capabilities if isinstance(c, avdtp.MediaCodecCapabilities)])
        info = choose_config(remote) if remote is not None else None
        if info is None:
            raise RuntimeError('no common SBC configuration (peer: %s)' % (remote,))
        caps = avdtp.MediaCodecCapabilities(media_type=avdtp.AVDTP_AUDIO_MEDIA_TYPE,
                                            media_codec_type=a2dp.CodecType.SBC, media_codec_information=info)
        self.pump = self._make_pump()
        self.source = self.protocol.add_source(caps, self.pump)
        self.stream = await self.protocol.create_stream(self.source, sink)       # Set_Configuration
        await self.stream.open()                                                  # Open + RTP channel
        self._hook_source()
        self.params = params_of(info)
        await self.audio_up()

    def adopt_acceptor(self, protocol):
        """Peer-initiated AVDTP: it will Discover/Get_Capabilities/Set_Configuration/Open/Start our source."""
        self.protocol = protocol
        self.acceptor = True
        protocol.on(avdtp.Protocol.EVENT_CLOSE, lambda: self._avdtp_lost('AVDTP signalling channel closed'))
        self.pump = self._make_pump()
        caps = avdtp.MediaCodecCapabilities(
            media_type=avdtp.AVDTP_AUDIO_MEDIA_TYPE, media_codec_type=a2dp.CodecType.SBC,
            media_codec_information=a2dp.SbcMediaCodecInformation(
                SF.SF_48000 | SF.SF_44100, CM.JOINT_STEREO | CM.STEREO, BL.BL_16 | BL.BL_12 | BL.BL_8 | BL.BL_4,
                SB.S_8 | SB.S_4, AM.LOUDNESS | AM.SNR, 2, 53))
        self.source = protocol.add_source(caps, self.pump)
        self._hook_source()

    def adopt_avrcp(self, placeholder):
        if placeholder is not None and placeholder.avrcp is not None:
            self.avrcp, self.avrcp_delegate = placeholder.avrcp, placeholder.avrcp_delegate
            self.avrcp_delegate.link = self

    def _hook_source(self):
        src = self.source
        src.on(src.EVENT_OPEN, lambda: self._spawn(self.audio_up()))
        src.on(src.EVENT_CLOSE, lambda: self._spawn(self.audio_down('peer closed the stream')))
        src.on(src.EVENT_ABORT, lambda: self._spawn(self.audio_down('peer aborted the stream')))

    def _spawn(self, coro):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        task.add_done_callback(lambda t: self.tasks.remove(t) if t in self.tasks else None)

    def _avdtp_lost(self, why):
        if not self.closed:
            self._spawn(self.audio_down(why))

    # ---- audio sink lifecycle
    async def audio_up(self):
        if self.closed or self.bridge is not None:
            return
        bridge = AudioBridge(self.mgr.pulse, self.mac, DESCRIPTION_PREFIX + self.name, self.on_audio_active,
                             idle_grace=self.mgr.idle_grace, poll_interval=self.mgr.poll_interval)
        bridge.on_reader_died = lambda why: self._spawn(self.audio_down(why, error=True))
        self.bridge = bridge
        try:
            await bridge.create()
        except Exception:
            self.bridge = None
            await bridge.destroy()
            raise
        self.mgr.hub.emit('a2dp_attached', mac=self.mac, sink=bridge.name, description=bridge.description)
        if self.mgr.avrcp_on:
            self._spawn(self._avrcp_later())

    async def audio_down(self, why, error=False):
        bridge, self.bridge = self.bridge, None
        if bridge is None:
            return
        await bridge.stop_reader()
        if self.pump is not None and self.pump.running:
            try:
                await self.pump.stop()
            except Exception:                                          # noqa: BLE001
                pass
        await bridge.destroy()
        log.info('a2dp %s audio down: %s', self.mac, why)
        self.mgr.hub.emit('a2dp_detached', mac=self.mac, reason=why)

    # ---- activity-driven streaming
    async def on_audio_active(self, active):
        if self.closed:
            return
        async with self.op_lock:
            if self.closed or self.bridge is None:
                return
            if active:
                try:
                    await asyncio.wait_for(self._ensure_streaming(), 15)
                    self.failures = 0
                    self.mgr.hub.emit('a2dp_streaming', mac=self.mac, on=True)
                except Exception as error:                             # noqa: BLE001
                    self.failures += 1
                    log.warning('a2dp %s start streaming failed (%d): %r', self.mac, self.failures, error)
                    if self.failures >= 3:
                        await self.mgr.teardown(self.mac, 'streaming failed: %r' % (error,))
            else:
                await self.bridge.stop_reader()
                try:
                    if self.stream is not None and self.stream.state == avdtp.State.STREAMING:
                        await asyncio.wait_for(self.stream.stop(), 5)
                except Exception as error:                             # noqa: BLE001
                    log.info('a2dp %s suspend: %r', self.mac, error)
                self.mgr.hub.emit('a2dp_streaming', mac=self.mac, on=False)
            self._status_changed()

    async def _ensure_streaming(self):
        stream = self.stream
        if stream is None:
            raise RuntimeError('no AVDTP stream (peer has not configured one)')
        if stream.state == avdtp.State.CONFIGURED:
            await stream.open()
        if stream.state == avdtp.State.OPEN:
            await stream.start()                                       # Start + SbcPump.start
        elif stream.state != avdtp.State.STREAMING:
            raise RuntimeError('stream in state %s' % stream.state.name)
        await self._sync_reader()

    async def _sync_reader(self):
        bridge = self.bridge
        if bridge is None:
            return
        if self.pump is not None and self.pump.running and bridge.active:
            await bridge.start_reader(self.pump.params.rate, self.pump.feed)

    def _pump_started(self):
        if self.bridge is not None and self.bridge.active:
            self._spawn(self._sync_reader())
        self._status_changed()

    def _pump_stopped(self):
        if self.bridge is not None:
            self._spawn(self.bridge.stop_reader())
        self._status_changed()

    def _pump_failed(self, error):
        self._spawn(self.mgr.teardown(self.mac, 'pump failed: %r' % (error,)))

    # ---- AVRCP
    async def _avrcp_later(self):
        await asyncio.sleep(self.mgr.avrcp_delay)
        if self.closed or self.avrcp is not None and self.avrcp.avctp_protocol is not None:
            return
        try:
            proto = self._new_avrcp()
            await asyncio.wait_for(proto.connect(self.connection), 5)
            log.info('a2dp %s: AVRCP connected (we opened it)', self.mac)
        except Exception as error:                                     # noqa: BLE001
            log.info('a2dp %s: AVRCP not connected: %r', self.mac, error)
            self.avrcp = None

    def _new_avrcp(self):
        self.avrcp_delegate = TargetDelegate(self)
        self.avrcp = avrcp.Protocol(self.avrcp_delegate)
        return self.avrcp

    def _status_changed(self):
        delegate, proto = self.avrcp_delegate, self.avrcp
        if delegate is None or proto is None or proto.avctp_protocol is None:
            return
        status = avrcp.PlayStatus.PLAYING if (self.pump is not None and self.pump.running and self.bridge is not None
                                              and self.bridge.active) else avrcp.PlayStatus.PAUSED
        if status != delegate.playback_status:
            delegate.playback_status = status
            try:
                proto.notify_playback_status_changed(status)
            except Exception as error:                                 # noqa: BLE001
                log.info('avrcp notify: %r', error)

    # ---- close
    async def close(self, why):
        if self.closed:
            return
        self.closed = True
        for task in list(self.tasks):
            if task is not asyncio.current_task():
                task.cancel()
        stream, protocol = self.stream, self.protocol
        bridge, self.bridge = self.bridge, None
        if bridge is not None:
            await bridge.stop_reader()
        if self.pump is not None:
            try:
                await self.pump.stop()
            except Exception:                                          # noqa: BLE001
                pass
        if bridge is not None:                                         # the user-visible sink goes first
            await bridge.destroy()
            self.mgr.hub.emit('a2dp_detached', mac=self.mac, reason=why)
        if stream is not None and stream.state in (avdtp.State.OPEN, avdtp.State.STREAMING) \
                and not self.connection_lost():
            try:
                await asyncio.wait_for(stream.close(), 1.0)
            except Exception:                                          # noqa: BLE001
                pass
        if protocol is not None and not self.connection_lost():
            try:
                await asyncio.wait_for(protocol.l2cap_channel.disconnect(), 1.0)
            except Exception:                                          # noqa: BLE001
                pass
        if self.avrcp is not None and self.avrcp.avctp_protocol is not None:
            try:
                await asyncio.wait_for(self.avrcp.avctp_protocol.l2cap_channel.disconnect(), 1.0)
            except Exception:                                          # noqa: BLE001
                pass

    def connection_lost(self):
        return self.connection.handle not in self.mgr.core.device.connections

    def status(self):
        return {'sink': self.bridge.name if self.bridge else None,
                'active': bool(self.bridge and self.bridge.active),
                'stream': self.stream.state.name if self.stream else None,
                'streaming': bool(self.pump and self.pump.running),
                'params': dict(self.pump.params._asdict()) if self.pump and self.pump.params else None,
                'pump': dict(self.pump.stats) if self.pump else None,
                'avrcp': bool(self.avrcp and self.avrcp.avctp_protocol is not None)}


# ================================================================================================= manager
class A2dpManager:
    """Owned by Core. Same shape as HidManager: attach(core), on_connection, setup, forget, close_all, status."""

    def __init__(self, hub, cache_path=None, pulse=None, mpris=None, lib=None, idle_grace=IDLE_GRACE,
                 poll_interval=2.0, avrcp_on=True, avrcp_delay=AVRCP_CONNECT_DELAY, auto_delay=AUTO_SETUP_DELAY):
        self.hub = hub
        self.cache_path = cache_path
        self.cache = self._load()            # mac -> {name, version}: bonded devices that have an A2DP sink record
        self.pulse = pulse or Pulse()
        self.mpris = mpris or Mpris()
        self.lib = lib
        self.idle_grace, self.poll_interval = idle_grace, poll_interval
        self.avrcp_on, self.avrcp_delay, self.auto_delay = avrcp_on, avrcp_delay, auto_delay
        self.links = {}                      # mac -> A2dpLink
        self.locks = {}
        self.core = None
        self.listener = None
        self.pending_avrcp = {}              # mac -> placeholder A2dpLink holding an AVRCP session opened first

    # ---- cache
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

    def knows(self, mac):
        return mac in self.cache

    def audio_active(self, mac):
        link = self.links.get(mac)
        return bool(link and link.bridge is not None)

    def status(self):
        return {'links': {mac: link.status() for mac, link in self.links.items()}, 'cached': sorted(self.cache),
                'sbc': sbc_available(), 'mpris': self.mpris.playerctl or self.mpris.dbus_send}

    # ---- core glue
    def attach(self, core):
        self.core = core
        device = core.device
        self.listener = avdtp.Listener(registrar=None, version=(1, 3))
        self.listener.on(avdtp.Listener.EVENT_CONNECTION, self._on_inbound_protocol)
        device.create_l2cap_server(ClassicChannelSpec(avdtp.AVDTP_PSM), self._on_avdtp_l2cap)
        device.create_l2cap_server(ClassicChannelSpec(avctp.AVCTP_PSM), self._on_avctp_l2cap)
        device.sdp_service_records = dict(device.sdp_service_records or {})
        device.sdp_service_records[A2DP_SOURCE_RECORD_HANDLE] = a2dp.make_audio_source_service_sdp_records(
            A2DP_SOURCE_RECORD_HANDLE)
        device.sdp_service_records[AVRCP_TARGET_RECORD_HANDLE] = avrcp.TargetServiceSdpRecord(
            AVRCP_TARGET_RECORD_HANDLE, supported_features=avrcp.TargetFeatures.CATEGORY_1).to_service_attributes()

    async def startup(self):
        """Remove sinks left behind by a crashed/killed previous btd."""
        try:
            await self.pulse.cleanup_stale()
        except Exception as error:                                     # noqa: BLE001
            log.warning('stale sink cleanup failed: %r', error)

    def _lock(self, mac):
        return self.locks.setdefault(mac, asyncio.Lock())

    def _name_for(self, mac):
        core = self.core
        name = None
        for transport in ('classic', 'le'):
            seen = core.seen.get((transport, mac))
            if seen and seen.get('name'):
                name = seen['name']
        return name or core.meta.get(mac, {}).get('name') or self.cache.get(mac, {}).get('name') or mac

    async def _peer_ok(self, connection, wait=3.0):
        mac = mac_of(connection.peer_address)
        await self.core.refresh_bonded()
        if mac not in self.core.bonded_macs:
            return False
        end = time.monotonic() + wait
        while not connection.is_encrypted:
            if time.monotonic() > end:
                return False
            await asyncio.sleep(0.05)
        return True

    # ---- connection lifecycle
    def on_connection(self, connection, mac, transport):
        if transport != 'classic':
            return
        connection.on('disconnection', lambda reason: asyncio.ensure_future(self.teardown(mac, 'disconnected')))
        if self.knows(mac):
            asyncio.ensure_future(self._auto_setup(connection, mac))

    async def _auto_setup(self, connection, mac):
        """A bonded audio device reconnected to us: give it a moment to open AVDTP itself, then do it ourselves."""
        await asyncio.sleep(self.auto_delay)
        if connection.handle not in self.core.device.connections or mac in self.links:
            return
        try:
            await self.setup(connection, mac)
        except Exception as error:                                     # noqa: BLE001
            log.info('auto A2DP setup for %s: %r', mac, error)

    async def teardown(self, mac, why):
        pending = self.pending_avrcp.pop(mac, None)
        if pending is not None:
            await pending.close(why)
        link = self.links.pop(mac, None)
        if link is None:
            return
        log.info('a2dp %s teardown: %s', mac, why)
        await link.close(why)

    async def forget(self, mac):
        await self.teardown(mac, 'bond removed')
        if self.cache.pop(mac, None) is not None:
            self._save()

    async def close_all(self):
        for mac in list(self.links):
            try:
                await asyncio.wait_for(self.teardown(mac, 'btd shutdown'), 3.0)
            except Exception as error:                                 # noqa: BLE001
                log.warning('a2dp teardown %s: %r', mac, error)
        for link in list(self.links.values()):                         # teardown timed out: still unload the sinks
            self.links.pop(link.mac, None)
        emergency_cleanup()

    # ---- inbound AVDTP / AVCTP
    def _on_avdtp_l2cap(self, channel):
        async def vet():
            if not await self._peer_ok(channel.connection):
                log.warning('refusing AVDTP channel from non-bonded/unencrypted %s',
                            mac_of(channel.connection.peer_address))
                try:
                    await asyncio.wait_for(channel.disconnect(), 2)
                except Exception:                                      # noqa: BLE001
                    pass
                return
            self.listener.on_l2cap_connection(channel)
        # the listener routes the SECOND channel (media) of an existing signalling session by connection handle
        if channel.connection.handle in self.listener.servers:
            self.listener.on_l2cap_connection(channel)
        else:
            asyncio.ensure_future(vet())

    def _on_inbound_protocol(self, protocol):
        connection = protocol.l2cap_channel.connection
        mac = mac_of(connection.peer_address)
        if mac in self.links and self.links[mac].protocol is not None and not self.links[mac].closed:
            log.info('inbound AVDTP from %s while a link exists: ignoring', mac)
            return
        link = A2dpLink(self, connection, mac, self._name_for(mac))
        self.links[mac] = link
        link.adopt_avrcp(self.pending_avrcp.pop(mac, None))
        link.adopt_acceptor(protocol)
        self.cache.setdefault(mac, {'name': link.name})
        self._save()
        log.info('a2dp %s: peer-initiated AVDTP', mac)

    def _on_avctp_l2cap(self, channel):
        async def vet():
            connection = channel.connection
            mac = mac_of(connection.peer_address)
            if not await self._peer_ok(connection):
                try:
                    await asyncio.wait_for(channel.disconnect(), 2)
                except Exception:                                      # noqa: BLE001
                    pass
                return
            link = self.links.get(mac) or self.pending_avrcp.get(mac)
            if link is None:                                           # AVRCP before AVDTP: placeholder link
                link = self.pending_avrcp[mac] = A2dpLink(self, connection, mac, self._name_for(mac))
            if link.avrcp is not None and link.avrcp.avctp_protocol is not None:
                try:
                    await asyncio.wait_for(channel.disconnect(), 2)    # already have one
                except Exception:                                      # noqa: BLE001
                    pass
                return
            proto = link._new_avrcp()
            try:
                proto._on_avctp_connection(channel)
            except Exception as error:                                 # noqa: BLE001
                log.warning('AVRCP accept failed: %r', error)
        asyncio.ensure_future(vet())

    # ---- outbound (user connect, or auto after an inbound ACL)
    async def setup(self, connection, mac):
        """After btd connected to a BONDED classic peer. -> {'a2dp': bool, optional 'sink', 'a2dp_error'}.
        A peer without an A2DP sink record is not an error ({'a2dp': False})."""
        async with self._lock(mac):
            link = self.links.get(mac)
            if link is not None and not link.closed and link.bridge is not None:
                return {'a2dp': True, 'sink': link.bridge.name}
            if not sbc_available():
                return {'a2dp': False, 'a2dp_error': 'libsbc missing'} if self.knows(mac) else {'a2dp': False}
            try:
                return await asyncio.wait_for(self._setup_locked(connection, mac, link), SETUP_TIMEOUT)
            except Exception as error:                                 # noqa: BLE001
                log.warning('a2dp setup for %s failed: %r', mac, error)
                await self.teardown(mac, 'setup failed')
                return {'a2dp': False, 'a2dp_error': repr(error)}

    async def _setup_locked(self, connection, mac, existing):
        if not connection.is_encrypted:
            await asyncio.wait_for(connection.authenticate(), 10)
        version = await asyncio.wait_for(sdp_query_a2dp_sink(connection), 8)
        if version is None:
            return {'a2dp': False}
        self.cache[mac] = {'name': self._name_for(mac), 'version': '%d.%d' % version}
        self._save()
        if existing is not None and not existing.closed:
            if existing.acceptor and existing.protocol is not None and not existing.connection_lost():
                # the headset's own AVDTP session is up but not yet configured/opened: give it a moment
                for _ in range(40):
                    if existing.bridge is not None:
                        return {'a2dp': True, 'sink': existing.bridge.name}
                    await asyncio.sleep(0.1)
            await self.teardown(mac, 'stale A2DP session replaced')      # peer closed the stream: start over
        link = A2dpLink(self, connection, mac, self._name_for(mac))
        self.links[mac] = link
        link.adopt_avrcp(self.pending_avrcp.pop(mac, None))
        await link.open_initiator(version)
        return {'a2dp': True, 'sink': link.bridge.name}


# ========================================================================================== CLI (orphan sweep)
def main(argv=None):
    import argparse
    import sys
    parser = argparse.ArgumentParser(description='Remove orphan btd null sinks (after a crash / kill -9 of btd).')
    parser.add_argument('cmd', choices=['cleanup'])
    parser.add_argument('--pactl', default='pactl')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(message)s')

    async def run():
        pulse = Pulse(pactl=args.pactl)
        return await pulse.cleanup_stale()
    count = asyncio.run(run())
    print('removed %d orphan sink module(s)' % count)
    return 0


if __name__ == '__main__':
    import sys
    sys.exit(main())
