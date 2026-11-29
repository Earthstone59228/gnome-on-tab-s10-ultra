#!/bin/bash
# gnome-shell-session-runner.sh — GNOME Shell (mutter 50.4) session inside the
# Fedora chroot, launched by /data/local/tmp/fedora-session-gnome-shell.sh as
# u:r:untrusted_app:s0.
#
# Pass 1 (UDEV_NS_ENTERED unset): enter a private mount namespace, give it its own
# /dev/input and /dev/dri tmpfs with mknod'd nodes (eudev in here must never touch
# the real /dev — see fedora-native/03), bind binderfs, start udevd and the input
# hotplug loop, then re-exec this script. Pass 2: session + system D-Bus,
# fake_logind.py (org.freedesktop.login1), peripherals, then gnome-shell.
#
# Pieces this depends on (sources in artifacts/defex-off/):
#   - gnome_gbm_shim.so: replaces libgbm for mutter (AHardwareBuffer-backed
#     gbm_surface, EGL platform reroute, env scrub for spawned apps)
#   - liboutline-atomics-shim.so: 4 outline-atomics symbols the hybris'd Mali
#     blob needs from glibc (driver-build/04)
#   - fake_logind.py: TakeDevice/ReleaseDevice + DRM master for mutter
# Full bring-up history: fedora-native/driver-build/02 and 10.
if [ -z "$UDEV_NS_ENTERED" ]; then
	# 2026-09-27: pass 1 inherits Android's PATH (no /usr/bin) -> "mv: command not found", so this log
	# rotation never ran and gnome-shell-attempt.log grew to 465 MB since 09-20.
	export PATH=/usr/local/bin:/usr/bin:/usr/sbin
	# Pass 1 only: keep one previous copy of each session log (the old append-forever
	# gnome-shell-attempt.log reached 465 MB / 4.3 M lines of per-frame debug output).
	for f in /gnome-shell-attempt.log /fake-logind.log /dbus-system.log /fake-sessionmanager.log /fake-bluetooth.log /android-camera-node.log /android-mic-node.log /android-autobrightness.log /gsd-*.log; do
		case "$f" in *.prev) continue;; esac
		[ -s "$f" ] && mv -f "$f" "$f.prev"
	done
	# 2026-09-27: runtime S Pen rotation rule from a previous session (pen_rotate.py) must not apply at start
	rm -f /run/udev/rules.d/92-spen-rotation.rules
	export UDEV_NS_ENTERED=1
	exec /usr/bin/unshare --mount --propagation unchanged /bin/bash -c '
		export PATH=/usr/local/eudev/bin:/usr/bin:/usr/sbin
		[ ! -e /usr/local/etc/tab-scripts-mount ] || mount --make-rslave / || exit 1
		mount --make-rprivate /dev
		# 2026-10-15 non-root: session-made mounts under /run (gvfs FUSE ...) must not propagate into the Android init
		# namespace (audit F4); slave still receives host-side binds (supervisor drive binds). Opt-in only.
		[ -e /usr/local/etc/session-nonroot ] && mount --make-rslave /run
		mount -t tmpfs tmpfs /dev/input
		mount -t tmpfs tmpfs /dev/dri
		mknod /dev/input/event0 c 13 64
		mknod /dev/input/event1 c 13 65
		mknod /dev/input/event2 c 13 66
		mknod /dev/input/event3 c 13 67
		mknod /dev/input/event4 c 13 68
		mknod /dev/input/event5 c 13 69
		mknod /dev/input/event6 c 13 70
		mknod /dev/input/event7 c 13 71
		mknod /dev/input/event8 c 13 72
		mknod /dev/input/event9 c 13 73
		mknod /dev/input/event10 c 13 74
		mknod /dev/input/event11 c 13 75
		mknod /dev/input/event12 c 13 76
		mknod /dev/input/event13 c 13 77
		mknod /dev/input/event14 c 13 78
		mknod /dev/input/event15 c 13 79
		mknod /dev/input/event16 c 13 80
		# 2026-09-24: the Book Cover Keyboard enumerates as event17 (past the static
		# list) so its node was missing from this private /dev. Add a node for every
		# event device the kernel lists at session start (event N = minor 64+N).
		for d in /sys/class/input/event*; do n=${d##*event}; [ -e /dev/input/event$n ] || mknod /dev/input/event$n c 13 $((64 + n)); done
		mknod /dev/dri/card0 c 226 0
		# 2026-11-25 URGENT reboot fix (ticket tablet-upload-dialog-reboot-URGENT-2026-11-25): hide /dev/udmabuf from the
		# session so GTK4/glycin cannot wrap memfd pages into dma-bufs (GKI 6.1 udmabuf + Mali import -> Bad page cache
		# still mapped when deleted -> page freelist corruption -> kernel panic). Undo: delete these 5 lines.
		: > /run/.udmabuf-blocked; chmod 000 /run/.udmabuf-blocked
		mount --bind /run/.udmabuf-blocked /dev/udmabuf || echo "$(date) runner: udmabuf block FAILED" >> /gnome-shell.log
		# 2026-11-25 Steam Input: PRIVATE /dev/uinput for this session only (Android keeps its own system:net_bt_admin node,
		# used by Android BT HID). Steam creates its virtual gamepad here; 93-session-gamepads.rules (eudev dir) makes
		# gamepad event nodes (not keyboards) readable by aid_usb. Undo: delete these 6 lines + that rules file.
		mkdir -p /run/session-dev && mount -t tmpfs -o size=16k,mode=755 sessdev /run/session-dev && \
		mknod /run/session-dev/uinput c 10 223 && chown root:1018 /run/session-dev/uinput && chmod 660 /run/session-dev/uinput && \
		mount --bind /run/session-dev/uinput /dev/uinput || echo "$(date) runner: session uinput FAILED" >> /gnome-shell.log
		[ -e /usr/local/etc/session-nonroot ] && /bin/sh /usr/local/libexec/tablet-sec/d5-device-access.sh
		# 2026-09-18 night finding: attempt #5 (strace -f) showed a Mali/MTK
		# vendor GED thread stuck in an infinite 1s retry loop trying to
		# reach Android binder ("Could not connect socket at path" /
		# "Waiting 1s on context object(s)"), holding up the WHOLE compositor
		# forever (every other thread just waits on it) — this, not a KMS/
		# fencing issue, is why "Queue mode set" was the last log line.
		# /dev/binderfs is its own separate mount on the real Android side
		# (`binder /dev/binderfs binder ...`), which the chroot plain
		# (non-recursive) `mount -o bind /dev "$R/dev"` in fedora-enter.sh
		# never reliably captures — same root cause class as the earlier
		# /dev/input findings, different subsystem. Fix: mknod the binder
		# devices directly. FIRST ATTEMPT (raw mknod matching the real
		# major:minor, same technique as /dev/dri and /dev/input above)
		# FAILED live: "Binder driver /dev/binder could not be opened.
		# Error: 6 (No such device or address)" — binderfs is NOT a
		# simple global-singleton chrdev like DRM/evdev; each binderfs
		# MOUNT INSTANCE gets its own dynamically-registered minor
		# range, so a bare mknod with a matching number fails to
		# resolve to a valid open target from a different mount
		# context (ENXIO).
		# REAL fix, live-verified working (open() returns a valid fd):
		# bind-mount the actual binderfs directory itself.
		mount --bind /dev/binderfs /dev/binderfs
		udevd &
		sleep 1
		udevadm trigger --subsystem-match=input --subsystem-match=drm
		udevadm settle --timeout=10
		echo "$(date) runner(gnome-shell): udev namespace ready" >> /gnome-shell-attempt.log
		# 2026-09-25 input hotplug (cover keyboard attached mid-session). A device
		# that appears after start gets an eventN with no node in this private
		# /dev/input tmpfs, so mutter/libinput (via fake_logind TakeDevice, which
		# opens /dev/input/eventN by path) fails the open on the first "add" and
		# never retries. Poll sysfs; for any eventN lacking a node: mknod it (N ->
		# minor 64+N, private tmpfs only), wait for udevd to finish its first pass
		# (db file c13:<minor>), then re-send an "add" for that ONE device so
		# libinput retries the open. Only fires for a node created here, and only
		# touches this namespace tmpfs copy (never the real /dev node).
		(
			while :; do
				for d in /sys/class/input/event*; do
					[ -e "$d" ] || continue
					n=${d##*event}
					[ -e /dev/input/event$n ] && continue
					mknod /dev/input/event$n c 13 $((64 + n)) || continue
					i=0
					while [ ! -e /run/udev/data/c13:$((64 + n)) ] && [ $i -lt 15 ]; do sleep 0.2; i=$((i + 1)); done
					udevadm trigger --action=add --sysname-match=event$n
					echo "$(date) runner(gnome-shell): hotplug event$n node created + add re-sent (db wait ${i}x0.2s)" >> /gnome-shell-attempt.log
				done
				sleep 1
			done
		) &
		exec /bin/bash /root/gnome-shell-session-runner.sh
	'
fi

export PATH=/usr/local/bin:/usr/bin:/usr/sbin TMPDIR=/tmp HOME=/root LANG=C.utf8
export XDG_CURRENT_DESKTOP=GNOME XDG_SESSION_DESKTOP=gnome XDG_SESSION_TYPE=wayland
export XDG_RUNTIME_DIR=/run/xdg

# ---- 2026-10-15 NON-ROOT SESSION --------------------------------------------------------------------------------
# Opt-in: only when /usr/local/etc/session-nonroot exists (Android side: touch /data/fedora/usr/local/etc/session-nonroot).
# Without the flag nothing below runs and the session is byte-for-byte the old all-root one.
# Split: the infrastructure (udevd, system bus, fake_logind, fake_gdm, polkit/upower/NM/wpa_supplicant, the fake_*
# Android bridges, input_janitor/panic_chord) stays root because it opens /dev nodes, writes sysfs/uinput and talks to
# Android. Everything a user or a downloaded program touches (session bus, gnome-shell/mutter, Xwayland, gsd-*,
# pipewire stack, every app) runs as uid 41000 "tab" with only gid 3003 (Android inet) + 1023 (media_rw, FedoraShared),
# no capabilities and NoNewPrivs. Root helpers reach the user session bus through <allow user="root"/> in
# /etc/dbus-1/session-local.conf. Revert: remove the flag file.
NR=0; AU=""; NR_UID=; NR_PULSE=
if [ -e /usr/local/etc/session-nonroot ]; then
	NR_UID=41000
	if [ "$(stat -c %u:%g:%a /root 2>/dev/null)" = "0:41000:1770" ] && [ "$(getent passwd tab | cut -d: -f6)" = /root ] && [ -f /etc/dbus-1/session-local.conf ] && [ -x /usr/bin/setpriv ]; then
		NR=1
		export HOME=/var/lib/root-home PYTHONNOUSERSITE=1 XDG_RUNTIME_DIR=/run/root-xdg
		install -d -m 0700 -o 0 -g 0 /run/root-xdg /var/lib/root-home
		AU="/usr/bin/setpriv --reuid=$NR_UID --regid=$NR_UID --groups=10,18,1018,3003,1023 --inh-caps=-all /usr/bin/env -u PYTHONNOUSERSITE HOME=/root USER=tab LOGNAME=tab XDG_RUNTIME_DIR=/run/xdg"
		export AU NR_UID
		# audit F2 (user-approved 2026-10-15): this Android kernel has the link protections OFF, so root steps in
		# user-writable dirs (/tmp markers, /run/xdg) could be redirected by a planted symlink/hardlink. Record the
		# old values once, then turn them on (runtime only; reverts on reboot or with nonroot-revert.sh).
		# protected_regular/fifos stay as they are: they also bind root and could break root helpers appending to /tmp files.
		mkdir -p /var/lib/nonroot
		for _n in protected_symlinks protected_hardlinks; do
			[ -w /proc/sys/fs/$_n ] || continue
			[ -f /var/lib/nonroot/sysctl.$_n.orig ] || cat /proc/sys/fs/$_n > /var/lib/nonroot/sysctl.$_n.orig
			echo 1 > /proc/sys/fs/$_n
		done
		echo "$(date) runner(gnome-shell): fs.protected_symlinks=$(cat /proc/sys/fs/protected_symlinks) protected_hardlinks=$(cat /proc/sys/fs/protected_hardlinks)" >> /gnome-shell-attempt.log
		# audit F5: the supervisor only reaps by name/pgrp. Anything still running as the session uid from an earlier
		# session (setsid'd daemons, apps, ssh logins) is killed BEFORE root touches any user-writable path below.
		for _p in /proc/[0-9]*; do
			[ "$(stat -c %u "$_p" 2>/dev/null)" = "$NR_UID" ] && kill -9 "${_p#/proc/}" 2>/dev/null
		done
		sleep 0.5
		# libpulse refuses to use a runtime dir owned by another uid, even for root; the root helpers that talk to the
		# user's pipewire-pulse (android_mic_node, camera node) get the socket path explicitly (verified: works)
		NR_PULSE="PULSE_SERVER=unix:/run/xdg/pulse/native"
		export ANDROID_MIC_PACTL_PREFIX="$AU" ANDROID_MIC_FIFO=/run/xdg/android-mic.fifo
		# fresh runtime dir owned by the session uid (stale root-owned sockets/locks from earlier all-root sessions would
		# otherwise block it; a stale gvfs FUSE mount first)
		if grep -q ' /run/xdg/gvfs ' /proc/self/mounts && [ ! -L /run/xdg/gvfs ]; then umount -l /run/xdg/gvfs 2>/dev/null; fi
		rm -rf --one-file-system /run/xdg
		mkdir -p /run/xdg && chown "$NR_UID:$NR_UID" /run/xdg && chmod 700 /run/xdg
		# stale root-owned X11 sockets/locks (sticky /tmp: the session uid could not remove them)
		rm -f /tmp/.X*-lock /tmp/.X11-unix/X* 2>/dev/null
		[ -L /tmp/.X11-unix ] && rm -f /tmp/.X11-unix
		mkdir -p /tmp/.X11-unix; chmod 1777 /tmp/.X11-unix
		# gsettings/dconf must hit the session uid's database, not root's
		gsettings() { $AU /usr/bin/gsettings "$@"; }
		# supervisor sets the panel refresh rate in /root/.config/monitors.xml, which no longer exists in this mode:
		# do the same single-rate edit on the session user's copy (same condition as the supervisor)
		MXU=/root/.config/monitors.xml
		case "$(cat /sys/class/lcd/panel/vrr 2>/dev/null)" in "120 "*) NR_HZ=120;; *) NR_HZ=60;; esac
		# audit F3: edit as the session uid (the directory is user-controlled; never as root, no chown)
		if $AU /usr/bin/test -f "$MXU" && [ "$($AU /usr/bin/grep -c "<rate>" "$MXU")" = 1 ]; then
			$AU /usr/bin/sed -i "s|<rate>[0-9.]*</rate>|<rate>$NR_HZ.000</rate>|" "$MXU"
		fi
		echo "$(date) runner(gnome-shell): NON-ROOT session, uid $NR_UID, gids 3003,1023,18(dialout),1018(aid_usb), panel ${NR_HZ} Hz in monitors.xml" >> /gnome-shell-attempt.log
	else
		echo "$(date) runner(gnome-shell): ABORT non-root prerequisites missing" >> /gnome-shell-attempt.log
		exit 1
	fi
