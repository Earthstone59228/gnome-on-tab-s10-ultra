// pen-cursor-hide@fedora-tab (2026-10-12, batch 3 item 10) - no mouse arrow for S Pen / touch, arrow for a real mouse.
//
// WHY THE ARROW STAYS AFTER TOUCH (mutter 50.5 source, P by reading; live proof = the logs below): on touch mutter does
// set_cursor_visible(FALSE) -> tracker inhibit -> set_pointer_visible(FALSE), which un-focuses the pointer sprite
// (clutter_seat_uninhibit_unfocus -> clutter-stage.c on_seat_unfocus_inhibited_changed -> current actor NULL). Right after
// that meta_sprite_update_cursor() (meta-sprite.c) returns early because the sprite has no current actor, so the cursor
// renderer is never told to drop the arrow: the pointer is "hidden" logically but the last arrow stays painted.
// The S Pen additionally shows it again: a POINTER-type pen re-shows on every motion, and a tablet-type pen has its own
// tool sprite whose cursor is never subject to pointer visibility (meta_sprite_update_cursor else-branch).
//
// WHAT (v2, same day): while the last input device is a pen or the touchscreen we HOLD two things:
//   1. Clutter.Seat.inhibit_unfocus()  - keeps the pointer sprite focused (hover/clicks keep working, pen as pointer ok)
//   2. Meta.CursorTracker.inhibit_cursor_visibility() - now meta_sprite_update_cursor runs with a current actor and
//      pointer_visible == FALSE, so it calls cursor_renderer.set_cursor(NULL): the arrow really disappears.
// Both are released the moment a mouse/touchpad becomes the last device (mutter's own show/hide counters are untouched:
// ours only add to them). Secondary, for a pen that mutter treats as a tablet tool (own sprite, own arrow): the
// compositor cursor theme is swapped to the all-transparent fedora-tab-blank-cursor (restored on mouse/disable/crash,
// saved value in /usr/local/etc/pen-cursor-hide.saved). Opt out of the theme part: /usr/local/etc/pen-cursor-hide-no-theme.
// Every last-device-changed is logged with name/type/vendor:product/node/capabilities/properties and the decision, so
// the first live session proves which of the cases above is the real one.
//
// Detection is by device capability, not by guessing names: mutter device type first (TOUCHSCREEN / TABLET / PEN /
// ERASER / CURSOR), and for POINTER-type devices the evdev key bitmap (/sys/class/input/eventN/device/capabilities/key:
// BTN_TOOL_PEN 0x140 or BTN_TOOL_RUBBER 0x141 and no BTN_LEFT 0x110 -> pen). Name regex only as a fallback when the
// bitmap cannot be read. The signal used is Meta.Backend::last-device-changed (same signal gnome-shell's keyboard.js
// uses), so there is no per-event handler.
//
// Kill switch: /usr/local/etc/no-pen-cursor-hide (extension stays loaded but inert). Needs the theme installed by
// device-apply.sh (/usr/share/icons/fedora-tab-blank-cursor); without it the extension logs once and does nothing.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';

const BLANK_THEME = 'fedora-tab-blank-cursor';
const THEME_INDEX = `/usr/share/icons/${BLANK_THEME}/index.theme`;
const KILL_FLAG = '/usr/local/etc/no-pen-cursor-hide';
const NO_THEME_FLAG = '/usr/local/etc/pen-cursor-hide-no-theme';
const MAX_DEVICE_LOGS = 300;
const SAVED_FILE = '/usr/local/etc/pen-cursor-hide.saved';   // "reset" or "set:<theme>" while the blank theme is applied
const KEY = 'cursor-theme';
const PEN_AFTER_MOUSE_MS = 400;     // do not blank within this time after the last mouse/touchpad class change
const BTN_LEFT = 0x110, BTN_TOOL_PEN = 0x140, BTN_TOOL_RUBBER = 0x141, ABS_MT_SLOT = 0x2f, INPUT_PROP_DIRECT = 1;   // linux/input.h: INPUT_PROP_POINTER 0, INPUT_PROP_DIRECT 1
const PEN_NAME_RE = /(^|[^a-z])(e-?pen|pen|stylus|wacom|digitizer)([^a-z]|$)/i;

