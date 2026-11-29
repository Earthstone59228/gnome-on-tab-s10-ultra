import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import GObject from 'gi://GObject';
import Meta from 'gi://Meta';
import Shell from 'gi://Shell';

import * as Main from '../ui/main.js';

const SCALE_VALUE_N_STEPS = 20;
const SCALE_VALUE_CHANGE_EPSILON = 0.001;

const KEYBINDING_SCHEMA = 'org.gnome.shell.keybindings';
const POWER_SCHEMA = 'org.gnome.settings-daemon.plugins.power';

// FEDORA-NATIVE (gts10u, 2026-09-27): fade backlight changes like Android does instead of jumping.
// Every intermediate step is written through mutter's MetaBacklight property (so mutter's own udev readback
// matches its target and is never taken for a foreign change). While a fade runs and for RAMP_GRACE_MS after
// it, backlight notifications are treated as our own; at the end of the grace period the final value is set
// once more. Upstream file: gnome-shell 50.4 js/misc/brightnessManager.js (byte-identical base).
const RAMP_DURATION_MS = 250;
const RAMP_INTERVAL_MS = 16;
const RAMP_GRACE_MS = 400;
const RAMP_MIN_DELTA = 0.02;
const RAMP_MAX_REARMS = 3;   // per fade: a panel that never reads back exactly what was written cannot loop us
// FEDORA-NATIVE (2026-11-21 brightfix): the backlight is WRITE-ONLY for the slider. Upstream adopts every
// "foreign" backlight value as the new slider position, and rebuilds the scales on every monitors-changed
// (refresh-rate switch, idle 30 Hz, lock-time rebuilds) by reading the backlight back. With auto-brightness on,
// the slider is a BIAS around 0.5 (target = ab + slider - 0.5), so adopting the backlight (e.g. 0.16) as the
// slider drove the target to clamp(0.09 + 0.16 - 0.5) = 0 -> panel at minimum ("brightness nuked to 0").
// Now: slider values survive monitors-changed; a foreign/late readback is never adopted, our own target is
// re-asserted instead (debounced, so nothing can make us fight at more than ~3 writes/s).
const REASSERT_DELAY_MS = 300;

