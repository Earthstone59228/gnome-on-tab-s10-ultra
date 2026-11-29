#!/system/bin/sh
# 2026-11-25 audio watchdog v2 (replaces the inline §AE loop). usage: audio-watchdog2.sh <supervisor_pid> <chroot> <termux bridge script>
# v1 restarted PulseAudio after 2 x 6 s pactl misses; under memory pressure (swap nearly full) a healthy-but-paged-out
# PulseAudio or the pactl client itself can miss 6 s, so v1 caused the very audio drops it was meant to prevent.
# v2: 12 s timeout, 3 consecutive misses (~60 s) before re-triggering, logs near-misses, and keeps PulseAudio protected
# from lmkd / CPU starvation (oom_score_adj -900, nice -10) on every pass, including right after a restart.
SPID=$1; R=$2; TX=$3; LOG=/data/local/tmp/fedora-session-gnome-shell.log
log() { echo "$(date) $*" >> "$LOG"; }
ok() { timeout 12 chroot "$R" /usr/bin/env XDG_RUNTIME_DIR=/run/xdg PATH=/usr/bin:/bin /usr/bin/pactl -s tcp:127.0.0.1:4713 info >/dev/null 2>&1; }
protect() { for p in $(pidof pulseaudio); do echo -900 > /proc/$p/oom_score_adj 2>/dev/null; renice -n -10 -p "$p" >/dev/null 2>&1; done; }
protect; miss=0
log "supervisor: audio watchdog v2 running (supervisor $SPID)"
while kill -0 "$SPID" 2>/dev/null; do
	sleep 20; protect
	if ok; then [ "$miss" -gt 0 ] && log "audio watchdog v2: PulseAudio answering again after $miss miss(es)"; miss=0; continue; fi
	miss=$((miss + 1))
	if [ "$miss" -lt 3 ]; then log "audio watchdog v2: PulseAudio slow / not answering ($miss/3), waiting"; continue; fi
	log "audio watchdog v2: PulseAudio not answering (3 x 12 s) — re-triggering the bridge"
	timeout 15 runcon u:r:shell:s0 /system/bin/am startservice --user 0 -n com.termux/com.termux.app.RunCommandService \
		-a com.termux.RUN_COMMAND --es com.termux.RUN_COMMAND_PATH "$TX" --ez com.termux.RUN_COMMAND_BACKGROUND true >/dev/null 2>&1
	miss=0; sleep 20; protect
done
