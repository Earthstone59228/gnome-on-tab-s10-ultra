// sleepflow.js (2026-11-21, "normal desktop" pass) — power key, idle timeout and Super+L share GNOME's own
// lock flow: animated lock (lock screen slides down) -> fade to black (ScreenShield short lightbox) -> any input
// (touch, key, pointer, power) lifts it back to the lock screen. Idle timeout = stock GNOME idle: the desktop dims
// over 10 s (own lightbox, any input cancels), then the animated lock runs (locked when /run/fedora-lock-ready).
// Animated locks (power, Super+L, idle) use the blur lock animation below instead of GNOME's slide-down.
// A lit lock screen left alone for 30 s fades to black again.
// AOD (quick-settings tile on): every one of those fades stops at the AOD dim instead of black, the lock-screen
// background zooms in slightly (clock untouched), pixel shift each minute, after N minutes -> black.
// While the screen is dark (black or AOD) the panel runs at 30 Hz (refresh.js, moved here from idle-blank).
// Panel power is never touched (pogo/LCD_OFF crash loop, see extension.js header).
// The book cover keeps its own instant pure-black overlay (extension.js), above all of this.
// Opt-out to the pre-2026-11-21 behaviour: touch /usr/local/etc/screen-blank-classic (read at each use).
// Tunables: /usr/local/etc/screen-blank-lockscreen-idle (seconds, default 30, 0 = off; read at enable),
//           /usr/local/etc/screen-blank-aod-zoom (percent, default 6, 0 = no zoom), plus the existing aod-dim/-minutes/-shift.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Shell from 'gi://Shell';
import St from 'gi://St';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as GnomeSession from 'resource:///org/gnome/shell/misc/gnomeSession.js';
import * as Lightbox from 'resource:///org/gnome/shell/ui/lightbox.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';

import {BlankRefresh} from './refresh.js';
import {powerDecision, clampInt} from './decide.js';

const CLASSIC_FLAG = '/usr/local/etc/screen-blank-classic';
const LOCK_READY = '/run/fedora-lock-ready';
const AOD_ZOOM_FILE = '/usr/local/etc/screen-blank-aod-zoom';
const POWER_FADE_MS = 300;          // = ScreenShield MANUAL_FADE_TIME
const LOCKSCREEN_FADE_MS = 1000;
const RECENT_WAKE_US = 500 * 1000;
// 2026-11-22: the power key's own RELEASE resets the idle monitor and fired the shield's user-active watch, waking
// the screen right after the power fade (recorded: idle resets only at the pmic key IRQs, no touch). Input inside this
// window after a power press re-arms the watch instead of waking; a real second power press still wakes explicitly.
const POWER_WAKE_GUARD_US = 1500 * 1000;
const WAKE_GATE_MS = 1500;          // max wait for the 30 Hz -> normal restore before lifting the black
// Blur lock animation (2026-11-21 b): blur the screen in, crossfade to the lock screen under the same blur, unblur.
// Liquid Glass supplies the temporary blur over the sharp lock wallpaper.
// Opt-out (stock slide-down): touch /usr/local/etc/screen-blank-no-blur-lock
const BLUR_LOCK_KILL = '/usr/local/etc/screen-blank-no-blur-lock';
// 2026-11-21: weighted toward the screen being left (lock: desktop, unlock: lock screen): long blur-in on the
// source, crossfade eased IN (stays on the source longer), short unblur on the destination. Total 1.3 s.
const BLUR_IN_MS = 570;
const BLUR_CROSS_MS = 460;
const BLUR_OUT_MS = 270;
const BLUR_LOCK_NAME = 'fedoraTabLockBlur';
// The source screen is a frozen snapshot taken just BEFORE the session-mode switch: the switch rebuilds the
// top-bar extensions (stock black panel for a frame). Under the snapshot that is never seen.
const SNAP_NAME = 'fedoraTabLockSnap';
const SNAP_TIMEOUT_MS = 700;
Gio._promisify(Shell.Screenshot.prototype, 'screenshot_stage_to_content');
// Idle: our own dim (not the shield's long lightbox, which would show the lock screen without animation)
const IDLE_DIM_MS = 10000;
const IDLE_DIM_FACTOR = 0.55;

