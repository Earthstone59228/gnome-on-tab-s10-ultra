// v5 (2026-11-05): keyboard connector + hall_logical control cover locking.
// Poll its read-only sysfs state (the input node is grabbed by fake_logind).
// Keep the saved AOD flag unchanged; temporarily suppress AOD and wake paths
// while closed. Open removes the black overlay, leaving authentication locked.
// screen-blank@fedora-tab (2026-09-27) — "screen off" for the Tab S10 Ultra session without touching panel power.
//
// WHY NOT bl_power / KMS DPMS: powering the panel down makes mcd_panel post LCD_OFF on sec_input_notifier; the
// pogo driver (stm32_pogo_v3, registered on the same notifier) then detaches the Book Cover Keyboard. Android's
// InputManager sees the keyboard vanish -> CONFIG_KEYBOARD/KEYBOARD_HIDDEN config change -> WindowManager
// transition -> BLASTSync timeout against the stopped SurfaceFlinger -> DEAD_OBJECT -> system_server crash loop
// (logcat 2026-09-27 19:04:57 "handleNotifyPogoKeyboardStatus status=false", crash 19:04:59). Panel power-up also
// produced a spurious extra power-key Shutdown, so the old toggle desynced.
//
// WHAT: a pure-black fullscreen actor on top of the whole shell UI. On this OLED panel black pixels are off, so it
// looks like a real screen-off, and the panel/touch/keyboard never change power state. While blanked, pointer/touch
// and key focus are captured (modal grab) and the grab runs in ActionMode.LOGIN_SCREEN: shell keybindings (Super,
// Alt+Tab, ...) are filtered, but LOGIN_SCREEN is in gsd 50.1 POWER_KEYS_MODE and not in its no-dialog set, so the
// power key still reaches SessionManager.Shutdown -> un-blank (audit 2026-09-27). Fallback to NORMAL mode:
// /usr/local/etc/screen-blank-normal-mode. Other ways back: Escape on the black screen, and any modal dialog opening
// (it would sit invisible underneath and block the power key) un-blanks automatically.
//
// v3 (2026-10-12, batch 1 item 3): the power key was dead (a) on the lock screen and (b) with a popup menu / quick
// settings open. Causes (mutter 50.5 + gsd 50.1 source, binary table of gsd-media-keys):
//  (a) gsd grabs XF86PowerOff (keycode 124) as an external accelerator (modes 0x1f = NORMAL|OVERVIEW|LOCK|UNLOCK|
//      LOGIN, grab flag IGNORE_AUTOREPEAT). On the lock screen mutter handles it -> `accelerator-activated`, STOP, and
//      gsd does nothing in a lock mode, so nothing blanks; the stage never sees the key. Moreover while ANY Clutter
//      grab is active (lock screen = grab on uiGroup, menus = grab on the menu actor) the key event emission chain
//      starts at the grab actor (clutter-key-focus.c create_event_emission_chain), so global.stage captured-event
//      is NOT reached -> the v2 captured-event path could never fire there.
//  (b) POPUP / SYSTEM_MODAL are not in the binding allowed-mode mask -> shell filter-keybinding drops it, the key
//      goes down the grab chain and dies in the menu.
// v3: (1) widen the allowed modes of the gsd power binding to ALL (wraps Main.wm.allowKeybinding, re-applied on every
// gsd re-grab, plus once at enable); (2) listen to global.display `accelerator-activated`, and when the action is the
// binding of keycode 124 toggle the black layer from an idle callback (never inside the key event); (3) the
// captured-event path stays as a fallback for key events mutter did not consume (no isLocked gate any more).
// Anti double-fire: mutter either consumes the key as an accelerator (STOP, stage never sees it) or filters it
// (-> only the captured path can see it) -> mutually exclusive by construction; additionally both paths share one
// press debounce (_lastPressMs). gsd still forwards the same accelerator to fake_sessionmanager.Shutdown -> Toggle()
// outside lock modes: every accelerator event arms a one-shot ~1 s swallow so that this follow-up Toggle() is
// consumed instead of toggling a second time. No explicit menu closing; no bl_power / DPMS.
//
// v4 (2026-10-12, batch 3 items 5+6): optional AOD = the LOCK SCREEN, dimmed, instead of the pure-black screen-off,
// chosen by a quick-settings toggle ("AOD", state = flag file /usr/local/etc/screen-blank-aod). ALL v3 power-key logic
// above is unchanged. How: the same fullscreen layer + modal grab, but its background is black at alpha DIM (default
// 0.85) so the lock dialog / wallpaper stays visible underneath at ~15 % brightness (input still fully blocked: the layer
// keeps the v3 LOGIN_SCREEN modal grab; power / Escape un-blank as before). Every minute the lock-screen group is shifted
// a few px on a 3x3 orbit (screenShieldGroup.translation_*; black edges appear, which is fine on OLED) and, after N
// minutes, the layer becomes opaque black (= the v3 pure-black screen-off); a tap shows the dimmed lock screen again.
// Nothing here touches panel power, panel brightness or refresh rate. Honest limits: a static wallpaper under a dimmer
// is NOT pixel-shifted (only the lock-screen group moves, the top bar does not), and a translucent layer does not let
// mutter cull what is underneath, so CPU/GPU idle depends on the lock screen + extensions being idle (U; each minute the
// tick logs the shell's CPU ms so the first live session measures it). Only the POWER paths (accelerator / captured /
// gsd-follow-up Toggle) may start AOD; the D-Bus Blank() (book cover closed) is always pure black and also drops a
// running AOD to pure black. Kill switch: /usr/local/etc/no-screen-blank-aod (no toggle, no AOD).
// Tunables (files, read at blank time): screen-blank-aod-minutes (default 10, 0 = no timeout),
// screen-blank-aod-dim (percent black over the lock screen, 50..99, default 85; 99 ~ near-black).
//
// v4.1 (2026-10-16, AOD tile UX): the tile only ARMS AOD (power key shows it); nothing else changed in the power logic.
// The shell theme is stock Adwaita-dark (user-theme name ''), whose checked tile = system accent; auto-accent-colour
// had set accent 'slate' (#6f8396), so ON (111,131,150) vs OFF (72,72,75) were two grey pills with the same white
// text (Liquid Glass background mode additionally re-alphas every QS button to 0.8). Fix here: (1) `checked` is re-read
// from the flag file every time the quick-settings menu opens (single source of truth); (2) short subtitle "On"/"Off"
// as a text cue that does not depend on theme/accent; (3) a brief OSD on tap ("AOD on · press power" / "AOD off")
// because tapping deliberately does not blank; (4) ~0.6 s after each tap the tile's real state (checked,
// pseudo-classes, inline style, rendered background) is logged. Opt-out of (2)+(3): /usr/local/etc/screen-blank-aod-quiet.
//
// D-Bus (session bus, on gnome-shell's own connection, dest org.gnome.Shell):
//   /org/fedoratab/ScreenBlank  org.fedoratab.ScreenBlank.{Blank,Unblank,Toggle -> b}, property Blanked
// Callers: fake_sessionmanager.py (power button), fake_logind.py (book cover).

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import {QuickToggle, SystemIndicator} from 'resource:///org/gnome/shell/ui/quickSettings.js';
import {SleepFlow, classicMode} from './sleepflow.js';

