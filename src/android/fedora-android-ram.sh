#!/system/bin/sh
# Session RAM trim (user request 2026-10-08, audited plan: fedora-native/24-android-ram-plan-2026-10-08.md).
# While a Fedora session runs: stop Secure Folder (user 150) and disable four Samsung background apps.
# Everything is handed back in the post-zygote `restore final` pass, when SurfaceFlinger is up again.
# Called from fedora-android-settings.sh (save / restore [final]); ALWAYS non-fatal for the caller.
# Opt-out: touch /data/local/tmp/no-android-ram-hook.   Manual recovery (SF up): sh this-script restore final
# No-root fallback: adb shell pm enable --user 0 <pkg> for each pkg line in /data/local/tmp/.fedora-android-ram
#
# v4: save also launches ramblast.sh (background, 60 s cap, 64 s bounded wait, md5-gated; opt-out no-ramblast).
# v3 (audit fixes): pkgcache before snapshot; stop-user poll waits for NOT started.
# v2 (2026-11-03): pm package lists are fetched once per pass and cached (the old
# per-check runcon pm spawns dominated the time budget); stop/start-user waits are
# bounded polls instead of fixed sleeps; explicit retry-round exit. Snapshot file
# format and all externally visible behaviour unchanged.
T=/data/local/tmp
D=$T/.fedora-android-ram
PKGS='com.samsung.android.smartsuggestions com.samsung.android.app.routines com.samsung.android.rubin.app com.sec.android.daemonapp'
SFUSER=150
log() { echo "$(date) android-ram: $*" >> "$T/fedora-session-gnome-shell.log"; }
pm_() { timeout -k 2 20 runcon u:r:shell:s0 /system/bin/pm "$@" </dev/null 2>/dev/null; }
am_() { timeout -k 2 25 runcon u:r:shell:s0 /system/bin/am "$@" </dev/null 2>/dev/null; }
mono() { read -r _up _ </proc/uptime; echo "${_up%%.*}"; }

# Cached package state: refreshed only after a pm action, so decision checks are
# local greps instead of a runcon pm spawn each. An empty/failed pm call yields
# empty caches: like before, that is neither "disabled" nor "enabled".
PKGC_DIS=
PKGC_ENA=
pkgcache() {
	PKGC_DIS=$(pm_ list packages -d --user 0)
	PKGC_ENA=$(pm_ list packages -e --user 0)
}
is_disabled() { printf '%s\n' "$PKGC_DIS" | grep -qx "package:$1"; }
is_enabled() { printf '%s\n' "$PKGC_ENA" | grep -qx "package:$1"; }
# Bounded poll: wait until cond() succeeds or $1 seconds pass (checks every 2 s).
poll() { _n=0; while [ $_n -lt $1 ]; do "$2" && return 0; _n=$((_n + 2)); sleep 2; done; return 1; }
sf_stopped() { ! sf_started; }
sf_started() { case "$(am_ get-started-user-state $SFUSER)" in RUNNING*) return 0;; *) return 1;; esac; }
# "gone" only on a positive answer: pm listed the users and 150 is not among them (a failed call is not "gone").
sf_gone() { _u=$(pm_ list users); case "$_u" in *Users:*) case "$_u" in *"UserInfo{$SFUSER:"*) return 1;; *) return 0;; esac;; *) return 1;; esac; }
display_ready() {
	[ "$(getprop init.svc.surfaceflinger)" = running ] &&
	[ "$(getprop init.svc.vendor.hwcomposer-3-2)" = running ] &&
	! pidof sfsentinel >/dev/null 2>&1 &&
	timeout -k 2 5 runcon u:r:shell:s0 /system/bin/dumpsys SurfaceFlinger --list >/dev/null 2>&1
}