fi
# ---------------------------------------------------------------------------------------------------------------

# Phase4 D3: only a root-owned mountpoint; never execute share content as root.
if [ -f /usr/local/etc/tab-scripts-mount ]; then
    if [ -d /root/scripts ] && [ ! -L /root/scripts ] && [ "$(stat -c %u /root/scripts)" = 0 ] && [ -d /mnt/android-share/tab-scripts ]; then
        mount --bind /root/scripts /root/scripts && mount --make-private /root/scripts || exit 1
        mount --bind /mnt/android-share/tab-scripts /root/scripts && mount -o remount,bind,nosuid,nodev,noexec /root/scripts || exit 1
        echo "$(date) tab-scripts mount: $(findmnt -no OPTIONS /root/scripts)" >> /gnome-shell-attempt.log
    else
        echo "$(date) tab-scripts mount skipped: invalid root-owned mountpoint/source" >> /gnome-shell-attempt.log
    fi
fi

# 2026-09-20: app-drawer-empty fix (driver-build/02's "REAL root cause" section).
# GLib's documented G_RESOURCE_OVERLAYS mechanism (since 2.50, confirmed present
# in this device's libgio-2.0.so via `strings`, and confirmed live via a
# standalone offline test — Gio.resources_lookup_data() returns the overlay
# content, sibling resources unaffected) swaps just this one compiled-in JS
# module for our patched copy on disk — NOT a libshell-18.so binary patch. Falls
# back to the untouched built-in copy if the overlay file is ever missing, so a
# bad push here fails safe. Patch: harden _translatePreviousPageIcons/
# _translateNextPageIcons's guards so an invalid this._currentPage (which a
# single-page app grid + touch swipe can produce via a real, source-verified
# upstream SwipeTracker bug) can't reach getItemsAtPage(NaN) and throw mid-
# _syncPageIndicators, which used to abort before the icon-translationX reset
# ran and left icons stuck off-screen.
#
# 2026-09-20, same evening: THE REAL primary cause of the empty/grey app grid
# (confirmed live via temporary instrumentation: Shell.AppSystem.get_installed()
# correctly returns 69 apps, but zero survive AppDisplay._loadApps()'s own
# filter). misc/parentalControlsManager.js's shouldShowApp() hides EVERY app
# until this._initialized becomes true, which only happens after a REAL D-Bus
# call to malcontent's parental-controls service succeeds -- and on failure,
# upstream's catch block logs an error and `return`s WITHOUT ever setting
# this._initialized, permanently blocking 100% of apps. This chroot has no
# malcontent/AccountsService D-Bus stack at all, so this catch fires every
# single session. Fix: treat an unreachable parental-controls service the
# same as the already-handled "globally disabled" case elsewhere in the same
# file (fail open, not closed).
export G_RESOURCE_OVERLAYS="/org/gnome/shell/ui/appDisplay.js=/usr/local/share/gnome-shell-fixes/ui/appDisplay.js:/org/gnome/shell/misc/parentalControlsManager.js=/usr/local/share/gnome-shell-fixes/misc/parentalControlsManager.js"
export G_RESOURCE_OVERLAYS="$G_RESOURCE_OVERLAYS:/org/gnome/shell/ui/extensionSystem.js=/usr/local/share/gnome-shell-fixes/ui/extensionSystem.js"
# 2026-09-27: brightness changes fade over ~250 ms (like Android) instead of jumping. Overlay of
# misc/brightnessManager.js (base byte-identical to gnome-shell 50.4); each fade step goes through mutter itself,
# so the P.1 feedback loop cannot come back. Opt-out: /usr/local/etc/no-brightness-ramp
if [ -f /usr/local/share/gnome-shell-fixes/misc/brightnessManager.js ] && [ ! -e /usr/local/etc/no-brightness-ramp ]; then
	G_RESOURCE_OVERLAYS="$G_RESOURCE_OVERLAYS:/org/gnome/shell/misc/brightnessManager.js=/usr/local/share/gnome-shell-fixes/misc/brightnessManager.js"