export function classicMode() {
    return GLib.file_test(CLASSIC_FLAG, GLib.FileTest.EXISTS);
}

function readFile(path) {
    try {
        if (!GLib.file_test(path, GLib.FileTest.EXISTS))
            return null;
        const [ok, bytes] = GLib.file_get_contents(path);
        return ok ? new TextDecoder().decode(bytes) : null;
    } catch {
        return null;
    }
}

// Stable wrapper installed once on the ScreenShield instance. The shield binds it into its user-active watch at
// fade time, so it must keep working after our instance is destroyed (GNOME rebuilds the extension on lock).
function wrappedBecameActive(...args) {
    const flow = this.__ftOwner;
    const orig = this.__ftOrig.becameActive;
    if (flow && !flow._destroyed && !flow._forceWake && GLib.get_monotonic_time() < flow._powerGuardUntilUs) {
        try {
            flow._rearmActiveWatch();
            return;
        } catch (e) {
            console.warn(`screen-blank flow: power guard: ${e.message}`);
        }
    }
    if (flow && !flow._destroyed) {
        try {
            if (flow._gateWake(() => orig.apply(this, args)))
                return;
            flow._onWoke();
        } catch (e) {
            console.warn(`screen-blank flow: wake hook: ${e.message}`);
        }
    } else {
        resetAodVisuals(this);
    }
    orig.apply(this, args);
}

function wrappedActivateFade(lightbox, time) {
    const flow = this.__ftOwner;
    if (flow && !flow._destroyed) {
        try {
            flow._beforeFade(lightbox);
        } catch (e) {
            console.warn(`screen-blank flow: before fade: ${e.message}`);
        }
    }
    this.__ftOrig.activateFade.call(this, lightbox, time);
    if (flow && !flow._destroyed) {
        try {
            flow._afterFade(lightbox, time);
        } catch (e) {
            console.warn(`screen-blank flow: after fade: ${e.message}`);
        }
    }
}

// Freeze the current screen into an actor on top of the shell UI. Resolves null on failure or timeout.
async function takeSnapshot() {
    let timer = 0;
    const timeout = new Promise(resolve => {
        timer = GLib.timeout_add(GLib.PRIORITY_DEFAULT, SNAP_TIMEOUT_MS, () => {
            timer = 0;
            resolve(null);
            return GLib.SOURCE_REMOVE;
        });
    });
    let res = null;
    try {
        res = await Promise.race([new Shell.Screenshot().screenshot_stage_to_content(), timeout]);
    } catch (e) {
        console.warn(`screen-blank flow: snapshot failed: ${e.message}`);
    }
    if (timer)
        GLib.source_remove(timer);
    if (!res) {
        console.warn('screen-blank flow: no snapshot, animating the live screen');
        return null;
    }
    for (const c of Main.uiGroup.get_children()) {
        if (c.name === SNAP_NAME)
            c.destroy();
    }
    const actor = new Clutter.Actor({name: SNAP_NAME, content: res[0], reactive: true});
    actor.add_constraint(new Clutter.BindConstraint({source: global.stage, coordinate: Clutter.BindCoordinate.ALL}));
    Main.uiGroup.add_child(actor);
    Main.uiGroup.set_child_above_sibling(actor, null);
    return actor;
}

function blurAnimOn(shield) {
    const flow = shield.__ftOwner;
    return !!flow && !flow._destroyed && !GLib.file_test(BLUR_LOCK_KILL, GLib.FileTest.EXISTS);
}

// ScreenShield.activate(true): snapshot first, then the stock activate (session-mode switch) under the snapshot.
function wrappedActivate(animate) {
    if (!animate || !blurAnimOn(this) || this._lockScreenState !== MessageTray.State.HIDDEN)
        return this.__ftOrig.activate.call(this, animate);
    if (this.__ftSnapPending)
        return undefined;      // an activation is already on its way
    this.__ftSnapPending = true;
    takeSnapshot().then(snap => {
        this.__ftSnapPending = false;
        this.__ftLockSnap = snap;
        try {
            this.__ftOrig.activate.call(this, true);
        } catch (e) {
            console.warn(`screen-blank flow: activate: ${e.message}`);
        }
        // not consumed by _resetLockScreen (state changed meanwhile, rebuild): drop it
        if (this.__ftLockSnap) {
            this.__ftLockSnap.destroy();
            this.__ftLockSnap = null;
        }
    });
    return undefined;
}