export const BrightnessManager = GObject.registerClass({
    Signals: {
        'changed': {},
        'user-update': {},
    },
}, class BrightnessManager extends GObject.Object {
    constructor() {
        super();

        this._globalScale = null;
        this._monitorScales = new Map();

        // This is still being used in the power plugin for the keyboard backlight
        // so we just use that setting here
        const powerSettings = new Gio.Settings({schema_id: POWER_SCHEMA});
        this._dimmingTarget = powerSettings.get_int('idle-brightness') / 100;
        this._dimmingEnabled = false;

        this._abTarget = -1.0;

        Main.wm.addKeybinding(
            'screen-brightness-up',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessUp.bind(this));

        Main.wm.addKeybinding(
            'screen-brightness-up-monitor',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessUpCurrentMonitor.bind(this));

        Main.wm.addKeybinding(
            'screen-brightness-down',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessDown.bind(this));

        Main.wm.addKeybinding(
            'screen-brightness-down-monitor',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessDownCurrentMonitor.bind(this));

        Main.wm.addKeybinding(
            'screen-brightness-cycle',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessCycle.bind(this));

        Main.wm.addKeybinding(
            'screen-brightness-cycle-monitor',
            new Gio.Settings({schema_id: KEYBINDING_SCHEMA}),
            Meta.KeyBindingFlags.NONE,
            Shell.ActionMode.ALL,
            this._screenBrightnessCycleCurrentMonitor.bind(this));

        const monitorManager = global.backend.get_monitor_manager();
        monitorManager.connectObject('monitors-changed',
            this._monitorsChanged.bind(this), this);
        this._monitorsChanged();
    }

    get dimming() {
        return this._dimmingEnabled;
    }

    set dimming(enable) {
        this._dimmingEnabled = enable;
        this._sync();
    }

    get autoBrightnessTarget() {
        return this._abTarget;
    }

    set autoBrightnessTarget(target) {
        this._abTarget = target;
        this._sync();
    }

    get globalScale() {
        return this._globalScale;
    }

    get scales() {
        return [...this._monitorScales.values()];
    }

    _screenBrightnessUp() {
        this._globalScale?.stepUp();
    }

    _screenBrightnessUpCurrentMonitor() {
        const monitor = global.backend.get_current_logical_monitor();
        this._monitorScales.get(monitor)?.stepUp();
    }

    _screenBrightnessDown() {
        this._globalScale?.stepDown();
    }

    _screenBrightnessDownCurrentMonitor() {
        const monitor = global.backend.get_current_logical_monitor();
        this._monitorScales.get(monitor)?.stepDown();
    }

    _screenBrightnessCycle() {
        this._globalScale?.cycleUp();
    }

    _screenBrightnessCycleCurrentMonitor() {
        const monitor = global.backend.get_current_logical_monitor();
        this._monitorScales.get(monitor)?.cycleUp();
    }

    _monitorsChanged() {
        const monitors = global.backend
            .get_monitor_manager()
            .get_logical_monitors()
            .filter(lm => {
                return lm.get_monitors()
                    .some(m => m.get_backlight() && m.is_active());
            });

        // a fade cut short by monitors-changed: finish it at its target, so the new scale does not adopt a
        // mid-fade backlight value as the slider position
        const pendingTargets = [];
        // brightfix: remember slider positions per connector so the rebuilt scales keep them
        const prevValues = this._savedSliders ??= new Map();
        for (const [lm, scale] of this._monitorScales) {
            for (const m of lm.get_monitors())
                prevValues.set(m.get_connector(), scale.value);
        }
        const prevGlobal = this._globalScale ? this._globalScale.value : (this._savedGlobal ?? null);
        this._savedGlobal = prevGlobal;
        for (const scale of this._monitorScales.values()) {
            scale.stopReassert();
            const t = scale.rampTarget;
            scale.stopRamp();
            if (t !== null)
                pendingTargets.push([scale, t]);
        }
        // their notify::brightness would re-enter _sync() through the old scales' handlers
        this._inhibitUpdates = true;
        for (const [scale, t] of pendingTargets)
            scale._setBacklightNow(t);
        this._inhibitUpdates = false;
        this._monitorScales.clear();

        for (const monitor of monitors) {
            let prev = null;
            for (const m of monitor.get_monitors()) {
                if (prevValues.has(m.get_connector()))
                    prev = prevValues.get(m.get_connector());
            }
            if (prev === null)
                prev = prevGlobal;
            const scale = new MonitorBrightnessScale(monitor, prev ?? 1.0);
            if (prev !== null)
                scale.claimCurrentBacklight();   // keep the slider, do not adopt the backlight
            scale._scaleChanged = true;

            scale.connectObject(
                'backlights-changed', () => this._sync(),
                'notify::value',  () => {
                    if (this._inhibitUpdates)
                        return;
                    scale._scaleChanged = true;
                    this._sync();
                    this.emit('user-update');
                }, this);

            this._monitorScales.set(monitor, scale);
        }

        if (monitors.length === 0) {
            this._globalScale = null;
        } else if (!this._globalScale) {
            // Handle scales with just a few steps
            const maxSteps = Math.max(...[...this._monitorScales.values()]
                .map(s => s.nSteps));
            const nSteps = Math.min(maxSteps, SCALE_VALUE_N_STEPS);

            this._globalScale = new BrightnessScale(_('Brightness'), 1.0, nSteps);
            this._globalScale.connect('notify::value', () => {
                if (this._inhibitUpdates)
                    return;
                this._globalScaleChanged = true;
                this._sync();
                this.emit('user-update');
            });
        }

        this._sync({showOSD: false});

        this.emit('changed');
    }

    _sync({showOSD = true} = {}) {
        if (!this._globalScale)
            return;
        if (this._inhibitUpdates)
            return;
        this._inhibitUpdates = true;

        // Handle changed backlights
        for (const scale of this._monitorScales.values()) {
            if (scale.syncWithBacklight()) {
                // disable dimming for all if we have a single system initiated
                // backlight change
                this._dimmingEnabled = false;
            }
        }

        // Find scales which have been changed (and reset _scaleChanged)
        const changedScales = [...this._monitorScales.values()].filter(s => {
            const c = s._scaleChanged;
            s._scaleChanged = false;
            return c;
        });

        if (changedScales.length > 0) {
            // update the factors of all the scales when a scale changes

            // normalize everything to the maximum of all scales
            const max = Math.max(...[...this._monitorScales.values()]
                .map(s => s.value));

            // if max is 0 we can't deduce any ratios, so don't try
            if (max > 0.01) {
                for (const scale of this._monitorScales.values())
                    scale.updateScaleFactor(max);
            }

            // the global scale always follows the maximum, because one monitor
            // scale is at the maximum and we want the global scale to be a
            // factor we apply on the ratio of the monitor scales.
            this._globalScale.value = max;

            if (showOSD)
                this._showOSD(changedScales);
        } else if (this._globalScaleChanged) {
            // if the global scale changed, update the monitor scales according
            // to their scaleFactor and the global scale.

            this._globalScaleChanged = false;

            for (const scale of this._monitorScales.values())
                scale.syncWithScale(this._globalScale);

            if (showOSD)
                this._showOSD(this._monitorScales.values());
        }

        // Update the actual backlight according to the new monitor brightnesses
        // and other factors, such as dimming.
        for (const scale of this._monitorScales.values()) {
            // If auto brightness is active (_abTarget >= 0) we use the scale
            // as a bias for the auto brightness target to determine the target
            // brightness.
            // Otherwise the target brightness just comes from the scale.
            const target = this._abTarget >= 0.0
                ? Math.clamp(this._abTarget + scale.value - 0.5, 0.0, 1.0)
                : scale.value;

            // the actual brightness is then determined by clipping to the
            // dimming target, if dimming is enabled
            const max = this._dimmingEnabled ? this._dimmingTarget : 1.0;
            const brightness = Math.min(max, target);

            scale.setBacklight(brightness);
        }

        this._inhibitUpdates = false;
    }

    _showOSD(monitorScales) {
        const osdMonitors = {};
        for (const scale of monitorScales) {
            const level = scale.value;
            osdMonitors[scale.monitor.get_number()] = {level};
        }

        Main.osdWindowManager.show(
            Gio.Icon.new_for_string('display-brightness-symbolic'),
            null,
            osdMonitors
        );
    }
});