fi
# 2026-10-05: full on-screen keyboard (Esc/F1-F12, Ctrl/Alt/Super latches, arrows, Fn level with media keys + Home/End/PgUp/PgDn).
# Overlays: ui/keyboard.js (base = gnome-shell 50.4 + modifiers for key-code keys, wider/taller 6-row layout) and the us +
# us-extended OSK layouts. Opt-out (stock keyboard): touch /usr/local/etc/no-full-osk
if [ -f /usr/local/share/gnome-shell-fixes/ui/keyboard.js ] && [ -f /usr/local/share/gnome-shell-fixes/osk-layouts/us.json ] && [ ! -e /usr/local/etc/no-full-osk ]; then
	G_RESOURCE_OVERLAYS="$G_RESOURCE_OVERLAYS:/org/gnome/shell/ui/keyboard.js=/usr/local/share/gnome-shell-fixes/ui/keyboard.js:/org/gnome/shell/osk-layouts/us.json=/usr/local/share/gnome-shell-fixes/osk-layouts/us.json:/org/gnome/shell/osk-layouts/us-extended.json=/usr/local/share/gnome-shell-fixes/osk-layouts/us-extended.json"
fi

# audit 2026-10-06: folders apps create in FedoraShared came out 755 (umask 022), so the Android side could not write
# into them. Set BEFORE the session bus starts: session.conf has <keep_umask/>, so D-Bus-activated apps (Nautilus,
# Console, portals) inherit the bus's umask. Opt-out: touch /usr/local/etc/no-shared-umask
[ -e /usr/local/etc/no-shared-umask ] || umask 002
if [ "$NR" = 0 ] && [ "$(stat -c %u /run/xdg 2>/dev/null)" = 41000 ]; then
    for _p in /proc/[0-9]*; do [ "$(stat -c %u "$_p" 2>/dev/null)" = 41000 ] && kill -9 "${_p#/proc/}" 2>/dev/null; done
    mountpoint -q /run/xdg/gvfs && umount -l /run/xdg/gvfs
    rm -rf --one-file-system /run/xdg
fi
mkdir -p /run/xdg /tmp/.X11-unix /run/dbus
[ "$NR" = 1 ] || chmod 700 /run/xdg
chmod 1777 /tmp/.X11-unix
[ "$NR" = 1 ] && chown "$NR_UID:$NR_UID" /run/xdg