// Replacement for ScreenShield._resetLockScreen when the lock is animated: same state handling as GNOME 50,
// with the slide-down replaced by blur in -> crossfade -> blur out.
function wrappedResetLockScreen(params) {
    const flow = this.__ftOwner;
    const g = this._lockDialogGroup;
    if (!flow || flow._destroyed || !params?.animateLockScreen ||
        GLib.file_test(BLUR_LOCK_KILL, GLib.FileTest.EXISTS) ||
        this._lockScreenState !== MessageTray.State.HIDDEN) {
        if (g)
            g.opacity = 255;
        return this.__ftOrig.resetLockScreen.call(this, params);
    }
    this._lockScreenGroup.show();
    this._lockScreenState = MessageTray.State.SHOWING;
    const fadeToBlack = params.fadeToBlack;
    const snap = this.__ftLockSnap;
    this.__ftLockSnap = null;
    try {
        const shown = () => this._lockScreenShown({fadeToBlack, animateFade: true});
        if (snap) {
            g.remove_all_transitions();
            g.translation_y = 0;
            g.opacity = 255;
            blurCross(snap, 0, () => {
                snap.destroy();
                shown();
            });
        } else {
            blurLockIn(this, shown);
        }
    } catch (e) {
        snap?.destroy();
        console.warn(`screen-blank flow: blur lock failed, showing plainly: ${e.message}`);
        g.remove_all_transitions();
        g.opacity = 255;
        g.translation_y = 0;
        this._lockScreenShown({fadeToBlack, animateFade: false});
    }
    if (this._isGreeter)
        this._dialog.activate();
    else
        this._dialog.grab_key_focus();
}

export function installGlassTransition(shield) {
    if (shield?.__ftOwner && shield.__ftOrig?.resetLockScreen && shield.__ftOrig?.continueDeactivate) {
        shield._resetLockScreen = wrappedResetLockScreen;
        shield._continueDeactivate = wrappedContinueDeactivate;
    }
}

function blurLockIn(shield, done) {
    const g = shield._lockDialogGroup;
    g.remove_all_transitions();
    g.translation_y = 0;
    g.opacity = 0;
    blurCross(g, 255, done);
}

// Unlock (2026-11-21 c): the same in reverse — blur over the lock screen, crossfade it away to the desktop under
// the blur, unblur. Replaces ScreenShield._continueDeactivate(animate=true); every non-visual step is GNOME 50's.
function wrappedContinueDeactivate(animate) {
    const flow = this.__ftOwner;
    // the shell unlocks with deactivate(false) after its GDM verifier succeeds (ui/unlockDialog.js overlay), so
    // 'animate' is not required; only skip
    // when the screen is dark (nothing to animate) or the lock screen is not up.
    const dark = this._shortLightbox.visible || this._longLightbox.visible;
    if (dark || !flow || flow._destroyed || this._isGreeter ||
        GLib.file_test(BLUR_LOCK_KILL, GLib.FileTest.EXISTS) ||
        this._lockScreenState === MessageTray.State.HIDDEN)
        return this.__ftOrig.continueDeactivate.call(this, animate);

    if (this.__ftUnlockPending)
        return undefined;
    this.__ftUnlockPending = true;
    takeSnapshot().then(snap => {
        this.__ftUnlockPending = false;
        if (this._lockScreenState === MessageTray.State.HIDDEN) {
            snap?.destroy();
            return;
        }
        if (!snap) {
            blurUnlockLive(this, animate);
            return;
        }
        console.log(`screen-blank flow: blur unlock (snapshot, animate=${animate})`);
        // stock instant deactivate under the frozen lock screen, then dissolve the snapshot
        try {
            this.__ftOrig.continueDeactivate.call(this, false);
        } catch (e) {
            console.warn(`screen-blank flow: deactivate: ${e.message}`);
        }
        blurCross(snap, 0, () => snap.destroy());
    });
    return undefined;
}

