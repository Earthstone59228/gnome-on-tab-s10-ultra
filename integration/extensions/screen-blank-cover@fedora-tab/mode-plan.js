// Pure helpers for the Mutter DisplayConfig wire shape. Fail closed on ambiguity.
export function plan(state, targetId = null, expected = null) {
    const [serial, monitors, logical, props] = state;
    if (monitors.length !== 1 || logical.length !== 1)
        throw new Error('multiple or missing connected monitors');
    const [spec, modes, monitorProps] = monitors[0];
    const [x, y, scale, transform, primary, members] = logical[0];
    if (!monitorProps['is-builtin'] || members.length !== 1 ||
        JSON.stringify(members[0]) !== JSON.stringify(spec))
        throw new Error('built-in monitor layout is ambiguous');
    const current = modes.filter(m => m[6]['is-current'] === true);
    if (current.length !== 1)
        throw new Error('current mode is ambiguous');
    const before = current[0];
    if (expected && (JSON.stringify(spec) !== JSON.stringify(expected.spec) ||
        x !== expected.x || y !== expected.y || scale !== expected.scale ||
        transform !== expected.transform || primary !== expected.primary ||
        before[0] !== expected.lowId))
        throw new Error('configuration changed; refusing to overwrite it');
    let target;
    if (targetId !== null) {
        target = modes.find(m => m[0] === targetId);
    } else {
        target = modes.find(m => m[1] === before[1] && m[2] === before[2] &&
            Math.abs(m[3] - 30) < 0.1 && !m[6]['is-interlaced'] &&
            (m[6]['refresh-rate-mode'] ?? 'fixed') === 'fixed' &&
            m[5].some(s => Math.abs(s - scale) < 0.00001));
    }
    if (!target || target[1] !== before[1] || target[2] !== before[2] ||
        !target[5].some(s => Math.abs(s - scale) < 0.00001))
        throw new Error('compatible target mode unavailable');
    const monitorSettings = {};
    if ('is-underscanning' in monitorProps)
        monitorSettings.underscanning = ['b', monitorProps['is-underscanning']];
    if ('color-mode' in monitorProps)
        monitorSettings['color-mode'] = ['u', monitorProps['color-mode']];
    // Preserve current layout mode only when Mutter allows specifying it.
    const globalSettings = {};
    if (props['supports-changing-layout-mode'] && 'layout-mode' in props)
        globalSettings['layout-mode'] = ['u', props['layout-mode']];
    return {serial, spec, x, y, scale, transform, primary, oldId: before[0],
        lowId: target[0], monitorSettings, globalSettings};
}

// Rebuild the current layout with only our panel's mode replaced. Connected but
// inactive monitors stay inactive; active external monitors retain their modes.
export function restorePlan(state, saved) {
    const [serial, monitors, logical, props] = state;
    const panel = monitors.filter(m => JSON.stringify(m[0]) === JSON.stringify(saved.spec));
    if (panel.length !== 1 || !panel[0][2]['is-builtin']) throw new Error('original panel unavailable');
    const configurations = [];
    let found = false;
    for (const [x, y, scale, transform, primary, members] of logical) {
        const output = [];
        for (const spec of members) {
            const matches = monitors.filter(m => JSON.stringify(m[0]) === JSON.stringify(spec));
            if (matches.length !== 1) throw new Error('monitor membership ambiguous');
            const [_, modes, mp] = matches[0];
            const current = modes.filter(m => m[6]['is-current'] === true);
            if (current.length !== 1) throw new Error('current mode ambiguous');
            let id = current[0][0];
            if (JSON.stringify(spec) === JSON.stringify(saved.spec)) {
                if (members.length !== 1 || x !== saved.x || y !== saved.y || scale !== saved.scale ||
                    transform !== saved.transform || primary !== saved.primary || id !== saved.lowId)
                    throw new Error('panel configuration changed');
                const old = modes.find(m => m[0] === saved.oldId);
                if (!old || old[1] !== current[0][1] || old[2] !== current[0][2] ||
                    !old[5].some(s => Math.abs(s - scale) < 0.00001)) throw new Error('old mode unavailable');
                id = saved.oldId;
                found = true;
            }
            const settings = {};
            if ('is-underscanning' in mp) settings.underscanning = ['b', mp['is-underscanning']];
            if ('color-mode' in mp) settings['color-mode'] = ['u', mp['color-mode']];
            output.push([spec[0], id, settings]);
        }
        configurations.push([x, y, scale, transform, primary, output]);
    }
    if (!found) throw new Error('original panel is not active');
    const globalSettings = {};
    if (props['supports-changing-layout-mode'] && 'layout-mode' in props)
        globalSettings['layout-mode'] = ['u', props['layout-mode']];
    return {serial, configurations, globalSettings};
}