# Session bus (dconf, portals, gnome-shell's own session-level D-Bus calls).
if [ "$NR" = 1 ]; then
	# session bus owned by the session uid (root helpers are admitted by session-local.conf)
	eval "$($AU /usr/bin/dbus-launch --sh-syntax 2>/dev/null)"
else
	eval "$(dbus-launch --sh-syntax 2>/dev/null)"
fi
echo "$(date) runner(gnome-shell): session bus at $DBUS_SESSION_BUS_ADDRESS" >> /gnome-shell-attempt.log

# System bus (fake_logind.py registers org.freedesktop.login1 here — mutter's
# meta-launcher.c/meta-device-pool.c only ever talk to logind over the system
# bus, never the session bus).
rm -f /run/dbus/system_bus_socket
dbus-daemon --system --nofork --nopidfile >> /dbus-system.log 2>&1 &
for i in $(seq 1 20); do [ -S /run/dbus/system_bus_socket ] && break; sleep 0.2; done
echo "$(date) runner(gnome-shell): system bus socket present: $([ -S /run/dbus/system_bus_socket ] && echo yes || echo NO)" >> /gnome-shell-attempt.log

# fake_logind.py — must own org.freedesktop.login1 before gnome-shell starts.
if [ "$NR" = 1 ]; then
	FAKE_LOGIND_ALLOW_UID=$NR_UID python3 /usr/local/bin/fake_logind.py >> /fake-logind.log 2>&1 &
else
	python3 /usr/local/bin/fake_logind.py >> /fake-logind.log 2>&1 &
fi
FAKELOGIND_PID=$!
for i in $(seq 1 30); do
	gdbus call --system --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
		--method org.freedesktop.DBus.GetNameOwner org.freedesktop.login1 >/dev/null 2>&1 && break
	sleep 0.2
done
echo "$(date) runner(gnome-shell): fake_logind.py pid=$FAKELOGIND_PID, org.freedesktop.login1 owned: $(gdbus call --system --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus --method org.freedesktop.DBus.GetNameOwner org.freedesktop.login1 2>&1)" >> /gnome-shell-attempt.log

# Lock screen (2026-09-27). gnome-shell unlocks only through GDM (UserVerifier); fake_gdm.py serves that and checks
# the root password in /etc/shadow. The lock is armed ONLY when fake_gdm owns org.gnome.DisplayManager AND root has a
# real password hash (set with: passwd root, inside the chroot). Otherwise the lock screen stays disabled exactly as
# before (a lock without a way to answer it would be a lock-out). Power button then locks; auto-lock on idle stays off.
# 2026-11-29 lockfix: the password is the only way to unlock; the panic chord still returns to Android.
# Two shell overlays close the D-Bus unlock bypass: ui/shellDBus.js refuses org.gnome.ScreenSaver.SetActive(false)
# while locked, and ui/unlockDialog.js unlocks only after the shell's own GDM verifier reports success. Both are copies
# of one gnome-shell version (LOCKFIX_BASE). If either is missing or the shell version differs, the lock stays
# disabled: one overlay alone is either a bypass or a lock-out. Opt-out: /usr/local/etc/no-lock-screen
# Upgrade cleanup: earlier installs shipped a recovery-code unlock. Remove its script and data on every start.
rm -f /usr/local/bin/fake-gdm-recovery /etc/fake-gdm/recovery /run/fake-gdm/recover /run/fake-gdm/recover.tmp
rmdir /etc/fake-gdm 2>/dev/null || true
rm -f /run/fedora-lock-ready
LOCK_READY=0
LOCKFIX_BASE=50.5
LOCKFIX_DIR=/usr/local/share/gnome-shell-fixes/ui
LOCKFIX_OK=0
if [ -f "$LOCKFIX_DIR/shellDBus.js" ] && [ -f "$LOCKFIX_DIR/unlockDialog.js" ] && \
	[ "$(env -u LD_PRELOAD -u LD_LIBRARY_PATH gnome-shell --version 2>/dev/null)" = "GNOME Shell $LOCKFIX_BASE" ] && \
	grep -q "fedora-tab lockfix" "$LOCKFIX_DIR/shellDBus.js" && grep -q "fedora-tab lockfix" "$LOCKFIX_DIR/unlockDialog.js"; then
	LOCKFIX_OK=1
else
	echo "$(date) runner(gnome-shell): lock screen NOT armed: lockfix overlays missing or gnome-shell is not $LOCKFIX_BASE ($(gnome-shell --version 2>&1))" >> /gnome-shell-attempt.log
fi
if [ "$LOCKFIX_OK" = 1 ] && [ -f /usr/local/bin/fake_gdm.py ] && [ ! -e /usr/local/etc/no-lock-screen ] && grep -q "^$([ "$NR" = 1 ] && echo tab || echo root):[$]" /etc/shadow; then
	# respawned if it ever dies: a locked screen must always have its unlock service (audit F4)
	( while :; do FAKE_GDM_ALLOW_UID=${NR_UID:-} python3 /usr/local/bin/fake_gdm.py >> /fake-gdm.log 2>&1; sleep 1; done ) &
	for i in $(seq 1 40); do
		gdbus call --system --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
			--method org.freedesktop.DBus.NameHasOwner org.gnome.DisplayManager 2>/dev/null | grep -q true && { LOCK_READY=1; break; }
		sleep 0.25
	done
fi
if [ "$LOCK_READY" = 1 ] && [ -f /usr/local/share/gnome-shell-fixes/misc/loginManager.js ]; then
	export G_RESOURCE_OVERLAYS="$G_RESOURCE_OVERLAYS:/org/gnome/shell/misc/loginManager.js=/usr/local/share/gnome-shell-fixes/misc/loginManager.js"
	export G_RESOURCE_OVERLAYS="$G_RESOURCE_OVERLAYS:/org/gnome/shell/ui/shellDBus.js=$LOCKFIX_DIR/shellDBus.js:/org/gnome/shell/ui/unlockDialog.js=$LOCKFIX_DIR/unlockDialog.js"
	gsettings set org.gnome.desktop.lockdown disable-lock-screen false 2>/dev/null
	gsettings set org.gnome.desktop.screensaver lock-enabled false 2>/dev/null
	touch /run/fedora-lock-ready
	echo "$(date) runner(gnome-shell): lock screen ARMED (fake_gdm up, root password set)" >> /gnome-shell-attempt.log
else
	gsettings set org.gnome.desktop.lockdown disable-lock-screen true 2>/dev/null
	gsettings set org.gnome.desktop.screensaver lock-enabled false 2>/dev/null
	echo "$(date) runner(gnome-shell): lock screen disabled (no root password or no fake_gdm; disable-lock-screen=$(gsettings get org.gnome.desktop.lockdown disable-lock-screen 2>&1))" >> /gnome-shell-attempt.log
fi

# 2026-09-27 (screenblank): power button + book cover = pure-black screen drawn by the shell extension
# screen-blank@fedora-tab (panel stays powered: a real panel power-down detaches the pogo keyboard and crash-loops
# Android). fake_sessionmanager.py / fake_logind.py call it on the session bus. Opt-out: /usr/local/etc/no-screen-blank
SB_UUID=screen-blank-cover@fedora-tab
SB_CUR=$(gsettings get org.gnome.shell enabled-extensions 2>/dev/null)
if [ -d /usr/local/share/gnome-shell/extensions/$SB_UUID ] && [ ! -e /usr/local/etc/no-screen-blank ]; then
	case "$SB_CUR" in
	*$SB_UUID*) ;;
	""|"@as []"|"[]") gsettings set org.gnome.shell enabled-extensions "[\"$SB_UUID\"]" ;;
	*) gsettings set org.gnome.shell enabled-extensions "${SB_CUR%]}, \"$SB_UUID\"]" ;;
	esac
	gsettings set org.gnome.shell disable-user-extensions false