let coverClosed = false;
// Every overlay ever created, so a rebuilt extension (GNOME disables/enables us on lock-mode change) can remove
// one left behind by a destroyed instance. 2026-11-05: orphan overlay = permanent black screen.
const liveOverlays = new Set();
const OVERLAY_NAME = 'fedoraTabScreenBlank';
const READ_ERROR_RELEASE_POLLS = 40;   // ~10 s of unreadable sensors while closed -> stop holding the screen black

function sweepOverlays(keep = null) {
    for (const o of [...liveOverlays]) {
        if (o.actor === keep)
            continue;
        liveOverlays.delete(o);
        try {
            if (o.grab)
                Main.popModal(o.grab);
        } catch (e) {
            console.warn(`screen-blank: sweep popModal: ${e.message}`);
        }
        try {
            o.actor.destroy();
        } catch (e) { /* already gone */ }
        console.warn('screen-blank: swept an orphaned black overlay');
    }
    try {
        for (const c of Main.layoutManager.uiGroup.get_children()) {
            if (c !== keep && c.name === OVERLAY_NAME) {
                c.destroy();
                console.warn('screen-blank: destroyed an untracked black overlay');
            }
        }
    } catch (e) {
        console.warn(`screen-blank: sweep children: ${e.message}`);
    }
}
const COVER_STATE = '/sys/class/sec/hall_logical/hall_logical_detect';
const KEYBOARD_STATE = '/sys/class/sec/sec_keypad/keyboard_connected';
// fixbatch-20261120: the Slim cover detaches its pogo pins both when folded shut AND when pulled off by hand; the
// kernel signals are identical (probe, 2 runs). The ambient light sensor is what differs: a closing cover drives it
// to ~0 within 0.5 s, a hand pull never does. Opt-out (old behaviour, any detach locks):
//   touch /usr/local/etc/no-cover-light-check
const LIGHT_STATE = '/sys/class/sensors/light_sensor/lux';
const LIGHT_KILL = '/usr/local/etc/no-cover-light-check';
const LIGHT_DARK_BASE = 60;        // baseline below this: a dark room, cannot tell -> treat detach as closed (old behaviour)
const LIGHT_CLOSED_RATIO = 0.3;    // closed if lux falls below 30 % of the pre-detach baseline
// 2026-11-22: 1500 was too short - recorded close: keyboard detached ~2.5 s before lux reached 0 (cover still swinging)
const LIGHT_DECIDE_MS = 4000;      // no drop within this long after the detach -> it was pulled off by hand
function luxSummary(v) {
    if (!v.length)
        return 'none';
    return `n=${v.length} min=${Math.min(...v)} max=${Math.max(...v)}`;
}
// Pure decision function (unit tested outside GNOME): base = lux samples before the detach, after = samples since.
// Returns 'closed' | 'pulled' | 'wait'.
function detachVerdict(base, after, elapsedMs) {
    if (!base.length)
        return 'closed';                       // no history: fail safe = old behaviour
    const s = [...base].sort((a, b) => a - b);
    const baseline = s[Math.floor(s.length / 2)];
    if (baseline < LIGHT_DARK_BASE)
        return 'closed';
    if (after.length && Math.min(...after) < baseline * LIGHT_CLOSED_RATIO)
        return 'closed';
    return elapsedMs >= LIGHT_DECIDE_MS ? 'pulled' : 'wait';
}

const OBJECT_PATH = '/org/fedoratab/ScreenBlank';
const POWER_KEYCODE = 124;        // evdev KEY_POWER (116) + 8 (xkb offset): <POWR> = 124, keysym XF86PowerOff
const PRESS_DEBOUNCE_MS = 300;    // one physical press = one action (both paths share this)
const TOGGLE_SWALLOW_MS = 1000;   // window in which gsd's follow-up Shutdown -> Toggle() is consumed
const AOD_FLAG = '/usr/local/etc/screen-blank-aod';              // exists = AOD on (the quick toggle writes it)
const AOD_KILL = '/usr/local/etc/no-screen-blank-aod';           // exists = feature off completely
const AOD_MINUTES_FILE = '/usr/local/etc/screen-blank-aod-minutes';
const AOD_DIM_FILE = '/usr/local/etc/screen-blank-aod-dim';
const AOD_DEFAULT_MINUTES = 10;
const AOD_DEFAULT_DIM = 85;
const AOD_QUIET = '/usr/local/etc/screen-blank-aod-quiet';        // exists = no tile subtitle, no tap OSD
const AOD_STATE_LOG_DELAY_MS = 600;   // after Liquid Glass's idle restyle of the tapped button
const AOD_SHIFT_FILE = '/usr/local/etc/screen-blank-aod-shift';
const AOD_DEFAULT_SHIFT_PX = 4;                   // logical px, +-, per orbit step (2026-10-12: 16 was visibly off-centre)
const AOD_ORBIT = [0, 4, 8, 3, 7, 2, 6, 1, 5];   // 3x3 grid slots, stride 4 (coprime with 9): full cycle
// shift amount in px read from /usr/local/etc/screen-blank-aod-shift (0 = no pixel shift, max 32)
function aodShiftPx() {
    try {
        const [ok, bytes] = GLib.file_get_contents(AOD_SHIFT_FILE);
        if (ok) {
            const n = parseInt(new TextDecoder().decode(bytes).trim(), 10);
            if (Number.isFinite(n))
                return Math.max(0, Math.min(32, n));
        }
    } catch {
        // missing file: default
    }
    return AOD_DEFAULT_SHIFT_PX;
}
const IFACE_XML = `
<node>
  <interface name="org.fedoratab.ScreenBlank">
    <method name="Blank"/>
    <method name="Unblank"/>
    <method name="Toggle">
      <arg type="b" name="blanked" direction="out"/>
    </method>
    <method name="IdleSleep">
      <arg type="s" name="result" direction="out"/>
    </method>
    <property name="Dark" type="b" access="read"/>
    <property name="Blanked" type="b" access="read"/>
    <property name="CoverClosed" type="b" access="read"/>
  </interface>
</node>`;