case "$1" in
save)
	[ -e "$T/no-android-ram-hook" ] && { log "opted out (no-android-ram-hook present)"; exit 0; }
	t0=$(mono)
	# Snapshot FIRST so an interrupted session can still be undone. An existing snapshot is from an unrestored
	# earlier session: keep it (it holds the true originals) instead of re-snapshotting disabled state.
	if [ -f "$D" ]; then
		log "snapshot from an unrestored earlier session kept: $(tr '\n' ' ' < "$D")"
	else
		: > "$D.tmp" || exit 0
		pkgcache	# caches must be populated BEFORE the snapshot reads is_enabled
		for p in $PKGS; do
			is_enabled "$p" && echo "pkg $p" >> "$D.tmp"	# enabled list implies installed: no per-pkg pm spawn
		done
		sf_started && echo "user $SFUSER" >> "$D.tmp"
		mv -f "$D.tmp" "$D"
		log "snapshot saved: $(tr '\n' ' ' < "$D")"
	fi
	pkgcache
	# v4: one-shot ramblast.sh alongside the trim, in the background with a hard 60 s cap (bounded wait below).
	# Opt-out: touch /data/local/tmp/no-ramblast.
	RBPID=
	RB_MD5=01f1e08e452f539a52c67ab43ee3e52b	# hash gate: ramblast.sh runs as root; update when it changes
	if [ -f "$T/ramblast.sh" ] && [ ! -e "$T/no-ramblast" ] && [ "$(md5sum < "$T/ramblast.sh" | cut -c1-32)" = "$RB_MD5" ]; then
		RAMBLAST_DRY_RUN=0 RAMBLAST_KILL_LIST= RAMBLAST_TRIM_TARGET= RAMBLAST_NO_ZRAM1=0 timeout -k 2 60 sh "$T/ramblast.sh" >> "$T/fedora-session-gnome-shell.log" 2>&1 </dev/null 3>&- 4>&- 5>&- 6>&- 7>&- 8>&- 9>&- &
		RBPID=$!; RB0=$(mono)
		log "ramblast started (pid $RBPID)"
	else
		log "ramblast skipped (missing, opted out or hash mismatch)"
	fi
	changed=0
	while read -r kind val; do
		# Bounded (supervisor bring-up deadline is 480 s) and never acting after a restore removed the snapshot.
		[ $(( $(mono) - t0 )) -lt 90 ] || { log "save time budget (90 s) used up - remaining items left alone"; break; }
		[ -f "$D" ] || { log "snapshot vanished during save - stopping"; break; }
		case "$kind" in
		pkg)
			if ! is_disabled "$val"; then
				pm_ disable-user --user 0 "$val" >/dev/null
				changed=1
				pkgcache
				if is_disabled "$val"; then log "disabled $val"; else log "could NOT disable $val"; fi
			fi ;;
		user)
			if sf_started; then
				am_ stop-user -f "$val" >/dev/null
				changed=1
				if poll 10 sf_stopped; then log "stopped user $val"; else log "could NOT stop user $val"; fi
			fi ;;
		esac
	done < "$D"
	# Wait (up to 64 s from launch = its 60 s cap + kill grace) so no app is still being killed once SurfaceFlinger stops.
	if [ -n "$RBPID" ]; then
		while kill -0 "$RBPID" 2>/dev/null && [ $(( $(mono) - RB0 )) -lt 64 ]; do sleep 2; done
		if kill -0 "$RBPID" 2>/dev/null; then log "ramblast still running after 64 s - continuing"; else log "ramblast finished"; fi
		changed=1	# ramblast killed apps: always settle before SF stops
	fi
	# Let the framework settle before the supervisor stops SurfaceFlinger (audit: windows must not be added/removed while it is down).
	[ "$changed" = 1 ] && sleep 12
	exit 0
	;;
restore)
	# Only the final pass (post-zygote restart, SurfaceFlinger back) gives things back; a plain restore keeps the snapshot.
	[ "$2" = final ] || exit 0
	[ -f "$D" ] || exit 0
	n=0
	until display_ready && [ "$(getprop sys.boot_completed)" = 1 ]; do
		n=$((n + 1))
		[ "$n" -ge 24 ] && { log "display/boot not ready after 120 s - leaving snapshot for the next restore final"; exit 1; }
		sleep 5
	done
	a=0
	while :; do
		rc=0
		pkgcache
		while read -r kind val; do
			case "$kind" in
			pkg)
				if ! is_enabled "$val"; then
					pm_ enable --user 0 "$val" >/dev/null
					pkgcache
				fi
				if is_enabled "$val"; then log "re-enabled $val"; else log "NOT confirmed enabled: $val"; rc=1; fi ;;
			user)
				if sf_gone; then log "user $val no longer exists - nothing to restart"; continue; fi
				if ! sf_started; then
					am_ start-user "$val" >/dev/null
					poll 10 sf_started
				fi
				if sf_started; then log "user $val running"; else log "user $val NOT running"; rc=1; fi ;;
			esac
		done < "$D"
		a=$((a + 1))
		if [ "$rc" = 0 ] || [ "$a" -ge 3 ]; then break; fi
		sleep 10
	done
	if [ "$rc" = 0 ]; then rm -f "$D"; log "restored (snapshot removed)"; fi
	exit $rc
	;;
*)
	echo "usage: $0 save|restore [final]" >&2
	exit 2
	;;
esac
exit 0