else
	case "$SB_CUR" in
	*$SB_UUID*) gsettings set org.gnome.shell enabled-extensions "$(echo "$SB_CUR" | sed -e "s/, *.$SB_UUID.//; s/.$SB_UUID., *//; s/.$SB_UUID.//")" ;;
	esac
fi
echo "$(date) runner(gnome-shell): screen-blank extension: enabled-extensions=$(gsettings get org.gnome.shell enabled-extensions 2>&1)" >> /gnome-shell-attempt.log

# Port sounds follow immediate kernel USB/power events, not delayed UPower state.
# Singleton lock makes session re-entry safe. Native power-plug/unplug theme
# events are disabled by user sound-theme overrides to prevent duplicate audio.
$AU /usr/bin/python3 -u /usr/local/bin/tablet-port-sounds.py >> /tmp/tablet-port-sounds.log 2>&1 &

# Start GNOME-facing peripheral services only after the private system bus and
# fake logind are live.  This gives GNOME the real battery/backlight path,
# iio-sensor-proxy, NetworkManager with its internal DHCP client, and the
# existing Android PulseAudio audio bridge as the default sink.
if [ -x /root/gnome-peripherals.sh ]; then
	/root/gnome-peripherals.sh
	peripheral_rc=$?
	echo "$(date) runner(gnome-shell): peripheral integration rc=$peripheral_rc" >> /gnome-shell-attempt.log
else
	echo "$(date) runner(gnome-shell): WARNING /root/gnome-peripherals.sh missing" >> /gnome-shell-attempt.log
fi

# 2026-09-27: GNOME Bluetooth UI backed by Android (fake org.bluez on the system bus + Rfkill on the session bus;
# no BlueZ, no /dev/rfkill). Must own both names BEFORE gnome-shell starts: the shell builds its Rfkill proxy at
# startup and hides the Bluetooth toggle unless BluetoothHasAirplaneMode. Opt-out: /usr/local/etc/no-fake-bluetooth
# 2026-11-07: fake_powerprofiles.py — GNOME power-mode toggle (net.hadess/UPower PowerProfiles) mapped to cpufreq/Mali limits.
# Default = balanced = no writes. Opt-out: touch /usr/local/etc/no-fake-powerprofiles. Rollback: *.pre-powerprofiles-20261107
if [ -f /usr/local/bin/fake_powerprofiles.py ] && [ ! -e /usr/local/etc/no-fake-powerprofiles ]; then
	python3 /usr/local/bin/fake_powerprofiles.py >> /fake-powerprofiles.log 2>&1 &
	echo "$(date) runner(gnome-shell): started fake_powerprofiles pid=$!" >> /gnome-shell-attempt.log
	# The shell builds its PowerProfiles proxy once at startup and never retries: the name must exist before it starts.
	for i in $(seq 1 40); do
		gdbus call --system --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
			--method org.freedesktop.DBus.NameHasOwner org.freedesktop.UPower.PowerProfiles 2>/dev/null | grep -q true && break
		sleep 0.25
	done
fi
if [ -f /usr/local/bin/fake_bluetooth.py ] && [ ! -e /usr/local/etc/no-fake-bluetooth ]; then
	python3 /usr/local/bin/fake_bluetooth.py >> /fake-bluetooth.log 2>&1 &
	echo "$(date) runner(gnome-shell): started fake_bluetooth pid=$!" >> /gnome-shell-attempt.log
	for i in $(seq 1 20); do
		gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
			--method org.freedesktop.DBus.NameHasOwner org.gnome.SettingsDaemon.Rfkill 2>/dev/null | grep -q true && break
		sleep 0.25
	done
fi
# 2026-11-15 run18-btauto (owner request): Linux owns Bluetooth automatically. Once per session, as root, in the
# background, after org.gnome.Shell is on the session bus (+10 s settle): /usr/local/lib/btd/bt-auto-linux runs
# bt-mode linux (all guards stay in bt-mode; Android classic BT ON is recorded and switched off, and switched back on by
# the fedora-restore.sh session-end hook). fake_bluetooth.py switches its GNOME view to btd by itself once
# /run/btd.sock answers ready. Forked here, BEFORE the hybris LD_PRELOAD below. Log: /var/log/bt-auto-linux.log.
# Gate: /usr/local/etc/bt-auto-linux (absent = nothing runs). Rollback: rm the flag, or gnome-shell-session-runner.sh.pre-run18bt
if [ -e /usr/local/etc/bt-auto-linux ] && [ -x /usr/local/lib/btd/bt-auto-linux ]; then
	(
		for i in $(seq 1 240); do
			gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
				--method org.freedesktop.DBus.NameHasOwner org.gnome.Shell 2>/dev/null | grep -q true && break
			sleep 0.5
		done
		sleep 10
		echo "$(date) runner(gnome-shell): bt-auto-linux starting (shell wait ${i}x0.5s)" >> /gnome-shell-attempt.log
		/usr/local/lib/btd/bt-auto-linux < /dev/null > /dev/null 2>&1
		echo "$(date) runner(gnome-shell): bt-auto-linux rc=$?" >> /gnome-shell-attempt.log
	) &
	echo "$(date) runner(gnome-shell): bt-auto-linux scheduled pid=$!" >> /gnome-shell-attempt.log
fi
# 2026-09-28: on-demand PipeWire camera nodes for the front and back Android cameras
# (android_camera_node.py). The front and back camera nodes are ALWAYS listed in GNOME (Snapshot, Firefox
# via xdg-desktop-portal-camera); the daemon only asks Android to turn its camera on while something is
# actually linked to one of the two nodes (a WirePlumber link count), and off again a few seconds after the
# last consumer leaves. Independent of fake_bluetooth.py; order relative to it does not matter, only that
# pipewire and wireplumber (started above by gnome-peripherals.sh) are already up. Opt-out:
# /usr/local/etc/no-android-camera-node
if [ -f /usr/local/bin/android_camera_node.py ] && [ ! -e /usr/local/etc/no-android-camera-node ]; then
	$AU env $NR_PULSE python3 /usr/local/bin/android_camera_node.py >> /android-camera-node.log 2>&1 &
	echo "$(date) runner(gnome-shell): started android_camera_node pid=$!" >> /gnome-shell-attempt.log
fi
# 2026-09-28 (doc 11 AE): Android microphone as the GNOME source android_mic (android_mic_node.py). Always listed;
# Android mic (scrcpy server as the shell uid, via android-bridge.sh mic-start) runs only while something records.
# Needs pipewire-pulse (started above by gnome-peripherals.sh). Opt-out: /usr/local/etc/no-android-mic-node
if [ -f /usr/local/bin/android_mic_node.py ] && [ ! -e /usr/local/etc/no-android-mic-node ]; then
	$AU env $NR_PULSE python3 /usr/local/bin/android_mic_node.py >> /android-mic-node.log 2>&1 &
	echo "$(date) runner(gnome-shell): started android_mic_node pid=$!" >> /gnome-shell-attempt.log