function readIntFile(path, dflt, lo, hi) {
    try {
        if (!GLib.file_test(path, GLib.FileTest.EXISTS))
            return dflt;
        const [ok, bytes] = GLib.file_get_contents(path);
        if (!ok)
            return dflt;
        const v = parseInt(new TextDecoder().decode(bytes).trim(), 10);
        if (Number.isNaN(v))
            return dflt;
        return Math.min(hi, Math.max(lo, v));
    } catch (e) {
        return dflt;
    }
}

function aodAvailable() {
    return !GLib.file_test(AOD_KILL, GLib.FileTest.EXISTS);
}

function aodWanted() {
    return !coverClosed && aodAvailable() && GLib.file_test(AOD_FLAG, GLib.FileTest.EXISTS);
}

class ScreenBlanker {
    constructor(onCoverChanged = () => {}, savedCover = null) {
        coverClosed = savedCover?.closed ?? false;
        this._onCoverChanged = onCoverChanged;
        this._coverCandidate = null;
        this._coverSamples = 0;
        this._coverReadError = false;
        this._coverPollId = 0;
        this._keyboardArmed = savedCover?.armed ?? false;
        this._keyboardClosed = savedCover?.keyboardClosed ?? false;
        this._hallState = savedCover?.hall ?? 'OPEN';
        this._destroyed = false;
        this._coverBlank = false;
        this._readErrors = 0;
        this._actor = null;
        this._grab = null;
        this._cursorInhibited = false;
        this._lastPressMs = -1e9;
        this._swallowUntilMs = 0;
        this._pressIdleId = 0;
        this._origAllowKeybinding = null;
        this._wrappedAllowKeybinding = null;
        this._aod = null;           // {dim, minutes, tickId, startUs, slot, timedOut, ...} while AOD is shown
        sweepOverlays();    // leftovers of a previous instance (rebuild on lock/unlock)
        this._dbus = Gio.DBusExportedObject.wrapJSObject(IFACE_XML, this);
        this._dbus.export(Gio.DBus.session, OBJECT_PATH);

        // (1) let the gsd power binding through the shell filter in every action mode (popup menus, system modal)
        this._installAllowKeybindingHook();

        // (2) primary path: the power key as gsd accelerator (also on the lock screen)
        global.display.connectObject('accelerator-activated', (_display, action, _device, _timestamp) => {
            try {
                this._onAccelerator(action);
            } catch (e) {
                console.warn(`screen-blank: accelerator handler: ${e.message}`);
            }
        }, this);

        // (3) fallback: a power key press mutter did not consume as an accelerator and that still reaches the
        // stage (no grab active). Auto-repeat ignored; never fires while blanked (our grab sits above the stage).
        global.stage.connectObject('captured-event', (_stage, event) => {
            if (event.type() !== Clutter.EventType.KEY_PRESS ||
                event.get_key_symbol() !== Clutter.KEY_PowerOff ||
                (event.get_flags() & Clutter.EventFlags.FLAG_REPEATED) ||
                this._actor)
                return Clutter.EVENT_PROPAGATE;
            console.log(`screen-blank: power key via captured-event (mode=${Main.actionMode} ` +
                `locked=${Main.sessionMode.isLocked})`);
            this._onPowerPress('captured');
            return Clutter.EVENT_STOP;
        }, this);
        // 2026-11-21: normal-desktop flow (animated lock, fade, any-input wake, AOD on every path, 30 Hz while dark)
        this._flow = null;
        try {
            this._flow = new SleepFlow({
                isOverlay: () => this._actor !== null,
                coverClosed: () => coverClosed,
                aodWanted: () => aodWanted(),
                aodParams: () => ({
                    dim: readIntFile(AOD_DIM_FILE, AOD_DEFAULT_DIM, 50, 99),
                    minutes: readIntFile(AOD_MINUTES_FILE, AOD_DEFAULT_MINUTES, 0, 24 * 60),
                    shiftPx: aodShiftPx(),
                }),
                unblankOverlay: () => this.Unblank(),
                overlayBlank: aodOk => this._doBlank(aodOk),
                darkChanged: dark => this._dbus.emit_property_changed('Dark', GLib.Variant.new_boolean(dark)),
            });
        } catch (e) {
            console.warn(`screen-blank: sleep flow failed, classic behaviour: ${e.message}`);
            this._flow = null;
        }
        this._pollCover();
        this._coverPollId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 250, () => this._pollCover());
    }

    _newFlow() {
        return !!this._flow?.ready && !classicMode();
    }

    get Dark() {
        return this._flow ? this._flow.isDark() : this._actor !== null;
    }

    // idle-blank calls this at idle-delay. Classic: the old pure-black overlay.
    IdleSleep() {
        if (this._destroyed)
            return 'none';
        if (!this._newFlow()) {
            if (!this._actor && !coverClosed)
                this._doBlank(false);
            return this._actor ? 'blank' : 'none';
        }
        return this._flow.idleSleep();
    }

    // Slim EF-DX920 physically disconnects when folded shut; its Hall lid
    // signal stays OPEN (verified live). Arm disconnect locking only after a
    // connected keyboard has been seen. A deliberate power press permits
    // detached tablet use; reconnecting re-arms the next close.
    _pollCover() {
        if (this._destroyed)
            return GLib.SOURCE_REMOVE;
        try {
            const [ok, bytes] = GLib.file_get_contents(COVER_STATE);
            const state = ok ? new TextDecoder().decode(bytes).trim() : '';
            const [keyOk, keyBytes] = GLib.file_get_contents(KEYBOARD_STATE);
            const key = keyOk ? new TextDecoder().decode(keyBytes).trim() : '';
            if (!['OPEN', 'CLOSE', 'BACK'].includes(state) || !['0', '1'].includes(key))
                throw new Error(`invalid keyboard cover state: ${state}/${key}`);
            this._coverReadError = false;
            this._readErrors = 0;
            // light history for detach classification (fail-safe: unreadable -> no samples -> 'closed')
            let lux = NaN;
            try {
                const [lok, lbytes] = GLib.file_get_contents(LIGHT_STATE);
                if (lok) lux = parseFloat(new TextDecoder().decode(lbytes).trim().split(/[ ,]/)[0]);
            } catch (_e) { /* ignore */ }
            const nowMs = GLib.get_monotonic_time() / 1000;
            this._luxRing = this._luxRing || [];
            if (Number.isFinite(lux)) {
                this._luxRing.push([nowMs, lux]);
                if (this._luxRing.length > 24) this._luxRing.shift();   // 6 s at 250 ms (covers LIGHT_DECIDE_MS)
            }
            if (this._pendingDetach) {
                const p = this._pendingDetach;
                const after = this._luxRing.filter(([t]) => t >= p.t0 - 500).map(([, v]) => v);
                const verdict = detachVerdict(p.base, after, nowMs - p.t0);
                if (verdict !== 'wait') {
                    this._pendingDetach = null;
                    if (verdict === 'closed') {
                        console.log(`screen-blank: detach + light drop -> cover closed (base ${luxSummary(p.base)} after ${luxSummary(after)})`);
                        this._keyboardClosed = true;
                        this._setCoverClosed(true);
                    } else {
                        console.log(`screen-blank: detach without light drop -> keyboard pulled off by hand, not locking (base ${luxSummary(p.base)} after ${luxSummary(after)})`);
                        this._keyboardArmed = false;
                    }
                }
            }
            const candidate = `${state}/${key}`;
            if (candidate !== this._coverCandidate) {
                this._coverCandidate = candidate;
                this._coverSamples = 1;
            } else {
                this._coverSamples = Math.min(2, this._coverSamples + 1);
            }
            if (this._coverSamples >= 2) {
                this._hallState = state;
                if (key === '1') {
                    this._keyboardArmed = true;
                    this._keyboardClosed = false;
                    this._pendingDetach = null;
                } else if (this._keyboardArmed && !this._keyboardClosed && !this._pendingDetach) {
                    if (GLib.file_test(LIGHT_KILL, GLib.FileTest.EXISTS)) {
                        this._keyboardClosed = true;
                    } else {
                        // baseline = older samples (the last 2 polls are already after the detach)
                        const ring = this._luxRing || [];
                        const base = ring.slice(0, Math.max(0, ring.length - 2)).map(([, v]) => v);
                        this._pendingDetach = {t0: GLib.get_monotonic_time() / 1000 - 500, base};
                    }
                }
                this._setCoverClosed(state === 'CLOSE' || this._keyboardClosed);
                // GNOME rebases extensions when entering/leaving lock mode.
                // Recreate the overlay after re-enable without losing the latch.
                if (coverClosed && !this._actor)
                    this.Blank();
                // watchdog: cover open but a cover-initiated overlay is still up -> never stay black
                if (!coverClosed && this._coverBlank && this._actor) {
                    console.warn('screen-blank: watchdog: cover open but overlay still up, unblanking');
                    this.Unblank();
                }
            }
        } catch (e) {
            this._coverCandidate = null;
            this._coverSamples = 0;
            if (!this._coverReadError)
                console.warn(`screen-blank: keyboard cover read: ${e.message}`);
            this._coverReadError = true;
            // unreadable sensors must not hold the screen black forever (stays locked, only the overlay goes)
            if (++this._readErrors >= READ_ERROR_RELEASE_POLLS && coverClosed) {
                console.warn('screen-blank: sensors unreadable too long, releasing cover latch');
                this._keyboardArmed = false;
                this._keyboardClosed = false;
                this._setCoverClosed(false);
            }
        }
        return GLib.SOURCE_CONTINUE;
    }

    _releaseDetachedCover() {
        if (!coverClosed || !this._keyboardClosed || this._hallState === 'CLOSE')
            return false;
        this._keyboardArmed = false;
        this._keyboardClosed = false;
        this._setCoverClosed(false);
        return true;
    }

    _setCoverClosed(closed) {
        if (this._destroyed || coverClosed === closed)
            return;
        coverClosed = closed;
        this._dbus.emit_property_changed('CoverClosed', GLib.Variant.new_boolean(closed));
        console.log(`screen-blank: keyboard cover ${closed ? 'closed' : 'opened'}; saved AOD=${GLib.file_test(AOD_FLAG, GLib.FileTest.EXISTS)}`);
        this._onCoverChanged();
        if (this._destroyed)
            return;
        if (closed) {
            this._lockIfArmed();
            // lock() switches session mode -> GNOME may have destroyed us (and built a successor that blanks itself)
            if (this._destroyed)
                return;
            this._coverBlank = true;
            this.Blank();
            this._flow?.coverClosed();
        } else {
            this.Unblank();
        }
    }

    get CoverClosed() {
        return coverClosed;
    }

    _nowMs() {
        return GLib.get_monotonic_time() / 1000;
    }

    _powerAction() {
        try {
            return global.display.get_keybinding_action(POWER_KEYCODE, 0);
        } catch (e) {
            console.warn(`screen-blank: get_keybinding_action: ${e.message}`);
            return Meta.KeyBindingAction.NONE;
        }
    }

    // Wrap the (public) WindowManager.allowKeybinding: gsd's GrabAccelerators ends in
    // Main.wm.allowKeybinding(external-grab-N, modeFlags) right after display.grab_accelerator(), so at that moment
    // get_keybinding_action(124, 0) is that very action. Widen only that binding.
    _installAllowKeybindingHook() {
        const wm = Main.wm;
        if (!wm || typeof wm.allowKeybinding !== 'function')
            return;
        const orig = wm.allowKeybinding;
        const self = this;
        const wrapped = function (name, modes) {
            let widened = modes;
            try {
                const powerAction = self._powerAction();
                if (powerAction !== Meta.KeyBindingAction.NONE &&
                    name === Meta.external_binding_name_for_action(powerAction)) {
                    widened = Shell.ActionMode.ALL;
                    console.log(`screen-blank: power binding ${name} modes 0x${modes.toString(16)} -> ALL`);
                }
            } catch (e) {
                console.warn(`screen-blank: allowKeybinding hook: ${e.message}`);
            }
            return orig.call(this, name, widened);
        };
        this._origAllowKeybinding = orig;
        this._wrappedAllowKeybinding = wrapped;
        wm.allowKeybinding = wrapped;

        // gsd normally grabbed the key before this extension was enabled: widen the existing binding now
        const powerAction = this._powerAction();
        console.log(`screen-blank: v4 enabled (v3 power logic), power action at enable = ${powerAction}, ` +
            `aod=${aodWanted()} available=${aodAvailable()}`);
        if (powerAction !== Meta.KeyBindingAction.NONE)
            wm.allowKeybinding(Meta.external_binding_name_for_action(powerAction), Shell.ActionMode.ALL);
    }

    _removeAllowKeybindingHook() {
        if (this._wrappedAllowKeybinding && Main.wm.allowKeybinding === this._wrappedAllowKeybinding)
            delete Main.wm.allowKeybinding;     // back to the prototype method
        this._origAllowKeybinding = null;
        this._wrappedAllowKeybinding = null;
    }

    _onAccelerator(action) {
        const powerAction = this._powerAction();
        const isPower = powerAction !== Meta.KeyBindingAction.NONE && action === powerAction;
        // log only power presses (2026-10-12: logging every accelerator flooded the log, ~25 lines/s in bursts)
        if (!isPower)
            return;
        console.log(`screen-blank: accelerator action=${action} powerAction=${powerAction} isPower=${isPower} ` +
            `mode=${Main.actionMode} locked=${Main.sessionMode.isLocked} blanked=${this.Blanked}`);
        this._onPowerPress('accelerator');
    }

    // One physical power press. 'accelerator': toggle (blank <-> un-blank); 'captured': blank only.
    _onPowerPress(source) {
        const now = this._nowMs();
        const accelerator = source === 'accelerator';
        if (this._releaseDetachedCover()) {
            this._lastPressMs = now;
            if (accelerator)
                this._swallowUntilMs = now + TOGGLE_SWALLOW_MS;
            return;
        }
        if (now - this._lastPressMs < PRESS_DEBOUNCE_MS) {
            console.log(`screen-blank: power press via ${source} ignored (debounce ${Math.round(now - this._lastPressMs)} ms)`);
            if (accelerator)
                this._swallowUntilMs = now + TOGGLE_SWALLOW_MS;   // gsd's follow-up Toggle is ignored too
            return;
        }
        this._lastPressMs = now;
        if (this._pressIdleId === 0) {
            this._pressIdleId = GLib.idle_add(GLib.PRIORITY_DEFAULT, () => {
                this._pressIdleId = 0;
                try {
                    if (this._newFlow())
                        this._flow.powerPress();
                    else if (accelerator && this._actor)
                        this.Unblank();
                    else if (!this._actor)
                        this._doBlank(true);
                } catch (e) {
                    console.warn(`screen-blank: power press (${source}): ${e.message}`);
                }
                return GLib.SOURCE_REMOVE;
            });
        }
        // armed only after the action is scheduled (a throw above must not eat gsd's Toggle)
        if (accelerator)
            this._swallowUntilMs = now + TOGGLE_SWALLOW_MS;
    }

    // 2026-09-27 (user request): blank = lock first (only when the runner armed a real lock: fake_gdm up + root
    // password set -> /run/fedora-lock-ready), so un-blanking (power again / cover open) shows the lock screen.
    _lockConfirmed() {
        return !!Main.screenShield?.locked && !!Main.sessionMode.isLocked;
    }

    _lockIfArmed() {
        if (this._lockConfirmed())
            return true;
        if (!Main.screenShield ||
            !GLib.file_test('/run/fedora-lock-ready', GLib.FileTest.EXISTS))
            return false;
        try {
            // GNOME50.5 lock(false) activates the dialog and sets locked
            // synchronously. An extension exception can interrupt it BEFORE
            // _setLocked: a ready-file alone is never proof of a successful lock.
            Main.screenShield.lock(false);
        } catch (e) {
            console.warn(`screen-blank: lock: ${e.message}`);
        }
        return this._lockConfirmed();
    }

    get Blanked() {
        return this._actor !== null;
    }

    // D-Bus Blank (book cover closed): always pure black; also drops a running AOD to pure black.
    Blank() {
        if (this._destroyed)
            return;
        if (this._actor) {
            this._aodStop('cover/D-Bus Blank');
            return;
        }
        this._doBlank(false);
    }

    // aodOk: the caller is a power path and may show the dimmed lock screen (AOD) when the toggle is on.
    _doBlank(aodOk) {
        if (this._destroyed || this._actor)
            return;

        const lockArmed = GLib.file_test('/run/fedora-lock-ready', GLib.FileTest.EXISTS);
        const locked = this._lockIfArmed();
        if (this._destroyed)
            return;   // the lock rebuilt the extension; the successor owns the overlay
        if (lockArmed && !locked) {
            console.warn('screen-blank: lock not confirmed; blank cancelled (desktop stays visible)');
            return;
        }

        this._actor = new St.Widget({
            name: 'fedoraTabScreenBlank',
            style: 'background-color: black;',
            reactive: true,
            can_focus: true,
        });
        this._actor.add_constraint(new Clutter.BindConstraint({
            source: global.stage,
            coordinate: Clutter.BindCoordinate.ALL,
        }));
        const uiGroup = Main.layoutManager.uiGroup;
        uiGroup.add_child(this._actor);
        uiGroup.set_child_above_sibling(this._actor, null);
        // anything the shell adds later (OSD, dialogs) must stay underneath
        const raise = () => {
            if (this._actor)
                uiGroup.set_child_above_sibling(this._actor, null);
        };
        uiGroup.connectObject('child-added', raise, this);
        // lock -> session mode 'unlock-dialog' restacks the shell UI; stay on top of the lock screen too
        Main.sessionMode.connectObject('updated', raise, this);

        // a dialog (Wi-Fi secret, polkit, ...) would be invisible under us and takes a SYSTEM_MODAL grab in which
        // the power key is filtered -> never leave the user stuck: un-blank when one opens
        Main.layoutManager.modalDialogGroup.connectObject('child-added', () => this.Unblank(), this);
        // 2026-11-21: any key or touch wakes (Unblank is a no-op while the cover is closed; classic AOD taps poke)
        this._actor.connect('key-press-event', () => {
            this.Unblank();
            return Clutter.EVENT_STOP;
        });
        this._actor.connect('button-press-event', () => {
            if (this._aod)
                return Clutter.EVENT_PROPAGATE;     // classic AOD: the poke handler decides
            this.Unblank();
            return Clutter.EVENT_STOP;
        });
        this._actor.connect('touch-event', (_a, ev) => {
            if (this._aod)
                return Clutter.EVENT_PROPAGATE;
            if (ev.type() === Clutter.EventType.TOUCH_BEGIN)
                this.Unblank();
            return Clutter.EVENT_STOP;
        });

        const actionMode = GLib.file_test('/usr/local/etc/screen-blank-normal-mode', GLib.FileTest.EXISTS)
            ? Shell.ActionMode.NORMAL : Shell.ActionMode.LOGIN_SCREEN;
        this._grab = Main.pushModal(this._actor, {actionMode});
        liveOverlays.add({actor: this._actor, grab: this._grab});

        const tracker = global.backend.get_cursor_tracker();
        tracker.inhibit_cursor_visibility();
        this._cursorInhibited = true;

        this._notify();
        this._flow?._syncDark();
        console.log('screen-blank: blanked');
        // dim only a real lock screen: without an armed lock the layer would dim the open desktop -> pure black instead
        if (aodOk && aodWanted() && !locked)
            console.log('screen-blank: AOD wanted but lock not armed (/run/fedora-lock-ready missing) -> pure black');
        if (aodOk && aodWanted() && locked) {
            try {
                this._aodStart();
            } catch (e) {
                console.warn(`screen-blank: AOD start failed (pure black stays): ${e.message}`);
                this._aodStop('start failed');
            }
        }
    }

    // ---- AOD (v4): dimmed lock screen ------------------------------------------------------------------------
    _cpuMs() {
        try {
            const [ok, bytes] = GLib.file_get_contents('/proc/self/stat');
            if (!ok)
                return -1;
            const txt = new TextDecoder().decode(bytes);
            const f = txt.slice(txt.lastIndexOf(')') + 1).trim().split(/\s+/);
            return (parseInt(f[11], 10) + parseInt(f[12], 10)) * 10;   // utime+stime ticks (100 Hz) -> ms
        } catch (e) {
            return -1;
        }
    }

    _aodStart() {
        if (coverClosed || !this._actor || this._aod)
            return;
        const dim = readIntFile(AOD_DIM_FILE, AOD_DEFAULT_DIM, 50, 99);
        const minutes = readIntFile(AOD_MINUTES_FILE, AOD_DEFAULT_MINUTES, 0, 24 * 60);
        this._actor.set_style(`background-color: rgba(0,0,0,${(dim / 100).toFixed(2)});`);
        this._aod = {
            dim, minutes, tickId: 0,
            startUs: GLib.get_monotonic_time(),
            slot: Math.floor(Math.random() * AOD_ORBIT.length),
            timedOut: false, ticks: 0, lastCpu: this._cpuMs(), lastCpuUs: GLib.get_monotonic_time(),
            shifted: null,
        };
        // a tap on the layer shows the dimmed lock screen again after the timeout (and restarts it)
        this._aod.pokeIds = [
            this._actor.connect('button-press-event', () => this._aodPoke()),
            this._actor.connect('touch-event', (_a, ev) => {
                if (ev.type() === Clutter.EventType.TOUCH_BEGIN)
                    this._aodPoke();
                return Clutter.EVENT_PROPAGATE;
            }),
        ];
        console.log(`screen-blank: AOD start (dimmed lock screen) dim=${dim}% timeout=${minutes} min ` +
            `locked=${Main.sessionMode.isLocked}`);
        this._aodTick();
    }

    _aodPoke() {
        const aod = this._aod;
        if (!aod || !aod.timedOut || !this._actor)
            return Clutter.EVENT_PROPAGATE;
        aod.timedOut = false;
        aod.startUs = GLib.get_monotonic_time();
        this._actor.set_style(`background-color: rgba(0,0,0,${(aod.dim / 100).toFixed(2)});`);
        console.log('screen-blank: AOD poke (dimmed lock screen again)');
        this._aodTick();
        return Clutter.EVENT_PROPAGATE;
    }

    _aodShift(gx, gy) {
        const g = Main.layoutManager.screenShieldGroup;
        if (!g)
            return;
        const px = aodShiftPx();
        g.translation_x = gx * px;
        g.translation_y = gy * px;
        this._aod.shifted = g;
    }

    // one update per minute: next orbit slot, CPU log, timeout check (no timer is left after the timeout)
    _aodTick() {
        const aod = this._aod;
        if (!aod || !this._actor)
            return GLib.SOURCE_REMOVE;
        if (aod.tickId) {
            GLib.source_remove(aod.tickId);
            aod.tickId = 0;
        }
        if (aod.minutes > 0 &&
            GLib.get_monotonic_time() - aod.startUs >= aod.minutes * 60 * 1e6) {
            aod.timedOut = true;
            this._actor.set_style('background-color: black;');
            this._aodShift(0, 0);
            console.log(`screen-blank: AOD timeout after ${aod.minutes} min -> pure black (tap to show)`);
            return GLib.SOURCE_REMOVE;     // no timer left running
        }
        aod.slot = (aod.slot + 4) % AOD_ORBIT.length;
        const idx = AOD_ORBIT[aod.slot];
        this._aodShift((idx % 3) - 1, Math.floor(idx / 3) - 1);
        // measurement for the first live session: shell CPU ms since the previous tick
        const cpu = this._cpuMs(), nowUs = GLib.get_monotonic_time();
        if (aod.ticks < 20 && cpu >= 0 && aod.lastCpu >= 0) {
            console.log(`screen-blank: AOD tick ${aod.ticks} shell cpu ${cpu - aod.lastCpu} ms over ` +
                `${Math.round((nowUs - aod.lastCpuUs) / 1e6)} s shift=${(idx % 3) - 1},${Math.floor(idx / 3) - 1}`);
        }
        aod.ticks++;
        aod.lastCpu = cpu;
        aod.lastCpuUs = nowUs;
        const wait = 60 - GLib.DateTime.new_now_local().get_second();   // 1..60 s to the next minute
        aod.tickId = GLib.timeout_add_seconds(GLib.PRIORITY_LOW, wait, () => {
            if (this._aod)
                this._aod.tickId = 0;
            try {
                this._aodTick();
            } catch (e) {
                console.warn(`screen-blank: AOD tick: ${e.message}`);
            }
            return GLib.SOURCE_REMOVE;
        });
        return GLib.SOURCE_REMOVE;
    }

    _aodStop(why) {
        const aod = this._aod;
        if (!aod)
            return;
        this._aod = null;
        if (aod.tickId)
            GLib.source_remove(aod.tickId);
        try {
            for (const id of aod.pokeIds ?? [])
                this._actor?.disconnect(id);
            if (aod.shifted) {
                aod.shifted.translation_x = 0;
                aod.shifted.translation_y = 0;
            }
            this._actor?.set_style('background-color: black;');   // cover path: pure black again
        } catch (e) {
            console.warn(`screen-blank: AOD stop: ${e.message}`);
        }
        console.log(`screen-blank: AOD stop (${why})`);
    }

    Unblank(fromDestroy = false) {
        if (coverClosed)
            return;
        if (!this._actor)
            return;

        this._aodStop('unblank');
        Main.layoutManager.uiGroup.disconnectObject(this);
        Main.layoutManager.modalDialogGroup.disconnectObject(this);
        Main.sessionMode.disconnectObject(this);
        if (this._cursorInhibited) {
            global.backend.get_cursor_tracker().uninhibit_cursor_visibility();
            this._cursorInhibited = false;
        }
        const grab = this._grab;
        this._grab = null;
        try {
            if (grab)
                Main.popModal(grab);
        } catch (e) {
            console.warn(`screen-blank: popModal: ${e.message}`);
        }
        for (const o of [...liveOverlays])
            if (o.actor === this._actor)
                liveOverlays.delete(o);
        this._actor.destroy();
        this._actor = null;
        this._coverBlank = false;

        this._notify();
        console.log('screen-blank: unblanked');
        if (!fromDestroy && this._newFlow())
            this._flow.wakeIfDark();     // cover opened / power / dialog: show the lock screen, not a lightbox
        this._flow?._syncDark();
    }

    Toggle() {
        if (this._swallowUntilMs > 0) {
            const until = this._swallowUntilMs;
            this._swallowUntilMs = 0;
            if (this._nowMs() <= until) {
                console.log('screen-blank: Toggle consumed (power accelerator already handled)');
                return this.Blanked;
            }
        }
        if (this._releaseDetachedCover())
            return this.Blanked;
        if (this._newFlow()) {
            this._flow.powerPress();
            return this.Blanked;
        }
        if (this._actor)
            this.Unblank();
        else
            this._doBlank(true);
        return this.Blanked;
    }

    _notify() {
        this._dbus.emit_property_changed('Blanked', GLib.Variant.new_boolean(this.Blanked));
    }

    destroy() {
        if (this._coverPollId) {
            GLib.source_remove(this._coverPollId);
            this._coverPollId = 0;
        }
        this._destroyed = true;
        coverClosed = false;
        global.stage.disconnectObject(this);
        global.display.disconnectObject(this);
        this._removeAllowKeybindingHook();
        if (this._pressIdleId) {
            GLib.source_remove(this._pressIdleId);
            this._pressIdleId = 0;
        }
        try {
            this._flow?.destroy();
        } catch (e) {
            console.warn(`screen-blank: flow destroy: ${e.message}`);
        }
        this._flow = null;
        this.Unblank(true);
        sweepOverlays();
        this._dbus.unexport();
    }
}