// "c03 0 2000000000000000 100000000000 0 0" (most significant 64-bit word first) -> BigInt, or null
export function parseCapsBitmap(text) {
    const words = text.trim().split(/\s+/).filter(w => /^[0-9a-fA-F]+$/.test(w));
    if (words.length === 0)
        return null;
    let v = 0n;
    for (const w of words)
        v = (v << 64n) | BigInt(`0x${w}`);
    return v;
}

export function hasBit(caps, bit) {
    return ((caps >> BigInt(bit)) & 1n) === 1n;
}

// Pure classification (unit-tested): returns {kind: 'touch'|'pen'|'mouse'|'other', via}
// Order: mutter device type -> evdev capability bitmaps (virtual relay devices keep the real device's bits) -> name.
export function classify(info) {
    const T = info.types;     // {TOUCHSCREEN, TABLET, PEN, ERASER, CURSOR, POINTER, TOUCHPAD}
    const t = info.type;
    if (t === T.TOUCHSCREEN)
        return {kind: 'touch', via: 'type'};
    if (t === T.TABLET || t === T.PEN || t === T.ERASER || t === T.CURSOR)
        return {kind: 'pen', via: 'type'};
    if (t !== T.POINTER && t !== T.TOUCHPAD)
        return {kind: 'other', via: 'type'};
    const key = info.keyCaps, abs = info.absCaps, props = info.props;
    if (key !== null && key !== undefined) {
        const hasLeft = hasBit(key, BTN_LEFT);
        if ((hasBit(key, BTN_TOOL_PEN) || hasBit(key, BTN_TOOL_RUBBER)) && !hasLeft)
            return {kind: 'pen', via: 'caps BTN_TOOL_PEN'};
        // a direct multitouch surface (ABS_MT_SLOT + INPUT_PROP_DIRECT) is a touchscreen even behind a relay
        if (!hasLeft && abs !== null && abs !== undefined && hasBit(abs, ABS_MT_SLOT) &&
            props !== null && props !== undefined && hasBit(props, INPUT_PROP_DIRECT))
            return {kind: 'touch', via: 'caps ABS_MT_SLOT+PROP_DIRECT'};
        return {kind: 'mouse', via: 'caps'};
    }
    if (PEN_NAME_RE.test(info.name ?? ''))
        return {kind: 'pen', via: 'name (caps unreadable)'};
    return {kind: 'mouse', via: 'default (caps unreadable)'};
}

class PenCursorHide {
    constructor() {
        this._settings = new Gio.Settings({schema_id: 'org.gnome.desktop.interface'});
        this._classes = new Map();
        this._active = false;       // blank theme applied by us
        this._held = false;         // unfocus + visibility holds taken
        this._writing = false;
        this._lastMouseMs = -1e9;
        this._inert = false;        // whole extension off (kill switch handled per event)
        this._themeOk = false;
        this._nLogs = 0;
        this._seat = global.stage.context.get_backend().get_default_seat();
        this._tracker = global.backend.get_cursor_tracker();
        const T = Clutter.InputDeviceType;
        this._types = {
            TOUCHSCREEN: T.TOUCHSCREEN_DEVICE, TABLET: T.TABLET_DEVICE, PEN: T.PEN_DEVICE,
            ERASER: T.ERASER_DEVICE, CURSOR: T.CURSOR_DEVICE, POINTER: T.POINTER_DEVICE,
            TOUCHPAD: T.TOUCHPAD_DEVICE,
        };

        // stale blank theme from a crashed run: put the saved value back
        this._recoverStale();

        this._themeOk = GLib.file_test(THEME_INDEX, GLib.FileTest.EXISTS);
        if (!this._themeOk)
            console.warn(`pen-cursor-hide: blank theme missing (${THEME_INDEX}); only the focus+visibility hold is used`);
        this._settings.connectObject(`changed::${KEY}`, () => this._onThemeChanged(), this);
        // 2026-10-12: a mouse that goes away (BT mouse disconnected) must not leave the arrow showing until the next pen move
        this._lastMouseDev = null;
        this._seat.connectObject('device-removed',
            (_seat, device) => {
                try {
                    this._onDeviceRemoved(device);
                } catch (e) {
                    console.warn(`pen-cursor-hide: device-removed handler: ${e.message}`);
                }
            }, this);
        global.backend.connectObject('last-device-changed',
            (_backend, device) => {
                try {
                    this._onLastDevice(device);
                } catch (e) {
                    console.warn(`pen-cursor-hide: last-device handler: ${e.message}`);
                }
            }, this);
        console.log(`pen-cursor-hide: v2 enabled (hold unfocus+visibility, theme=${this._themeOk})`);
    }