fi
# 2026-09-28 (doc 11 AG): Android/Samsung auto-brightness (android_autobrightness.py) instead of the gsd-power curve.
# Gets raw lux from fake_sensorproxy over loopback UDP, follows the GNOME Automatic Brightness toggle, sends the shell
# SetAutoBrightnessTarget. Needs the session bus (above) and the measured map /usr/local/etc/android-brightness-map.json.
# Opt-out (GNOME algorithm again, also in fake_sensorproxy): /usr/local/etc/no-android-autobrightness
if [ -f /usr/local/bin/android_autobrightness.py ] && [ ! -e /usr/local/etc/no-android-autobrightness ]; then
	$AU env $NR_PULSE python3 /usr/local/bin/android_autobrightness.py >> /android-autobrightness.log 2>&1 &
	echo "$(date) runner(gnome-shell): started android_autobrightness pid=$!" >> /gnome-shell-attempt.log
fi

# 2026-09-26: gnome-settings-daemon plugins. There is no gnome-session here, so NOTHING started them (volume keys,
# auto-brightness, night light, keyboard/sound/xsettings were all dead). Started from a subshell forked BEFORE the
# hybris/Mali env below, so they never inherit LD_PRELOAD / the bionic LD_LIBRARY_PATH. Waits for org.gnome.Shell on
# the session bus (media-keys needs the shell's accelerator API). Deliberately NOT started: gsd-rfkill (radio writes;
# Android's airplane_mode_on once flipped by itself), gsd-wwan, gsd-smartcard, gsd-usb-protection, gsd-printer,
# gsd-print-notifications, gsd-sharing. Rollback: touch /usr/local/etc/no-gsd (chroot) = none of this runs.
if [ ! -e /usr/local/etc/no-gsd ]; then
(
	for i in $(seq 1 240); do
		gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
			--method org.freedesktop.DBus.NameHasOwner org.gnome.Shell 2>/dev/null | grep -q true && break
		sleep 0.5
	done
	sleep 4
	# Safe defaults, applied ONCE (marker), so later changes in GNOME Settings are not overwritten:
	# no screen lock (no known password to unlock -> lock-out), no idle blank (untested KMS blank/unblank path),
	# no suspend actions (fake logind has no Suspend), power button does nothing here, no idle dim (untested),
	# ambient-enabled stays on. (Volume statics are NOT swapped: the user prefers inverted tablet buttons over an inverted keyboard.)
	if [ ! -e /root/.gsd-defaults-20260926 ]; then
		P=org.gnome.settings-daemon.plugins
		gsettings set org.gnome.desktop.screensaver lock-enabled false
		gsettings set org.gnome.desktop.session idle-delay 0
		gsettings set $P.power sleep-inactive-ac-type nothing
		gsettings set $P.power sleep-inactive-battery-type nothing
		gsettings set $P.power power-button-action nothing
		gsettings set $P.power idle-dim false
		touch /root/.gsd-defaults-20260926
		echo "$(date) runner(gnome-shell): gsd safe defaults applied" >> /gnome-shell-attempt.log
	fi
	# 2026-09-26 audit #3, once: power button -> "interactive" (gsd -> org.gnome.SessionManager.Shutdown ->
	# fake_sessionmanager shows GNOME's "Log Out" dialog; confirming ends the session = back to Android;
	# letting the countdown run out does NOT). Always show "Log Out" in the system menu (same effect).
	if [ ! -e /root/.gsd-defaults-audit3-20260926 ]; then
		gsettings set org.gnome.settings-daemon.plugins.power power-button-action interactive
		gsettings set org.gnome.shell always-show-log-out true
		touch /root/.gsd-defaults-audit3-20260926
		echo "$(date) runner(gnome-shell): power button = Log Out dialog, Log Out always shown" >> /gnome-shell-attempt.log
	fi
	# org.gnome.SessionManager stand-in: gsd-power's session_is_active (=> light-sensor claim => auto-brightness, idle logic)
	# comes ONLY from its SessionIsActive property; there is no gnome-session here. Started after the shell is up so the
	# shell's own startup is unchanged. Cannot shut down / reboot / suspend / log out (those return errors).
	# Rollback: touch /usr/local/etc/no-fake-sessionmanager
	if [ -f /usr/local/bin/fake_sessionmanager.py ] && [ ! -e /usr/local/etc/no-fake-sessionmanager ]; then
		python3 /usr/local/bin/fake_sessionmanager.py >> /fake-sessionmanager.log 2>&1 &
		echo "$(date) runner(gnome-shell): started fake_sessionmanager pid=$!" >> /gnome-shell-attempt.log
		for i in $(seq 1 20); do
			gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
				--method org.freedesktop.DBus.NameHasOwner org.gnome.SessionManager 2>/dev/null | grep -q true && break
			sleep 0.25
		done
	fi
	# 2026-09-27: keep the S Pen aligned with display rotation (mutter rotates the touchscreen itself, not the pen;
	# measured with virtual clones). Opt-out: /usr/local/etc/no-pen-rotate
	if [ -f /usr/local/bin/pen_rotate.py ] && [ ! -e /usr/local/etc/no-pen-rotate ]; then
		python3 /usr/local/bin/pen_rotate.py >> /pen-rotate.log 2>&1 &
		echo "$(date) runner(gnome-shell): started pen_rotate pid=$!" >> /gnome-shell-attempt.log
	fi
	# 2026-09-27 UN-AUDITED: virtual SW_TABLET_MODE switch — mutter auto-rotate requires touch mode; the S Pen
	# is a permanent pointer-class device which would disable touch mode forever, and this device has no real
	# tablet-mode switch. The virtual switch overrides (mutter honors it above pointer presence), driven by the
	# pogo keyboard state: detached = rotate, attached = no rotation while typing. Opt-out: no-tablet-mode
	if [ -f /usr/local/bin/tablet_mode_keeper.py ] && [ ! -e /usr/local/etc/no-tablet-mode ]; then
		python3 /usr/local/bin/tablet_mode_keeper.py >> /tablet-mode.log 2>&1 &
		echo "$(date) runner(gnome-shell): started tablet_mode_keeper pid=$!" >> /gnome-shell-attempt.log
	fi
	for d in gsd-media-keys gsd-power gsd-color gsd-keyboard gsd-sound gsd-xsettings gsd-housekeeping gsd-a11y-settings gsd-datetime gsd-screensaver-proxy; do
		if [ -x /usr/libexec/$d ]; then
			nohup $AU /usr/libexec/$d >> /$d.log 2>&1 &
			echo "$(date) runner(gnome-shell): started $d pid=$!" >> /gnome-shell-attempt.log
			sleep 0.3
		fi
	done
) &
fi