function aodQuiet() {
    return GLib.file_test(AOD_QUIET, GLib.FileTest.EXISTS);
}

// Quick-settings toggle "AOD": checked = flag file exists (the file is the single source of truth; the power logic
// only reads the file). Tapping only arms/disarms AOD; it never blanks (AOD appears on the next power-key press).
const AodToggle = GObject.registerClass({GTypeName: 'FedoraCoverAodToggleSlimV6'},
class AodToggle extends QuickToggle {
    _init() {
        super._init({
            title: 'AOD',
            iconName: 'display-brightness-symbolic',
            toggleMode: true,
        });
        this._stateLogId = 0;
        this.syncFromFlag('init');
        this.connectObject('clicked', () => this._onClicked(), this);
        this.connect('destroy', () => {
            if (this._stateLogId) {
                GLib.source_remove(this._stateLogId);
                this._stateLogId = 0;
            }
        });
    }

    // checked := flag file. Called at construction and every time the quick-settings menu opens.
    syncFromFlag(why) {
        const want = aodWanted();
        this.reactive = !coverClosed;
        this.can_focus = !coverClosed;
        if (this.checked !== want) {
            if (why !== 'init')
                console.log(`screen-blank: AOD tile re-sync (${why}): checked ${this.checked} -> ${want} (flag file)`);
            this.checked = want;
        }
        this._syncSubtitle();
    }

    _syncSubtitle() {
        // null hides the subtitle label (QuickToggle binds visible to subtitle !== null)
        this.subtitle = null;  // plain button: label "AOD" only, checked = on
    }

    _onClicked() {
        if (coverClosed) {
            this.syncFromFlag('cover closed');
            return;
        }
        // St.Button in toggle mode flips `checked` BEFORE emitting 'clicked' (log 2026-10-16: tile built checked=true,
        // first tap logged OFF), so `checked` here is the state the user asked for.
        const asked = this.checked;
        try {
            if (asked)
                GLib.file_set_contents(AOD_FLAG, '1\n');
            else if (GLib.file_test(AOD_FLAG, GLib.FileTest.EXISTS))
                Gio.File.new_for_path(AOD_FLAG).delete(null);
        } catch (e) {
            // Phase 3: /usr/local/etc is root-owned for a non-root shell; the named action does the same write.
            // Synchronous on purpose: aodWanted() below must see the new state. A tap is rare and the action is ~40 ms.
            try {
                Gio.Subprocess.new(['/usr/local/bin/tablet-do', 'aod-flag', asked ? 'on' : 'off'],
                    Gio.SubprocessFlags.NONE).wait_check(null);
            } catch (e2) {
                console.warn(`screen-blank: AOD toggle write failed: ${e.message}; tablet-do aod-flag: ${e2.message}`);
            }
        }
        // show what is really in effect (write failure, kill switch created mid-session)
        const effective = aodWanted();
        if (this.checked !== effective)
            this.checked = effective;
        this._syncSubtitle();
        console.log(`screen-blank: AOD toggle -> ${effective ? 'ON' : 'OFF'} (asked ${asked ? 'ON' : 'OFF'}, ` +
            `flag=${GLib.file_test(AOD_FLAG, GLib.FileTest.EXISTS)} available=${aodAvailable()})`);
        this._scheduleStateLog();
    }

    // brief OSD: the tap only arms AOD, so say what happens next
    _feedback(on) {
        if (aodQuiet())
            return;
        try {
            Main.osdWindowManager?.showAll(Gio.ThemedIcon.new('display-brightness-symbolic'),
                on ? 'AOD on' : 'AOD off', null);
        } catch (e) {
            console.warn(`screen-blank: AOD OSD: ${e.message}`);
        }
    }

    // log the tile's real rendered state once other extensions (Liquid Glass re-alphas QS buttons from an idle) ran
    _scheduleStateLog() {
        if (this._stateLogId)
            GLib.source_remove(this._stateLogId);
        this._stateLogId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, AOD_STATE_LOG_DELAY_MS, () => {
            this._stateLogId = 0;
            this._logState('after tap');
            return GLib.SOURCE_REMOVE;
        });
    }

    _logState(why) {
        try {
            let bg = 'n/a (not mapped)';
            if (this.mapped) {
                const c = this.get_theme_node().get_background_color();
                bg = `rgba(${c.red},${c.green},${c.blue},${(c.alpha / 255).toFixed(2)})`;
            }
            console.log(`screen-blank: AOD tile state (${why}): checked=${this.checked} ` +
                `pseudo='${this.get_style_pseudo_class() ?? ''}' inline='${this.get_style() ?? ''}' bg=${bg} ` +
                `subtitle=${this.subtitle === null ? 'none' : `'${this.subtitle}'`} flag=${aodWanted()}`);
        } catch (e) {
            console.warn(`screen-blank: AOD tile state log: ${e.message}`);
        }
    }
});