    _nowMs() {
        return GLib.get_monotonic_time() / 1000;
    }

    // evdev bitmap files under /sys/class/input/eventN/device/ ('capabilities/key', 'capabilities/abs', 'properties')
    _readSys(device, rel) {
        try {
            const node = device.get_device_node();      // /dev/input/eventN
            const m = /\/(event\d+)$/.exec(node ?? '');
            if (!m)
                return null;
            const [ok, bytes] = GLib.file_get_contents(`/sys/class/input/${m[1]}/device/${rel}`);
            return ok ? parseCapsBitmap(new TextDecoder().decode(bytes)) : null;
        } catch (e) {
            return null;
        }
    }

    _classOf(device) {
        let c = this._classes.get(device);
        if (c)
            return c;
        const keyCaps = this._readSys(device, 'capabilities/key');
        const absCaps = this._readSys(device, 'capabilities/abs');
        const props = this._readSys(device, 'properties');
        c = classify({
            types: this._types,
            type: device.get_device_type(),
            name: device.get_device_name(),
            keyCaps, absCaps, props,
        });
        c.info = `vid:pid=${this._hex(device.get_vendor_id?.())}:${this._hex(device.get_product_id?.())} ` +
            `node=${device.get_device_node()} caps=${this._tryCaps(device)} ` +
            `key=${keyCaps === null ? '?' : keyCaps.toString(16)} abs=${absCaps === null ? '?' : absCaps.toString(16)} ` +
            `props=${props === null ? '?' : props.toString(16)}`;
        this._classes.set(device, c);
        return c;
    }

    _hex(v) {
        return v === undefined || v === null ? '?' : Number(v).toString(16);
    }

    _tryCaps(device) {
        try {
            return `0x${device.get_capabilities().toString(16)}`;
        } catch (e) {
            return '?';
        }
    }

    _onLastDevice(device) {
        if (this._inert || !device)
            return;
        const c = this._classOf(device);
        const killed = GLib.file_test(KILL_FLAG, GLib.FileTest.EXISTS);
        const now = this._nowMs();
        let action = 'keep';
        if (killed) {
            action = 'killswitch';
            this._setHidden(false, null, 'kill switch');
        } else if (c.kind === 'mouse') {
            this._lastMouseMs = now;
            this._lastMouseDev = device;
            action = 'show';
            this._setHidden(false, null, `mouse "${device.get_device_name()}"`);
        } else if (c.kind === 'pen' || c.kind === 'touch') {
            if (now - this._lastMouseMs >= PEN_AFTER_MOUSE_MS) {
                action = 'hide';
                this._setHidden(true, c.kind, `${c.kind} "${device.get_device_name()}"`);
            } else {
                action = 'held-back(mouse<400ms)';
            }
        }
        // keyboards etc.: keep the current state
        if (this._nLogs < MAX_DEVICE_LOGS) {
            this._nLogs++;
            console.log(`pen-cursor-hide: last-device "${device.get_device_name()}" type=${device.get_device_type()} ` +
                `${c.info} -> ${c.kind} (${c.via}) action=${action} held=${this._held} theme=${this._active} ` +
                `pointerVisible=${this._tracker.get_pointer_visible()}`);
        }
    }

    _onDeviceRemoved(device) {
        if (this._inert || !device || device !== this._lastMouseDev)
            return;
        this._lastMouseDev = null;
        if (GLib.file_test(KILL_FLAG, GLib.FileTest.EXISTS))
            return;
        console.log(`pen-cursor-hide: pointer device "${device.get_device_name()}" removed -> hide`);
        this._setHidden(true, 'touch', `mouse removed "${device.get_device_name()}"`);
    }