# ---- hybris/Mali env (driver-build/04) — gnome-shell only. Exported here, after
# D-Bus, fake_logind and the peripheral daemons are up, so those never inherit the
# bionic vendor LD_LIBRARY_PATH. ----
#
# 2026-09-25 client GPU (CLIENT_GPU=1, default): /usr/local/lib/hybris-wl is upstream
# libhybris (7079712, with 1364f45 reverted) built with --enable-wayland, plus its glvnd
# vendor library. mutter's EGL display then offers EGL_WL_bind_wayland_display, mutter
# binds it (android_wlegl global), and apps get the Mali GPU through Fedora's own glvnd
# libEGL: gnome_gbm_shim hands every spawned app the GBMSHIM_CHILD_* variables below as
# plain variables, but only after mutter's eglBindWaylandDisplayWL succeeded. Needs
# hybris-vendor/libui_compat_layer.so (gralloc for hybris; source ui_compat_ahb.c).
# The new build finds its own linker (hybris-wl/libhybris/linker/q.so, no outline-atomics
# imports) and platform plugins by default, so HYBRIS_LINKER_DIR/_EGLPLATFORM_DIR stay unset.
# Rollback without touching libraries: create /usr/local/etc/no-client-gpu in the chroot
# (Android side: touch /data/fedora/usr/local/etc/no-client-gpu) -> previous
# /usr/local/lib/hybris stack, apps on Mesa llvmpipe. Delete the file to re-enable.
CLIENT_GPU=1
[ -e /usr/local/etc/no-client-gpu ] && CLIENT_GPU=0
if [ "$CLIENT_GPU" = 1 ] && [ -e /usr/local/lib/hybris-wl/libEGL.so.1 ] &&
		[ -e /usr/local/lib/hybris-wl/libEGL_libhybris.so.0 ] &&
		[ -e /usr/local/lib/hybris-vendor/libui_compat_layer.so ] &&
		[ -e /usr/local/share/glvnd/egl_vendor.d/10_libhybris.json ]; then
	export LD_LIBRARY_PATH=/usr/local/lib/hybris-vendor:/usr/local/lib/hybris-wl
	export GBMSHIM_CHILD___EGL_VENDOR_LIBRARY_FILENAMES=/usr/local/share/glvnd/egl_vendor.d/10_libhybris.json:/usr/share/glvnd/egl_vendor.d/50_mesa.json
	export GBMSHIM_CHILD_LIBEGL=/usr/local/lib/hybris-vendor/libGLES_mali.so
	export GBMSHIM_CHILD_LIBGLESV2=/usr/local/lib/hybris-vendor/libGLES_mali.so
	# GTK 4.22 defaults to Vulkan (lavapipe here); "gl" = its GL renderer on GLES/Mali.
	export GBMSHIM_CHILD_GSK_RENDERER=gl
	# 2026-09-27: bionic code (Mali blob) reads/zeroes fixed thread-pointer slots (tp+0x18, tp+0x28) that in a
	# glibc process belong to the FIRST TLS module (libc's ctype pointers, libpython's thread state...). A
	# zero-filled TLS block preloaded first turns tp+16..tp+272 into dead space (verified with tlsprobe).
	# Does not help executables with their own TLS (firefox). Opt-out: /usr/local/etc/no-tls-padding
	if [ -f /usr/local/lib/libtls-padding.so ] && [ ! -e /usr/local/etc/no-tls-padding ]; then
		export GBMSHIM_CHILD_LD_PRELOAD=/usr/local/lib/libtls-padding.so
	fi
	# Give newly launched apps the working libhybris Vulkan loader without
	# changing their EGL/GLES or OpenGL libraries. gnome_gbm_shim injects these
	# only after mutter has bound the Wayland display. The directory contains
	# Vulkan and its direct libhybris dependency, and no libEGL or libGL.
	# Rollback: touch /usr/local/etc/no-auto-vulkan before the next session.
	if [ ! -e /usr/local/etc/no-auto-vulkan ] &&
			[ -e /usr/local/lib/mali-vulkan-default/libvulkan.so.1 ] &&
			[ -e /usr/local/lib/mali-vulkan-default/libhybris-common.so.1 ]; then
		export GBMSHIM_CHILD_LD_LIBRARY_PATH=/usr/local/lib/mali-vulkan-default
		export GBMSHIM_CHILD_HYBRIS_LD_LIBRARY_PATH=/usr/local/lib/mali-vulkan/android:/usr/local/lib/hybris-vendor
		export GBMSHIM_CHILD_HYBRIS_VULKANPLATFORM=wayland
		export GBMSHIM_CHILD_HYBRIS_VULKANPLATFORM_DIR=/usr/local/lib/mali-vulkan
		export GBMSHIM_CHILD_LIBVULKAN=/usr/local/lib/mali-vulkan/android/libvulkan-android.so
		echo "$(date) runner(gnome-shell): Vulkan loader enabled for apps" >> /gnome-shell-attempt.log
	fi
	echo "$(date) runner(gnome-shell): client GPU stack /usr/local/lib/hybris-wl" >> /gnome-shell-attempt.log
else
	export LD_LIBRARY_PATH=/usr/local/lib/hybris-vendor:/usr/local/lib/hybris
	export HYBRIS_LINKER_DIR=/usr/local/lib/hybris-vendor
	export HYBRIS_EGLPLATFORM_DIR=/usr/local/lib/hybris
	echo "$(date) runner(gnome-shell): previous hybris stack (CLIENT_GPU=$CLIENT_GPU), apps on Mesa" >> /gnome-shell-attempt.log
fi
export HYBRIS_EGLPLATFORM=null
export HYBRIS_LOGGING_TARGET=stderr
export HYBRIS_LOGGING_LEVEL=warning
export LIBEGL=/usr/local/lib/hybris-vendor/libGLES_mali.so
export LIBGLESV2=/usr/local/lib/hybris-vendor/libGLES_mali.so

# No MUTTER_DEBUG / G_MESSAGES_DEBUG: they were bring-up instrumentation and cost
# ~20 formatted+flushed log lines per frame on the compositor threads. For a debug
# run, export them by hand (e.g. MUTTER_DEBUG=kms) — gnome_gbm_shim scrubs both
# from spawned apps. monitor_debug_shim.so (09-19 stall hunt) is no longer preloaded.
export LD_PRELOAD=/usr/local/lib/liboutline-atomics-shim.so:/usr/local/lib/gnome_gbm_shim.so
# 2026-09-27: the Mali blob inside gnome-shell reads/zeroes tp+0x18 and tp+0x28 too (same bionic TLS slots as in
# the apps); gnome-shell and both shims above have no TLS of their own, so a padding block preloaded FIRST sits at
# tp+16..tp+272 and those writes land in dead space instead of the first real TLS module.
# Opt-out: /usr/local/etc/no-tls-padding or /usr/local/etc/no-tls-padding-shell
if [ -f /usr/local/lib/libtls-padding.so ] && [ ! -e /usr/local/etc/no-tls-padding ] && [ ! -e /usr/local/etc/no-tls-padding-shell ]; then
	export LD_PRELOAD=/usr/local/lib/libtls-padding.so:$LD_PRELOAD
	echo "$(date) runner(gnome-shell): libtls-padding.so preloaded first for gnome-shell" >> /gnome-shell-attempt.log
fi

# Hardware cursor plane faults the SMMU/DEVAPC on this panel (kernel panic, see
# driver-build/06); mutter's own switch, source-verified in 50.4.
export MUTTER_DEBUG_DISABLE_HW_CURSORS=1