const AodIndicator = GObject.registerClass({GTypeName: 'FedoraCoverAodIndicatorSlimV6'},
class AodIndicator extends SystemIndicator {
    _init() {
        super._init();
        this._toggle = new AodToggle();
        this.quickSettingsItems.push(this._toggle);
        this._icon = this._addIndicator();
        this._icon.icon_name = 'display-brightness-symbolic';
        this._toggle.bind_property('checked', this._icon, 'visible', GObject.BindingFlags.SYNC_CREATE);
        // re-read the flag file every time the quick-settings menu opens
        try {
            Main.panel.statusArea.quickSettings.menu.connectObject('open-state-changed', (_menu, isOpen) => {
                if (isOpen)
                    this._toggle.syncFromFlag('menu open');
            }, this);
        } catch (e) {
            console.warn(`screen-blank: AOD menu re-sync hook: ${e.message}`);
        }
    }

    destroy() {
        try {
            Main.panel.statusArea.quickSettings.menu.disconnectObject(this);
        } catch (_e) { /* menu already gone */ }
        this.quickSettingsItems.forEach(item => item.destroy());
        super.destroy();
    }
});

export default class ScreenBlankExtension extends Extension {
    enable() {
        this._blanker = new ScreenBlanker(() => this._aodIndicator?._toggle.syncFromFlag('cover change'), this._coverSnapshot);
        this._aodIndicator = null;
        if (aodAvailable()) {
            try {
                this._aodIndicator = new AodIndicator();
                Main.panel.statusArea.quickSettings.addExternalIndicator(this._aodIndicator);
            } catch (e) {
                console.warn(`screen-blank: AOD toggle not added: ${e.message}`);
                try {
                    this._aodIndicator?.destroy();
                } catch (_e) { /* ignore */ }
                this._aodIndicator = null;
            }
        }
    }

    disable() {
        if (this._blanker) {
            this._coverSnapshot = {
                closed: this._blanker.CoverClosed,
                armed: this._blanker._keyboardArmed,
                keyboardClosed: this._blanker._keyboardClosed,
                hall: this._blanker._hallState,
            };
        }
        try {
            this._aodIndicator?.destroy();
        } catch (e) {
            console.warn(`screen-blank: AOD toggle destroy: ${e.message}`);
        }
        this._aodIndicator = null;
        this._blanker?.destroy();
        this._blanker = null;
    }
}