// fallback without a snapshot: animate the live lock screen away
function blurUnlockLive(shield, animate) {
    const g = shield._lockDialogGroup;
    console.log(`screen-blank flow: blur unlock (live, animate=${animate})`);
    // _hideLockScreen without the slide
    shield._lockScreenState = MessageTray.State.HIDING;
    g.remove_all_transitions();
    shield._showPointer();

    if (Main.sessionMode.currentMode === 'unlock-dialog')
        Main.sessionMode.popMode('unlock-dialog');
    shield.emit('wake-up-screen');
    if (shield._dialog)
        shield._dialog.popModal();
    if (shield._grab) {
        Main.popModal(shield._grab);
        shield._grab = null;
    }
    shield._longLightbox.lightOff();
    shield._shortLightbox.lightOff();

    const end = () => {
        g.translation_y = -global.stage.height;   // where GNOME leaves it; the next lock resets it
        g.opacity = 255;
        shield._hideLockScreenComplete();
        shield._completeDeactivate();
    };
    try {
        g.translation_y = 0;
        blurCross(g, 0, end);
    } catch (e) {
        console.warn(`screen-blank flow: blur unlock failed: ${e.message}`);
        end();
    }
}

// blur in -> ease target opacity to `toOpacity` under the blur -> blur out -> done
function blurCross(g, toOpacity, done) {
    for (const c of Main.uiGroup.get_children()) {
        if (c.name === BLUR_LOCK_NAME)
            c.destroy();
    }
    const layer = Main.screenShield._lockscreenGlassBackend?.createTransitionLayer();
    if (!layer) {
        g.ease({opacity: toOpacity, duration: BLUR_CROSS_MS, onComplete: done});
        return;
    }

    let safety = 0;
    let finished = false;
    const finish = () => {
        if (finished)
            return;
        finished = true;
        if (safety)
            GLib.source_remove(safety);
        g.remove_all_transitions();
        g.opacity = toOpacity;
        layer.destroy();
        done();
    };
    safety = GLib.timeout_add(GLib.PRIORITY_DEFAULT, BLUR_IN_MS + BLUR_CROSS_MS + BLUR_OUT_MS + 2500, () => {
        safety = 0;
        console.warn('screen-blank flow: blur lock safety timeout');
        finish();
        return GLib.SOURCE_REMOVE;
    });
    layer.ease({
        opacity: 255,
        duration: BLUR_IN_MS,
        mode: Clutter.AnimationMode.EASE_OUT_QUAD,
        onComplete: () => {
            if (finished)
                return;
            g.ease({
                opacity: toOpacity,
                duration: BLUR_CROSS_MS,
                mode: Clutter.AnimationMode.EASE_IN_QUAD,
                onComplete: () => {
                    if (finished)
                        return;
                    Main.uiGroup.set_child_above_sibling(layer, null);
                    layer.ease({
                        opacity: 0,
                        duration: BLUR_OUT_MS,
                        mode: Clutter.AnimationMode.EASE_OUT_QUAD,
                        onComplete: finish,
                    });
                },
            });
        },
    });
}

