import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import {plan, restorePlan} from './mode-plan.js';
let pipeline = Promise.resolve();

const DEST = 'org.gnome.Mutter.DisplayConfig';
const PATH = '/org/gnome/Mutter/DisplayConfig';
const IFACE = DEST;
const QUIET_US = 2000000;
function call(method, params = null) {
    return new Promise((resolve, reject) => Gio.DBus.session.call(DEST, PATH, IFACE, method, params,
        null, Gio.DBusCallFlags.NONE, 5000, null, (c, r) => {
            try { resolve(c.call_finish(r)); } catch (e) { reject(e); }
        }));
}
function variants(settings) {
    return Object.fromEntries(Object.entries(settings).map(([k, [t, v]]) => [k, new GLib.Variant(t, v)]));
}
async function state() { return (await call('GetCurrentState')).recursiveUnpack(); }
async function apply(p, id) {
    const logical = p.configurations ? p.configurations.map(([x, y, scale, transform, primary, outputs]) =>
        [x, y, scale, transform, primary, outputs.map(([connector, mode, settings]) =>
            [connector, mode, variants(settings)])]) : [[p.x, p.y, p.scale, p.transform, p.primary,
        [[p.spec[0], id, variants(p.monitorSettings)]]]];
    await call('ApplyMonitorsConfig', new GLib.Variant('(uua(iiduba(ssa{sv}))a{sv})',
        [p.serial, 1, logical, variants(p.globalSettings)]));
}
function disabled() {
    return GLib.file_test(GLib.build_filenamev([GLib.get_home_dir(), '.config', 'no-blank-30hz']), GLib.FileTest.EXISTS);
}

export class BlankRefresh {
    constructor() {
        this.epoch = 0;
        this.pending = Promise.resolve();
        this.saved = null;
        this.changedAt = GLib.get_monotonic_time();
        this.signal = Gio.DBus.session.signal_subscribe(DEST, IFACE, 'MonitorsChanged', PATH, null,
            Gio.DBusSignalFlags.NONE, () => {
                this.changedAt = GLib.get_monotonic_time();
                // Query after the signal. Our own mode change is harmless; a different
                // topology/configuration triggers a single best-effort restore.
                if (this.saved && !this.setting)
                    this.queue(async () => {
                        if (!this.saved) return;
                        try { plan(await state(), this.saved.oldId, this.saved); }
                        catch (e) { await this.restoreNow(); }
                    });
            });
        this.modeSignal = Main.sessionMode.connect('updated', () => this.cancel());
    }
    queue(fn) {
        pipeline = pipeline.then(fn).catch(e => console.warn(`idle-blank 30Hz: ${e.message}`));
        return pipeline;
    }
    start(isStillBlank) {
        this.cancelTimer();
        const epoch = ++this.epoch;
        this.timer = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 5, () => {
            this.timer = 0;
            this.queue(async () => {
                const eligible = () => epoch === this.epoch && !disabled() && !this.saved &&
                    GLib.get_monotonic_time() - this.changedAt >= QUIET_US;
                if (!eligible()) return;
                const firstBlank = await isStillBlank();
                if (!eligible() || !firstBlank) return;
                const current = await state();
                if (!eligible()) return;
                const p = plan(current);
                const stillBlank = await isStillBlank();
                if (!eligible() || !stillBlank || p.oldId === p.lowId) return;
                // Save before issuing the request: a timeout can leave its outcome unknown.
                this.saved = p;
                this.setting = true;
                try {
                    await apply(p, p.lowId);
                    console.log(`idle-blank 30Hz: temporary ${p.oldId} -> ${p.lowId}, serial ${p.serial}`);
                } catch (e) {
                    console.warn(`idle-blank 30Hz: set failed: ${e.message}`);
                    await this.restoreNow();
                    return;
                } finally { this.setting = false; }
                try {
                    // A hotplug can occur while the call is in flight, when signals
                    // are deliberately suppressed; recheck before leaving it set.
                    const current = await state();
                    if (epoch !== this.epoch) { await this.restoreNow(); return; }
                    plan(current, p.oldId, p);
                    const stillBlank = await isStillBlank();
                    if (epoch !== this.epoch || !stillBlank) await this.restoreNow();
                } catch (e) {
                    console.warn(`idle-blank 30Hz: post-set check: ${e.message}`);
                    await this.restoreNow();
                }
            });
            return GLib.SOURCE_REMOVE;
        });
    }
    cancelTimer() {
        if (this.timer) GLib.source_remove(this.timer);
        this.timer = 0;
    }
    cancel() {
        ++this.epoch;
        this.cancelTimer();
        return this.queue(() => this.restoreNow());
    }
    async restoreNow() {
        const saved = this.saved;
        if (!saved) return;
        // One attempt only. A fresh serial avoids replaying a stale configuration.
        this.saved = null;
        try {
            const s = await state();
            const panel = s[1].find(m => JSON.stringify(m[0]) === JSON.stringify(saved.spec));
            const current = panel ? panel[1].filter(m => m[6]['is-current']) : [];
            if (current.length === 1 && current[0][0] === saved.oldId) return;
            const p = restorePlan(s, saved);
            this.setting = true;
            await apply(p, saved.oldId);
            console.log(`idle-blank 30Hz: restored ${saved.oldId} (original serial ${saved.serial})`);
        } catch (e) {
            console.warn(`idle-blank 30Hz: restore failed; check display settings: ${e.message}`);
        } finally { this.setting = false; }
    }
    destroy() {
        const result = this.cancel();
        Gio.DBus.session.signal_unsubscribe(this.signal);
        Main.sessionMode.disconnect(this.modeSignal);
        return result;
    }
}