    // hidden: hold unfocus+visibility; theme swap on top for pens (tablet-tool sprites draw their own arrow)
    _setHidden(hidden, kind, why) {
        if (hidden && !this._held) {
            this._seat.inhibit_unfocus();
            this._tracker.inhibit_cursor_visibility();
            this._held = true;
            console.log(`pen-cursor-hide: cursor hidden (hold) by ${why}`);
        } else if (!hidden && this._held) {
            this._tracker.uninhibit_cursor_visibility();
            this._seat.uninhibit_unfocus();
            this._held = false;
            console.log(`pen-cursor-hide: cursor shown (release) by ${why}`);
        }
        const wantTheme = hidden && kind === 'pen' && this._themeOk &&
            !GLib.file_test(NO_THEME_FLAG, GLib.FileTest.EXISTS);
        this._setBlank(wantTheme, why);
    }

    _writeSaved(text) {
        try {
            if (text === null) {
                if (GLib.file_test(SAVED_FILE, GLib.FileTest.EXISTS))
                    Gio.File.new_for_path(SAVED_FILE).delete(null);
            } else {
                GLib.file_set_contents(SAVED_FILE, `${text}\n`);
            }
        } catch (e) {
            // Phase 3: /usr/local/etc is root-owned for a non-root shell; the named action writes the same marker.
            // Synchronous, so a quick set-then-clear cannot reorder.
            try {
                Gio.Subprocess.new(['/usr/local/bin/tablet-do', 'pen-cursor-saved',
                    text === null ? 'clear' : (text === 'reset' ? 'reset' : text)], Gio.SubprocessFlags.NONE).wait_check(null);
            } catch (e2) {
                console.warn(`pen-cursor-hide: saved-state file: ${e.message}; tablet-do pen-cursor-saved: ${e2.message}`);
            }
        }
    }

    _readSaved() {
        try {
            const [ok, bytes] = GLib.file_get_contents(SAVED_FILE);
            return ok ? new TextDecoder().decode(bytes).trim() : null;
        } catch (e) {
            return null;
        }
    }

    _restoreFrom(saved) {
        this._writing = true;
        try {
            if (saved && saved.startsWith('set:'))
                this._settings.set_string(KEY, saved.slice(4));
            else
                this._settings.reset(KEY);
        } finally {
            this._writing = false;
        }
    }

    _recoverStale() {
        try {
            if (this._settings.get_string(KEY) !== BLANK_THEME)
                return;
            const saved = this._readSaved();
            console.warn(`pen-cursor-hide: blank theme was left applied (crash?) - restoring ${saved ?? 'default'}`);
            this._restoreFrom(saved);
            this._writeSaved(null);
        } catch (e) {
            console.warn(`pen-cursor-hide: stale recovery: ${e.message}`);
        }
    }

    _setBlank(blank, why) {
        if (blank === this._active)
            return;
        if (blank) {
            const cur = this._settings.get_string(KEY);
            const hasUser = this._settings.get_user_value(KEY) !== null;
            this._writeSaved(hasUser && cur !== BLANK_THEME ? `set:${cur}` : 'reset');
            this._writing = true;
            try {
                this._settings.set_string(KEY, BLANK_THEME);
            } finally {
                this._writing = false;
            }
            this._active = true;
            console.log(`pen-cursor-hide: cursor hidden (${why})`);
        } else {
            this._restoreFrom(this._readSaved());
            this._writeSaved(null);
            this._active = false;
            console.log(`pen-cursor-hide: cursor shown (${why})`);
        }
    }

    _onThemeChanged() {
        if (this._writing || !this._active)
            return;
        // somebody else (Tweaks/Settings) changed the theme while we had it blanked: do not fight it
        console.log('pen-cursor-hide: cursor-theme changed externally - giving up the blank state');
        this._active = false;
        this._writeSaved(null);
    }

    destroy() {
        try {
            global.backend.disconnectObject(this);
            this._seat.disconnectObject(this);
            this._settings.disconnectObject(this);
            this._setHidden(false, null, 'disable');
        } catch (e) {
            console.warn(`pen-cursor-hide: destroy: ${e.message}`);
        }
        this._classes.clear();
        this._settings = null;
        console.log('pen-cursor-hide: disabled');
    }
}

export default class PenCursorHideExtension extends Extension {
    enable() {
        this._impl = new PenCursorHide();
    }

    disable() {
        this._impl?.destroy();
        this._impl = null;
    }
}