export const BrightnessScale = GObject.registerClass({
    Properties: {
        'value': GObject.ParamSpec.float(
            'value', null, null,
            GObject.ParamFlags.READWRITE,
            0, 1.0, 1.0),
    },
}, class BrightnessScale extends GObject.Object {
    constructor(name, value = 1.0, nSteps = SCALE_VALUE_N_STEPS) {
        super();

        this._name = name;
        this._value = value;
        this._nSteps = nSteps;
    }

    get name() {
        return this._name;
    }

    get value() {
        return this._value;
    }

    set value(value) {
        this._setValue(value);
    }

    get nSteps() {
        return this._nSteps;
    }

    stepUp() {
        this._setValue(Math.min(1.0, this._value + (1.0 / this._nSteps)));
    }

    stepDown() {
        this._setValue(Math.max(0.0, this._value - (1.0 / this._nSteps)));
    }

    cycleUp() {
        if (Math.abs(1.0 - this._value) < SCALE_VALUE_CHANGE_EPSILON)
            this._setValue(0.0);
        else
            this.stepUp();
    }

    _setValue(value) {
        this._value = Math.clamp(value, 0.0, 1.0);
        this.notify('value');
    }
});

const MonitorBrightnessScale = GObject.registerClass({
    Signals: {
        'backlights-changed': {},
    },
}, class MonitorBrightnessScale extends BrightnessScale {
    constructor(monitor, value = 1.0) {
        const name = monitor.get_monitors()[0].get_display_name();

        // Handle backlights with just a few steps
        const maxSteps = Math.max(...monitor.get_monitors()
            .filter(m => m.get_backlight() && m.is_active())
            .map(m => {
                const b = m.get_backlight();
                return b.brightnessMax - b.brightnessMin;
            }));
        const nSteps = Math.min(maxSteps, SCALE_VALUE_N_STEPS);

        super(name, value, nSteps);

        this._monitor = monitor;
        this._currentBacklightBrightness = -1;
        this._scaleFactor = 1.0;
        this._ramp = null;
        this._rampTimeoutId = 0;
        this._rampGraceId = 0;
        this._rampRearms = 0;
        this._lastTarget = null;
        this._foreignPending = false;
        this._reassertId = 0;
        this._foreignCount = 0;

        for (const backlight of this._getBacklights()) {
            backlight.connectObject('notify::brightness', () => {
                this.emit('backlights-changed');
            }, this);
        }
    }

    get monitor() {
        return this._monitor;
    }

    _getBacklights() {
        return this._monitor.get_monitors()
            .filter(m => m.get_backlight() && m.is_active())
            .map(m => m.get_backlight());
    }

    _getRelativeBrightness(backlight) {
        const {brightness, brightnessMin: min, brightnessMax: max} = backlight;
        return (brightness - min) / (max - min);
    }

    _setRelativeBrightness(backlight, brightness) {
        const {brightnessMin: min, brightnessMax: max} = backlight;
        backlight.brightness = min + ((max - min) * brightness);
    }

    syncWithBacklight() {
        const [backlight] = this._getBacklights();

        if (this._rampTimeoutId || this._rampGraceId) {
            // our own fade steps (and their readbacks): never adopt them as a user/system change
            this._currentBacklightBrightness = backlight.brightness;
            return false;
        }

        if (backlight.brightness === this._currentBacklightBrightness)
            return false;
        const first = this._currentBacklightBrightness === -1;
        const was = this._currentBacklightBrightness;
        this._currentBacklightBrightness = backlight.brightness;

        if (first) {
            // very first scale of the session: nothing to keep, the backlight is the best guess
            this.value = this._getRelativeBrightness(backlight);
            return true;
        }

        // brightfix: foreign / late readback -> never move the slider, re-assert our target
        this._foreignCount++;
        if (this._foreignCount <= 10 || this._foreignCount % 100 === 0) {
            console.log(`brightfix: ignored backlight change ${was} -> ${backlight.brightness} ` +
                `(target ${this._lastTarget}, #${this._foreignCount})`);
        }
        this._foreignPending = true;
        return false;
    }

    claimCurrentBacklight() {
        const [backlight] = this._getBacklights();
        if (backlight)
            this._currentBacklightBrightness = backlight.brightness;
    }

    _scheduleReassert() {
        if (this._reassertId)
            return;
        this._reassertId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, REASSERT_DELAY_MS, () => {
            this._reassertId = 0;
            if (this._rampTimeoutId || this._lastTarget === null)
                return GLib.SOURCE_REMOVE;
            const [b] = this._getBacklights();
            if (b && Math.abs(this._getRelativeBrightness(b) - this._lastTarget) > 0.001) {
                this._setBacklightNow(this._lastTarget);
                this._rampRearms = 0;
                this._armGrace(this._lastTarget);
            }
            return GLib.SOURCE_REMOVE;
        });
    }

    stopReassert() {
        if (this._reassertId) {
            GLib.source_remove(this._reassertId);
            this._reassertId = 0;
        }
    }

    syncWithScale(globalScale) {
        this.value = globalScale.value * this._scaleFactor;
    }

    setBacklight(brightness) {
        const backlights = this._getBacklights();
        if (backlights.length === 0)
            return;

        // brightfix: a foreign readback with an unchanged target -> debounced re-assert, no immediate write
        if (this._foreignPending) {
            this._foreignPending = false;
            if (!this._ramp && this._lastTarget !== null && Math.abs(brightness - this._lastTarget) < 1e-4) {
                this._scheduleReassert();
                return;
            }
        }
        this._lastTarget = brightness;

        // _sync() runs again on every notify::brightness of our own steps: same target = keep fading
        if (this._ramp && Math.abs(this._ramp.to - brightness) < 1e-4)
            return;

        const from = this._getRelativeBrightness(backlights[0]);
        if (Math.abs(brightness - from) < RAMP_MIN_DELTA) {
            const busy = this._rampTimeoutId || this._rampGraceId;
            this.stopRamp();
            this._setBacklightNow(brightness);
            // readbacks of the fade's in-flight writes may still arrive: keep treating them as ours (bounded)
            if (busy && this._rampRearms++ < RAMP_MAX_REARMS)
                this._armGrace(brightness);
            return;
        }

        if (this._rampGraceId) {
            GLib.source_remove(this._rampGraceId);
            this._rampGraceId = 0;
        }
        this._ramp = {from, to: brightness, start: GLib.get_monotonic_time()};
        this._rampRearms = 0;
        if (!this._rampTimeoutId) {
            this._rampTimeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, RAMP_INTERVAL_MS,
                () => this._rampStep());
        }
    }

    _setBacklightNow(brightness) {
        const backlights = this._getBacklights();
        if (backlights.length === 0)
            return;
        for (const backlight of backlights)
            this._setRelativeBrightness(backlight, brightness);

        this._currentBacklightBrightness = backlights[0].brightness;
    }

    _rampStep() {
        const {from, to, start} = this._ramp;
        const t = Math.min(1.0, (GLib.get_monotonic_time() - start) / (RAMP_DURATION_MS * 1000));
        const eased = 1.0 - ((1.0 - t) ** 3);
        this._setBacklightNow(from + ((to - from) * eased));
        if (t < 1.0)
            return GLib.SOURCE_CONTINUE;

        this._rampTimeoutId = 0;
        this._ramp = null;
        this._armGrace(to);
        return GLib.SOURCE_REMOVE;
    }

    _armGrace(to) {
        this._graceTarget = to;
        if (this._rampGraceId)
            GLib.source_remove(this._rampGraceId);
        this._rampGraceId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, RAMP_GRACE_MS, () => {
            const [b] = this._getBacklights();
            const before = b ? b.brightness : -1;
            this._setBacklightNow(to);          // still flagged as ours while writing
            // corrected a reverted value: absorb this write's readback too (bounded)
            if (b && b.brightness !== before && this._rampRearms++ < RAMP_MAX_REARMS) {
                this._rampGraceId = 0;
                this._armGrace(to);
                return GLib.SOURCE_REMOVE;
            }
            this._rampGraceId = 0;
            return GLib.SOURCE_REMOVE;
        });
    }

    get rampTarget() {
        return this._ramp ? this._ramp.to : (this._rampGraceId ? this._graceTarget : null);
    }

    stopRamp() {
        if (this._rampTimeoutId) {
            GLib.source_remove(this._rampTimeoutId);
            this._rampTimeoutId = 0;
        }
        if (this._rampGraceId) {
            GLib.source_remove(this._rampGraceId);
            this._rampGraceId = 0;
        }
        this._ramp = null;
    }

    updateScaleFactor(max) {
        this._scaleFactor = this.value / max;
    }
});