function resetAodVisuals(shield) {
    try {
        shield._shortLightbox._fadeFactor = 1;
        shield._longLightbox._fadeFactor = 1;
        const g = Main.layoutManager.screenShieldGroup;
        if (g) {
            g.translation_x = 0;
            g.translation_y = 0;
        }
        const bg = shield._dialog?._backgroundGroup;
        if (bg) {
            bg.remove_transition('scale-x');
            bg.remove_transition('scale-y');
            bg.ease({scale_x: 1, scale_y: 1, duration: 250, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
        }
        delete shield.__ftAodStartUs;
    } catch (e) {
        console.warn(`screen-blank flow: AOD reset: ${e.message}`);
    }
}

export class SleepFlow {
    // host: {isOverlay(), coverClosed(), aodWanted(), aodParams() -> {dim, minutes, shiftPx}, unblankOverlay(),
    //        overlayBlank(aodOk), darkChanged(dark)}
    constructor(host) {
        this._host = host;
        this._shield = Main.screenShield ?? null;
        this._destroyed = false;
        this._dark = null;
        this._aod = null;
        this._lastWakeUs = 0;
        this._powerGuardUntilUs = 0;
        this._forceWake = false;
        this._rearmId = 0;
        this._gateId = 0;
        this._monitor = global.backend.get_core_idle_monitor();
        this._refresh = new BlankRefresh();
        this.ready = false;
        const sh = this._shield;
        if (!sh || !sh._shortLightbox || !sh._longLightbox || typeof sh._activateFade !== 'function' ||
            typeof sh._onUserBecameActive !== 'function') {
            console.warn('screen-blank flow: ScreenShield internals not found; classic behaviour only');
            return;
        }
        if (!Object.hasOwn(sh, '__ftOrig')) {
            sh.__ftOrig = {
                activateFade: sh._activateFade,
                becameActive: sh._onUserBecameActive,
                resetLockScreen: sh._resetLockScreen,
                continueDeactivate: sh._continueDeactivate,
                activate: sh.activate,
            };
        }
        sh.__ftOrig.activate ??= Object.getPrototypeOf(sh).activate;
        if (typeof sh.__ftOrig.activate === 'function')
            sh.activate = wrappedActivate;
        sh.__ftOrig.resetLockScreen ??= Object.getPrototypeOf(sh)._resetLockScreen;
        sh.__ftOrig.continueDeactivate ??= Object.getPrototypeOf(sh)._continueDeactivate;
        if (typeof sh.__ftOrig.continueDeactivate === 'function')
            sh._continueDeactivate = wrappedContinueDeactivate;
        sh._activateFade = wrappedActivateFade;
        sh._onUserBecameActive = wrappedBecameActive;
        if (typeof sh.__ftOrig.resetLockScreen === 'function')
            sh._resetLockScreen = wrappedResetLockScreen;
        sh.__ftOwner = this;

        for (const lb of [sh._shortLightbox, sh._longLightbox]) {
            lb.connectObject('notify::visible', () => this._syncDark(), 'notify::active', () => this._syncDark(),
                this);
        }
        sh._longLightbox.connectObject('notify::active', () => this._onLongActive(), this);
        sh.connectObject('locked-changed', () => this._onLockChanged(), this);
        // BlankRefresh restores on every session-mode change (lock/unlock); after it, re-arm if still dark
        Main.sessionMode.connectObject('updated', () => this._maybeStartRefresh(), this);


        this.ready = true;
        // rebuilt while AOD was showing (GNOME rebuilds extensions on lock-mode change): adopt it
        if (sh._shortLightbox.visible && sh._shortLightbox._fadeFactor < 1)
            this._aodBegin(0, true);
        this._syncDark();
        console.log(`screen-blank flow: ready (classic=${classicMode()})`);
    }

    destroy() {
        this._destroyed = true;
        const sh = this._shield;
        if (this._gateId) {
            GLib.source_remove(this._gateId);
            this._gateId = 0;
        }
        if (this._rearmId) {
            GLib.source_remove(this._rearmId);
            this._rearmId = 0;
            // the watch was dropped for the re-arm: put it back so the lightbox can still be lifted by input
            const sh0 = this._shield;
            if (sh0 && sh0._becameActiveId === 0 && (sh0._shortLightbox?.visible || sh0._longLightbox?.visible))
                sh0._becameActiveId = sh0.idleMonitor.add_user_active_watch(sh0._onUserBecameActive.bind(sh0));
        }
        // stop AOD timers but keep its look: a rebuild must not light the screen (the successor adopts it)
        this._aodStopTimers();
        this._aod = null;
        this._cancelIdleDim(0);
        if (sh && this.ready) {
            sh._shortLightbox.disconnectObject(this);
            sh._longLightbox.disconnectObject(this);
            sh.disconnectObject(this);
            if (sh.__ftOwner === this) {
                sh.__ftOwner = null;
                delete sh._activateFade;          // back to the prototype methods
                delete sh._onUserBecameActive;
                delete sh._resetLockScreen;
                delete sh._continueDeactivate;
                delete sh.activate;
            }
        }
        Main.sessionMode.disconnectObject(this);
        this._refresh?.destroy();
        this._refresh = null;
    }

    // ---- state ------------------------------------------------------------------------------------------------
    _shieldDark() {
        const sh = this._shield;
        return !!this._idleDim || (!!sh && (sh._shortLightbox.visible || sh._longLightbox.visible));
    }

    isDark() {
        return this._host.isOverlay() || this._shieldDark();
    }

    _syncDark() {
        if (this._destroyed)
            return;
        const dark = this.isDark();
        if (dark === this._dark)
            return;
        this._dark = dark;
        try {
            this._host.darkChanged(dark);
        } catch (e) {
            console.warn(`screen-blank flow: darkChanged: ${e.message}`);
        }
        if (dark)
            this._maybeStartRefresh();
        else
            this._refresh?.cancel();
    }

    // 30 Hz only once the screen is fully dark (not during the 10 s idle dim, which input may still cancel)
    _settledDark() {
        const sh = this._shield;
        if (this._host.isOverlay())
            return true;
        if (!sh)
            return false;
        return sh._shortLightbox.visible || sh._longLightbox.active;
    }

    _maybeStartRefresh() {
        if (this._destroyed || !this._refresh || !this._settledDark())
            return;
        this._refresh.start(async () => !this._destroyed && this._settledDark());
    }

    // ---- triggers ---------------------------------------------------------------------------------------------
    powerPress() {
        const sh = this._shield;
        const now = GLib.get_monotonic_time();
        const d = powerDecision({
            overlay: this._host.isOverlay(),
            dark: this._shieldDark() || this._gateId !== 0,
            recentWake: now - this._lastWakeUs < RECENT_WAKE_US,
            shieldUp: !!(sh._isActive || sh.locked),
            lockArmed: GLib.file_test(LOCK_READY, GLib.FileTest.EXISTS),
        });
        console.log(`screen-blank flow: power -> ${d} (locked=${sh.locked} active=${sh._isActive} aod=${this._host.aodWanted()})`);
        switch (d) {
        case 'unblank':
            this._host.unblankOverlay();
            break;
        case 'wake':
            this._powerGuardUntilUs = 0;
            if (this._idleDim)
                this._cancelIdleDim(250);
            else
                this._explicitWake();
            break;
        case 'fade':
            this._powerGuardUntilUs = now + POWER_WAKE_GUARD_US;
            sh._activateFade(sh._shortLightbox, POWER_FADE_MS);
            break;
        case 'lock':
            this._powerGuardUntilUs = now + POWER_WAKE_GUARD_US;
            sh.lock(true);      // stock Super+L path: slide down, then fade (AOD dim when the tile is on)
            break;
        case 'overlay':
            this._host.overlayBlank(true);    // no lock armed: never show a lock screen that cannot be unlocked
            break;
        }
        return d;
    }

    // idle-blank's D-Bus IdleSleep(): stock GNOME idle (dim 10 s, cancel on input, then lock screen)
    idleSleep() {
        const sh = this._shield;
        if (this._host.coverClosed() || this.isDark())
            return 'none';
        if (sh._isActive || sh.locked) {
            sh._activateFade(sh._shortLightbox, LOCKSCREEN_FADE_MS);
            return 'fade';
        }
        this._startIdleDim();
        console.log('screen-blank flow: idle -> dimming (10 s, input cancels)');
        return 'dim';
    }

    // Stock-like idle warning: dim the desktop over 10 s, any input cancels; then the animated lock under the dim.
    _startIdleDim() {
        if (this._idleDim)
            return;
        const lb = new Lightbox.Lightbox(Main.uiGroup, {inhibitEvents: true, fadeFactor: IDLE_DIM_FACTOR});
        Main.uiGroup.set_child_above_sibling(lb, null);
        const dim = {lb, watchId: 0};
        this._idleDim = dim;
        dim.watchId = this._monitor.add_user_active_watch(() => {
            dim.watchId = 0;
            if (this._idleDim === dim) {
                console.log('screen-blank flow: idle dim cancelled by input');
                this._cancelIdleDim(250);
            }
        });
        lb.connect('notify::active', () => {
            if (!lb.active || this._idleDim !== dim || this._destroyed)
                return;
            this._idleDimDone(dim);
        });
        lb.lightOn(IDLE_DIM_MS);
        this._syncDark();
    }

    _idleDimDone(dim) {
        const sh = this._shield;
        if (dim.watchId) {
            this._monitor.remove_watch(dim.watchId);
            dim.watchId = 0;
        }
        try {
            if (GLib.file_test(LOCK_READY, GLib.FileTest.EXISTS))
                sh.lock(true);
            else
                sh.activate(true);
            console.log(`screen-blank flow: idle dim done -> locked=${sh.locked}`);
        } catch (e) {
            console.warn(`screen-blank flow: idle lock: ${e.message}`);
        }
        // lift the dim during the blur crossfade (the lock screen is up under it by then)
        this._idleDim = null;
        dim.lb.lightOff(BLUR_IN_MS + BLUR_CROSS_MS);
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, BLUR_IN_MS + BLUR_CROSS_MS + 200, () => {
            dim.lb.destroy();
            return GLib.SOURCE_REMOVE;
        });
        this._syncDark();
    }

    _cancelIdleDim(ms) {
        const dim = this._idleDim;
        if (!dim)
            return;
        this._idleDim = null;
        if (dim.watchId)
            this._monitor?.remove_watch(dim.watchId);
        dim.watchId = 0;
        try {
            dim.lb.lightOff(ms);
            GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms + 100, () => {
                dim.lb.destroy();
                return GLib.SOURCE_REMOVE;
            });
        } catch (e) {
            console.warn(`screen-blank flow: idle dim cancel: ${e.message}`);
        }
        if (!this._destroyed)
            this._syncDark();
    }


    _onLongActive() {
        const sh = this._shield;
        if (this._destroyed || !sh._longLightbox.active)
            return;
        // the idle dim completed; the shield has just activated (lock screen under the dim)
        if (!sh.locked && GLib.file_test(LOCK_READY, GLib.FileTest.EXISTS)) {
            try {
                sh.lock(false);
                console.log(`screen-blank flow: idle dim done -> locked=${sh.locked}`);
            } catch (e) {
                console.warn(`screen-blank flow: idle lock: ${e.message}`);
            }
        }
        this._maybeStartRefresh();
    }

    _onLockChanged() {
        if (!this._shield.locked) {
            this._aodEnd('unlocked');
            this._refresh?.cancel();
        }
    }

    // cover closed: the overlay goes on top at once; drop AOD timers (overlay is pure black)
    coverClosed() {
        this._aodEnd('cover closed', false);
        this._maybeStartRefresh();
    }

    // overlay removed (cover opened, dialog, power): show the lock screen, not a lightbox left underneath
    wakeIfDark() {
        if (this._shieldDark())
            this._explicitWake();
    }

    // a deliberate wake (power press, cover opened): never held back by the power-release guard
    _explicitWake() {
        this._forceWake = true;
        try {
            this._shield._onUserBecameActive();
        } finally {
            this._forceWake = false;
        }
    }

    // input during the power guard (the key's own release): keep the lightbox, watch for the next input instead.
    // Re-added from a short timeout, not inside mutter's watch callback, so the same event cannot re-fire it.
    _rearmActiveWatch() {
        const sh = this._shield;
        if (sh._becameActiveId) {
            sh.idleMonitor.remove_watch(sh._becameActiveId);
            sh._becameActiveId = 0;
        }
        if (this._rearmId)
            return;
        console.log('screen-blank flow: input right after power press ignored (key release)');
        this._rearmId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 50, () => {
            this._rearmId = 0;
            if (!this._destroyed && this._shieldDark() && sh._becameActiveId === 0)
                sh._becameActiveId = sh.idleMonitor.add_user_active_watch(sh._onUserBecameActive.bind(sh));
            return GLib.SOURCE_REMOVE;
        });
    }

    // ---- fades + wake -----------------------------------------------------------------------------------------
    _beforeFade(lightbox) {
        const sh = this._shield;
        const aod = !classicMode() && this._host.aodWanted() && !this._host.coverClosed();
        const dim = this._host.aodParams().dim / 100;
        if (lightbox === sh._shortLightbox || lightbox === sh._longLightbox)
            lightbox._fadeFactor = aod ? dim : 1;
    }

    _afterFade(lightbox, time) {
        const sh = this._shield;
        if (lightbox === sh._shortLightbox) {
            if (lightbox._fadeFactor < 1) {
                // idle path: the long dim sits over the desktop; the short one now dims the lock screen instead
                if (sh._longLightbox.visible)
                    sh._longLightbox.lightOff(0);
                this._aodBegin(time, false);
            }
            // started again from the visible handler; this covers a re-fade while already visible
            this._maybeStartRefresh();
        }
    }

    _gateWake(run) {
        if (this._gateId)
            return true;                     // a wake is already in progress
        if (!this._refresh?.saved)
            return false;                    // normal refresh: lift at once
        this._lastWakeUs = GLib.get_monotonic_time();
        let done = false;
        const go = () => {
            if (done)
                return;
            done = true;
            if (this._gateId) {
                GLib.source_remove(this._gateId);
                this._gateId = 0;
            }
            if (this._destroyed)
                resetAodVisuals(this._shield);
            else
                this._onWoke();
            run();
        };
        this._gateId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, WAKE_GATE_MS, () => {
            this._gateId = 0;
            go();
            return GLib.SOURCE_REMOVE;
        });
        this._refresh.cancel().then(go, go);
        return true;
    }

    _onWoke() {
        this._lastWakeUs = GLib.get_monotonic_time();
        this._aodEnd('wake');
        this._refresh?.cancel();
    }

    // ---- AOD on the lock-screen lightbox ----------------------------------------------------------------------
    _aodBegin(fadeMs, adopt) {
        if (this._aod)
            return;
        const sh = this._shield;
        const p = this._host.aodParams();
        if (!adopt || !sh.__ftAodStartUs)
            sh.__ftAodStartUs = GLib.get_monotonic_time();
        this._aod = {minutes: p.minutes, shiftPx: p.shiftPx, slot: Math.floor(Math.random() * 9), tickId: 0,
            timedOut: false};
        const zoom = 1 + clampInt(readFile(AOD_ZOOM_FILE), 6, 0, 20) / 100;
        const bg = sh._dialog?._backgroundGroup;
        if (bg && zoom > 1) {
            bg.set_pivot_point(0.5, 0.5);
            bg.ease({scale_x: zoom, scale_y: zoom, duration: Math.max(600, fadeMs * 2),
                mode: Clutter.AnimationMode.EASE_OUT_QUAD});
        }
        console.log(`screen-blank flow: AOD ${adopt ? 'adopted' : 'start'} dim=${p.dim}% zoom=${zoom} ` +
            `timeout=${p.minutes} min`);
        this._aodTick();
    }

    _aodTick() {
        const aod = this._aod;
        const sh = this._shield;
        if (!aod || this._destroyed)
            return;
        aod.tickId = 0;
        if (aod.minutes > 0 && GLib.get_monotonic_time() - sh.__ftAodStartUs >= aod.minutes * 60e6) {
            aod.timedOut = true;
            this._shift(0, 0);
            for (const lb of [sh._shortLightbox, sh._longLightbox]) {
                lb._fadeFactor = 1;
                if (lb.visible)
                    lb.ease({opacity: 255, duration: 1000, mode: Clutter.AnimationMode.EASE_OUT_QUAD});
            }
            console.log(`screen-blank flow: AOD timeout after ${aod.minutes} min -> black`);
            return;
        }
        const ORBIT = [0, 4, 8, 3, 7, 2, 6, 1, 5];
        aod.slot = (aod.slot + 4) % ORBIT.length;
        const idx = ORBIT[aod.slot];
        this._shift((idx % 3) - 1, Math.floor(idx / 3) - 1);
        const wait = 60 - GLib.DateTime.new_now_local().get_second();
        aod.tickId = GLib.timeout_add_seconds(GLib.PRIORITY_LOW, wait, () => {
            try {
                this._aodTick();
            } catch (e) {
                console.warn(`screen-blank flow: AOD tick: ${e.message}`);
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    _shift(gx, gy) {
        const g = Main.layoutManager.screenShieldGroup;
        if (!g || !this._aod)
            return;
        g.translation_x = gx * this._aod.shiftPx;
        g.translation_y = gy * this._aod.shiftPx;
    }

    _aodStopTimers() {
        if (this._aod?.tickId) {
            GLib.source_remove(this._aod.tickId);
            this._aod.tickId = 0;
        }
    }

    _aodEnd(why, resetLook = true) {
        const had = !!this._aod;
        this._aodStopTimers();
        this._aod = null;
        if (resetLook)
            resetAodVisuals(this._shield);
        if (had)
            console.log(`screen-blank flow: AOD end (${why})`);
    }
}
