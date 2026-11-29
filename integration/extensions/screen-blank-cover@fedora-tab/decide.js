// Pure helpers for sleepflow.js (no GNOME imports, unit tested with plain gjs: tests/run.js).

// What one physical power press does in the normal-desktop flow.
// s.overlay: the screen-blank black overlay is up (book cover / fallback)
// s.dark: a lock-screen lightbox is visible (black or AOD dim), or a wake is in progress
// s.recentWake: the screen was woken by input within the last ~0.5 s (this press already woke it)
// s.shieldUp: the lock screen is up (locked or active)
// s.lockArmed: /run/fedora-lock-ready exists (fake_gdm + password: locking is safe)
export function powerDecision(s) {
    if (s.overlay)
        return 'unblank';
    if (s.dark)
        return 'wake';
    if (s.recentWake)
        return 'none';
    if (s.shieldUp)
        return 'fade';
    if (s.lockArmed)
        return 'lock';
    return 'overlay';
}

// Clamp a value read from a tunable file.
export function clampInt(text, dflt, lo, hi) {
    const v = parseInt(String(text ?? '').trim(), 10);
    if (!Number.isFinite(v))
        return dflt;
    return Math.min(hi, Math.max(lo, v));
}
