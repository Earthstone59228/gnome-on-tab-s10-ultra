#!/system/bin/sh
# v2 DP/HDMI session hotplug (STAGED, UNAUDITED, NOT DEPLOYED).
# On a stable change of the vendor "hdmi" switch:
#   switch=1: mark CRTC1 usage ENABLE via the vendor debug command (the state Android's HWC normally sets),
#             then announce hotplug to mutter with one synthetic uevent.
#   switch=0: announce hotplug so mutter drops the monitor.
# Always keeps /dev/dri/card0 system:system 0660 (udev re-owns it; Android's composer runs as system).
# Kill switch: touch /data/local/tmp/no-dp-hotplug  (checked every loop; script then only guards card0).
SW=/sys/class/switch/hdmi/state
UEV=/sys/class/drm/card0/uevent
DBG=/proc/mtkfb
CARD=/dev/dri/card0
LOG=/data/local/tmp/dp-hotplug-enable.log
UUID=00000000-0000-4000-8000-000000000001
log() { echo "$(date +%T) $*" >> "$LOG"; }
fixcard() { chown 1000:1000 "$CARD" && chmod 0660 "$CARD"; }
allowed() { [ ! -e /data/local/tmp/no-dp-hotplug ] && [ ! -e /data/fedora/tmp/.gnome-dp-exit ] && [ -n "$(pidof gnome-shell)" ] && [ "$(getprop init.svc.surfaceflinger)" != "running" ]; }
rd() { cur=; { read -r cur < "$SW"; } 2>/dev/null; }
[ -r "$SW" ] && [ -w "$UEV" ] || { log "prereq missing"; exit 1; }
rd; last=$cur; kicks=0; minute=$(date +%M)
fixcard || exit 1
allowed || { log "not armed: kill switch, GNOME absent, or Android display active"; exit 1; }
log "started switch=$last"
trap 'fixcard; exit 0' TERM INT HUP
while :; do
	allowed || { fixcard; log "session ended or hotplug disarmed"; exit 0; }
	fixcard || { log "card ownership repair failed; stopping"; exit 1; }
	[ "$(date +%M)" != "$minute" ] && { minute=$(date +%M); kicks=0; }
	rd
	if [ -n "$cur" ] && [ "$cur" != "$last" ] && [ ! -e /data/local/tmp/no-dp-hotplug ]; then
		p=$cur
		tries=0; total=0
		while :; do
			sleep 0.5; fixcard || exit 1
			allowed || { log "cancelled during debounce"; break; }
			rd; tries=$((tries+1)); total=$((total+1))
			[ $total -ge 40 ] && { log "unstable cable: stopping after 20 seconds"; exit 1; }
			[ "$cur" = "$p" ] && [ $tries -ge 5 ] && break
			[ "$cur" != "$p" ] && { p=$cur; tries=0; }
		done
		allowed || continue
		last=$cur
		case "$cur" in 0|1) ;; *) log "invalid switch state"; continue ;; esac
		allowed || continue
		kicks=$((kicks+1))
		if [ $kicks -gt 4 ]; then log "rate limit: skipped switch=$cur"; continue; fi
		if [ "$cur" = "1" ]; then
			if [ -w "$DBG" ] && [ "$(cat /sys/class/drm/card0-DSI-1/status 2>/dev/null)" = "connected" ]; then
				allowed || continue
				printf 'hrt_usage:10' > "$DBG"; rc=$?
				log "set CRTC1 usage ENABLE rc=$rc"
				[ "$rc" -eq 0 ] || { log "debug write failed; stopping"; exit 1; }
			else log "debug node/DSI check failed; not enabling"; continue; fi
		fi
		allowed || continue
		echo "change $UUID HOTPLUG=1" > "$UEV" 2>>"$LOG"; rc=$?
		log "switch=$cur announced rc=$rc"
		i=0; while [ $i -lt 12 ]; do fixcard || exit 1; sleep 0.5; i=$((i+1)); done   # let udev finish, then re-own
	fi
	sleep 0.5
done
