#!/usr/bin/python3
"""Use Mutter's existing display API; never edit calibration or GSettings."""
import argparse, time

def plan(state, action):
    serial, monitors, logicals, props = state
    by_spec = {tuple(spec): (modes, mp) for spec, modes, mp in monitors}
    chosen = []
    for x, y, scale, transform, primary, specs, lp in logicals:
        configs = []
        for spec in specs:
            modes, mp = by_spec[tuple(spec)]
            if action == 'internal-only' and not mp.get('is-builtin', False):
                continue
            current = [mode for mode in modes if mode[6].get('is-current', False)]
            if len(current) != 1:
                raise ValueError('expected one current mode for ' + spec[0])
            configs.append((spec[0], current[0][0], {}))
        if configs:
            chosen.append((x, y, scale, transform, primary, configs))
    if action == 'internal-only':
        if len(chosen) != 1 or len(chosen[0][5]) != 1:
            raise ValueError('refusing ambiguous built-in display configuration')
        _, _, scale, transform, _, configs = chosen[0]
        chosen = [(0, 0, scale, transform, True, configs)]
    if not chosen:
        raise ValueError('refusing to turn off all displays')
    return serial, chosen, props.get('layout-mode', 1)

def main():
    from gi.repository import Gio, GLib
    ap = argparse.ArgumentParser()
    ap.add_argument('action', choices=['internal-only', 'reapply', 'inspect'])
    args = ap.parse_args()
    if args.action == 'internal-only':
        from pathlib import Path
        Path('/tmp/.gnome-dp-exit').touch()
    proxy = Gio.DBusProxy.new_for_bus_sync(Gio.BusType.SESSION,
        Gio.DBusProxyFlags.DO_NOT_LOAD_PROPERTIES, None,
        'org.gnome.Mutter.DisplayConfig', '/org/gnome/Mutter/DisplayConfig',
        'org.gnome.Mutter.DisplayConfig', None)
    def state():
        return proxy.call_sync('GetCurrentState', None, Gio.DBusCallFlags.NONE, 3000, None).unpack()
    initial = state()
    serial, configs, layout = plan(initial, args.action if args.action != 'inspect' else 'reapply')
    print('native display state:', repr(configs), flush=True)
    if args.action == 'inspect': return
    if args.action == 'internal-only' and len(initial[2]) == 1 and len(initial[2][0][5]) == 1:
        spec = initial[2][0][5][0]
        if any(tuple(m[0]) == tuple(spec) and m[2].get('is-builtin') for m in initial[1]):
            print('external output already inactive', flush=True); return
    proxy.call_sync('ApplyMonitorsConfig',
        GLib.Variant('(uua(iiduba(ssa{sv}))a{sv})',
                     (serial, 1, configs, {'layout-mode': GLib.Variant('u', layout)})),
        Gio.DBusCallFlags.NONE, 8000, None)
    if args.action == 'internal-only':
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            current = state()
            _, active, _ = plan(current, 'reapply')
            names = [c[0] for logical in active for c in logical[5]]
            expected = [c[0] for logical in configs for c in logical[5]]
            if names == expected:
                print('verified: only built-in output active', flush=True); return
            time.sleep(.2)
        raise RuntimeError('external output did not deactivate')
    print('native layout reapplied temporarily; no preferences written', flush=True)

if __name__ == '__main__': main()