# XDG_SESSION_ID deliberately unset: mutter then asks fake_logind.py via
# Manager.GetSessionByPID instead of looking for /run/systemd/sessions files.
# mutter 50.4 only has the gbm_surface path (create_surfaces_gbm); there is no
# direct-BO fallback, so gnome_gbm_shim.so is mandatory.
# 2026-09-29: Xwayland enabled (user-approved) so X11/GLX apps (KiCad, OpenSCAD via mali-gl-x11) can run.
# XWAYLAND_NO_GLAMOR=1 (string verified in the deployed Xwayland) keeps Xwayland on wl_shm buffers: no EGL/GPU
# inside Xwayland itself. Opt-out (back to --no-x11): touch /usr/local/etc/no-xwayland
X11FLAG=""
if [ -e /usr/local/etc/no-xwayland ] || [ ! -x /usr/bin/Xwayland ]; then
	X11FLAG="--no-x11"
else
	export XWAYLAND_NO_GLAMOR=1
fi
# ---- run18-btfix (2026-11-15): gnome-shell crash evidence. The 19:25 SIGSEGV left nothing: core_pattern "core" with
# RLIMIT_CORE 0, and the dmesg ring was overwritten by BT/uarthub spam within ~1.5 min. Now: cores go to CORE_DIR (absolute
# core_pattern = resolved in the dumping process root, i.e. inside the chroot; Android processes keep RLIMIT_CORE 0 and have
# no /var/crash), soft RLIMIT_CORE capped (set right before the launch below, so only gnome-shell and what it spawns get
# it), newest 3 cores kept, original core_pattern restored when gnome-shell exits; on a non-zero exit dmesg + a meta file
# go to /var/log/session-crash (root 0700). Opt-out: touch /usr/local/etc/no-shell-cores
CORE_ORIG=""; CORE_KB=""; CORE_DIR=/var/crash/gnome-shell; CRASH_DIR=/var/log/session-crash
if [ ! -e /usr/local/etc/no-shell-cores ] && [ -w /proc/sys/kernel/core_pattern ]; then
	if [ "$NR" = 1 ]; then CORE_OWNER=$NR_UID; else CORE_OWNER=0; fi
	[ -L /var/crash ] && rm -f /var/crash
	install -d -m 0755 -o 0 -g 0 /var/crash
	[ -L "$CORE_DIR" ] && rm -f "$CORE_DIR"
	install -d -m 0700 -o "$CORE_OWNER" -g "$CORE_OWNER" "$CORE_DIR" && chown "$CORE_OWNER:$CORE_OWNER" "$CORE_DIR" && chmod 0700 "$CORE_DIR"
	ls -1t "$CORE_DIR" 2>/dev/null | grep "^core\." | tail -n +4 | while read -r _c; do rm -f -- "$CORE_DIR/$_c"; done
	CORE_ORIG=$(cat /proc/sys/kernel/core_pattern)
	case "$CORE_ORIG" in "$CORE_DIR"/*) CORE_ORIG=core ;; esac
	if echo "$CORE_DIR/core.%e.%p.%t" > /proc/sys/kernel/core_pattern; then
		CORE_KB=2097152
		echo "$(date) runner(gnome-shell): crash evidence armed: core_pattern $(cat /proc/sys/kernel/core_pattern) (was $CORE_ORIG), soft RLIMIT_CORE ${CORE_KB} KiB, dir owner $CORE_OWNER" >> /gnome-shell-attempt.log
	else
		CORE_ORIG=""
	fi
fi
echo "$(date) runner(gnome-shell): launching gnome-shell --wayland $X11FLAG" >> /gnome-shell-attempt.log
# 2026-11-07: pin the shell's main thread to the X4 (cpu7) and raise its priority (single-threaded JS/compositing
# is the multitasking bottleneck). Opt-out: touch /usr/local/etc/no-shell-pin. Rollback: *.pre-pincpu-20261107
if [ ! -e /usr/local/etc/no-shell-pin ]; then
	(
		RUNNER_PID=$$
		for _ in $(seq 1 60); do
			GSPID=$(ps -o pid=,comm= --ppid "$RUNNER_PID" 2>/dev/null | awk '$2=="gnome-shell"{print $1; exit}')
			[ -n "$GSPID" ] && break
			sleep 1
		done
		if [ -n "$GSPID" ]; then
			taskset -p -c 7 "$GSPID" >/dev/null 2>&1
			renice -n -5 -p "$GSPID" >/dev/null 2>&1
			echo "$(date) runner(gnome-shell): pinned pid=$GSPID to cpu7, nice -5" >> /gnome-shell-attempt.log
		fi
	) &
fi
# run18-btfix: soft core limit only from here on (the pin subshell above is already forked)
[ -n "$CORE_KB" ] && ulimit -S -c "$CORE_KB" 2>/dev/null
# 2026-11-25: "Log Out" (fake_sessionmanager ConfirmedLogout) leaves /tmp/.gnome-relogin -> start a fresh gnome-shell
# in place instead of ending the session (Power Off / crashes / timeouts still end it). Max 20 in-place restarts.
_relogins=0
rm -f /tmp/.gnome-relogin
while :; do
if [ "$NR" = 1 ]; then
    _PRE=$LD_PRELOAD; _LLP=$LD_LIBRARY_PATH
    LD_PRELOAD= LD_LIBRARY_PATH= $AU LD_PRELOAD="$_PRE" LD_LIBRARY_PATH="$_LLP" /usr/bin/gnome-shell --wayland $X11FLAG >> /gnome-shell-attempt.log 2>&1
else
    gnome-shell --wayland $X11FLAG >> /gnome-shell-attempt.log 2>&1
fi
RC=$?
echo "$(date) runner(gnome-shell): gnome-shell exited rc=$RC" >> /gnome-shell-attempt.log
if [ -e /tmp/.gnome-relogin ] && [ "$RC" = 0 ] && [ "$_relogins" -lt 20 ]; then
    rm -f /tmp/.gnome-relogin
    _relogins=$((_relogins + 1))
    echo "$(date) runner(gnome-shell): log out -> fresh GNOME session in place (#$_relogins)" >> /gnome-shell-attempt.log
    sleep 2
    continue
fi
rm -f /tmp/.gnome-relogin
break
done
# run18-btfix: crash evidence on a non-zero exit (bounded, a few seconds at most), then the original core_pattern
if [ "$RC" != 0 ] && [ ! -e /usr/local/etc/no-shell-cores ]; then
	[ -L "$CRASH_DIR" ] && rm -f "$CRASH_DIR"
	install -d -m 0700 -o 0 -g 0 "$CRASH_DIR"
	_CB="$CRASH_DIR/$(date +%Y%m%d-%H%M%S)-rc$RC"
	timeout 5 dmesg > "$_CB.dmesg" 2>&1
	{ echo "rc=$RC date=$(date) uptime=$(cat /proc/uptime) boot_id=$(cat /proc/sys/kernel/random/boot_id) core_pattern=$(cat /proc/sys/kernel/core_pattern)"; ls -la "$CORE_DIR" 2>&1; } > "$_CB.meta" 2>&1
	ls -1t "$CRASH_DIR" 2>/dev/null | tail -n +41 | while read -r _c; do rm -f -- "$CRASH_DIR/$_c"; done
	echo "$(date) runner(gnome-shell): crash evidence $_CB.dmesg + .meta (cores in $CORE_DIR)" >> /gnome-shell-attempt.log
fi
[ -n "$CORE_ORIG" ] && echo "$CORE_ORIG" > /proc/sys/kernel/core_pattern

kill "$FAKELOGIND_PID" 2>/dev/null
exit "$RC"
