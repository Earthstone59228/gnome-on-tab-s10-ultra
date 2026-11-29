// idle-blank@fedora-tab — GNOME idle timeout for the Tab S10 Ultra session.
//
// WHY: this session has no gnome-session. fake_sessionmanager.py never emits Presence StatusChanged, so the shell's
// ScreenShield never sees "idle" and org.gnome.desktop.session idle-delay would do nothing. A real panel power-down
// (KMS DPMS / bl_power) is forbidden (doc 00 hard rule, pogo LCD_OFF crash loop).
//
// v2 (2026-11-21, normal-desktop pass): after idle-delay seconds without input (mutter core idle monitor) call
// screen-blank-cover's org.fedoratab.ScreenBlank.IdleSleep(). That runs the stock GNOME idle flow: the desktop dims
// over 10 s (any input cancels), then the lock screen comes up and fades to black (or AOD), and any input wakes it.
// Waking, AOD and the 30 Hz refresh are all handled there now (refresh.js moved into screen-blank-cover), so this
// extension only decides WHEN. v1 (overlay Blank + own wake/30 Hz logic): extension.js.pre-normaldesk-20261121.
// Not triggered while an MPRIS player reports PlaybackStatus=Playing (video/music), until 2 h of idle.
// Kill switches: /usr/local/etc/no-idle-blank or ~/.config/no-idle-blank (checked at each idle), or idle-delay 0.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const SB_DEST = 'org.gnome.Shell';
const SB_PATH = '/org/fedoratab/ScreenBlank';
const SB_IFACE = 'org.fedoratab.ScreenBlank';
const RETRY_S = 60;
const MEDIA_CAP_MS = 2 * 3600 * 1000;
const POLL_S = 30;   // fallback: an idle watch added before the idle monitor is fully up may never fire (RUN24 live)

function killSwitch() {
    return GLib.file_test('/usr/local/etc/no-idle-blank', GLib.FileTest.EXISTS) ||
        GLib.file_test(GLib.build_filenamev([GLib.get_home_dir(), '.config', 'no-idle-blank']), GLib.FileTest.EXISTS);
}

function dbusCall(dest, path, iface, method, params, replyType, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        Gio.DBus.session.call(dest, path, iface, method, params,
            replyType ? new GLib.VariantType(replyType) : null,
            Gio.DBusCallFlags.NONE, timeoutMs, null, (conn, res) => {
                try {
                    resolve(conn.call_finish(res));
                } catch (e) {
                    reject(e);
                }
            });
    });
}

async function screenDark() {
    const r = await dbusCall(SB_DEST, SB_PATH, 'org.freedesktop.DBus.Properties', 'Get',
        new GLib.Variant('(ss)', [SB_IFACE, 'Dark']), '(v)');
    return r.recursiveUnpack()[0] === true;
}

async function playingPlayer() {
    const names = (await dbusCall('org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
        'ListNames', null, '(as)')).recursiveUnpack()[0];
    for (const n of names.filter(x => x.startsWith('org.mpris.MediaPlayer2.'))) {
        try {
            const r = await dbusCall(n, '/org/mpris/MediaPlayer2', 'org.freedesktop.DBus.Properties', 'Get',
                new GLib.Variant('(ss)', ['org.mpris.MediaPlayer2.Player', 'PlaybackStatus']), '(v)', 1500);
            if (r.recursiveUnpack()[0] === 'Playing')
                return n;
        } catch (_e) { /* player gone or not answering: ignore it */ }
    }
    return null;
}

export default class IdleBlankExtension extends Extension {
    enable() {
        this._gen = (this._gen ?? 0) + 1;
        this._monitor = global.backend.get_core_idle_monitor();
        this._settings = new Gio.Settings({schema_id: 'org.gnome.desktop.session'});
        this._idleId = 0;
        this._retryId = 0;
        this._busy = false;
        this._lastTryUs = this._lastTryUs ?? 0;
        this._quietLogged = false;
        this._settings.connectObject('changed::idle-delay', () => this._arm(), this);
        this._arm();
        this._pollId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, POLL_S, () => {
            const ms = this._delayMs();
            if (this._monitor && ms > 0) {
                if (this._monitor.get_idletime() < ms)
                    this._quietLogged = false;
                else if (!this._busy && !this._retryId &&
                    (GLib.get_monotonic_time() - this._lastTryUs) / 1000 >= ms)
                    this._onIdle('poll');
            }
            return GLib.SOURCE_CONTINUE;
        });
    }

    disable() {
        this._gen++;
        this._settings?.disconnectObject(this);
        this._clearIdle();
        this._clearRetry();
        if (this._pollId) {
            GLib.source_remove(this._pollId);
            this._pollId = 0;
        }
        this._settings = null;
        this._monitor = null;
    }

    _delayMs() {
        return this._settings ? this._settings.get_uint('idle-delay') * 1000 : 0;
    }

    _arm() {
        this._clearIdle();
        this._clearRetry();
        const ms = this._delayMs();
        if (ms <= 0) {
            console.log('idle-blank: idle-delay 0 -> disabled');
            return;
        }
        this._idleId = this._monitor.add_idle_watch(ms, () => this._onIdle('watch'));
        console.log(`idle-blank: v2 armed, idle-delay ${ms / 1000} s`);
    }

    _clearIdle() {
        if (this._idleId) {
            this._monitor.remove_watch(this._idleId);
            this._idleId = 0;
        }
    }

    _clearRetry() {
        if (this._retryId) {
            GLib.source_remove(this._retryId);
            this._retryId = 0;
        }
    }

    _scheduleRetry(seconds) {
        this._clearRetry();
        this._retryId = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, seconds, () => {
            this._retryId = 0;
            const ms = this._delayMs();
            if (this._monitor && ms > 0 && this._monitor.get_idletime() >= ms)
                this._onIdle('retry');
            return GLib.SOURCE_REMOVE;
        });
    }

    async _onIdle(why) {
        if (this._busy)
            return;
        this._busy = true;
        const gen = this._gen;
        try {
            if (killSwitch()) {
                if (!this._quietLogged)
                    console.log('idle-blank: kill switch present, not sleeping');
                this._quietLogged = true;
                return;
            }
            if (await screenDark())
                return;     // already dark (power key, cover, lock screen idle)
            if (gen !== this._gen)
                return;
            if (this._monitor.get_idletime() < MEDIA_CAP_MS) {
                const player = await playingPlayer();
                if (gen !== this._gen)
                    return;
                if (player) {
                    console.log(`idle-blank: ${player} Playing -> postponed`);
                    this._scheduleRetry(RETRY_S);
                    return;
                }
            }
            if (this._monitor.get_idletime() < this._delayMs())
                return;     // user came back during the checks
            this._lastTryUs = GLib.get_monotonic_time();
            const r = await dbusCall(SB_DEST, SB_PATH, SB_IFACE, 'IdleSleep', null, '(s)');
            console.log(`idle-blank: idle (${why}) -> ${r.recursiveUnpack()[0]}`);
        } catch (e) {
            console.warn(`idle-blank: ${why}: ${e.message}`);
            if (gen === this._gen)
                this._scheduleRetry(RETRY_S);
        } finally {
            if (gen === this._gen)
                this._busy = false;
        }
    }
}
