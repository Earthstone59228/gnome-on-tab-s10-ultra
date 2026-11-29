# d5-device-access.sh — REVIEWED REPLACEMENT (2026-11-15, Claude). terra original: d5-device-access.sh.terra (DO NOT USE).
#
# Why the terra script was dropped: the chroot /dev is a plain bind of ANDROID's /dev, so chgrp/chmod there changes
# the real Android nodes. It set /dev/video2 group system -> 41000 (Android's codec/camera services lose group access)
# and /dev/dma_heap/mtk_mm{,-uncached} 0444 -> 0660 group 41000 (removes world-read: every Android process that
# allocates from that heap, e.g. the camera HAL behind the camera/mic bridge, would fail). The heaps need NO change:
# 0444 already lets anyone open them and DMA_HEAP_IOCTL_ALLOC works on a read-only fd.
#
# This file is a SNIPPET for the runner (gnome-shell-session-runner.sh), to be pasted into the unshared
# `bash -c '...'` block right after `mknod /dev/dri/card0 c 226 0`. That block is single-quoted: this snippet
# contains no apostrophes and must stay that way (hard rule). In that namespace /dev was made rprivate first, so
# the bind below never reaches Android's /dev; it disappears with the session namespace (no journal, no rollback).
# Result: inside the GNOME session /dev/video2 is a private node root:41000 0660 for the same device; Android's
# node stays camera:system 0660. Gate: non-root flag present, opt-out /usr/local/etc/no-mtk-tab.
if [ -e /usr/local/etc/session-nonroot ] && [ ! -e /usr/local/etc/no-mtk-tab ]; then
	_v=/sys/class/video4linux/video2
	if [ "$(cat $_v/name 2>/dev/null)" = mtk-vcodec-dec ] && [ -c /dev/video2 ]; then
		_mm=$(cat $_v/dev)
		if mknod -m 0660 /dev/dri/.tab-video2 c "${_mm%:*}" "${_mm#*:}" && chown 0:41000 /dev/dri/.tab-video2 \
				&& mount --bind /dev/dri/.tab-video2 /dev/video2; then
			echo "$(date) runner(gnome-shell): d5 private /dev/video2 ($_mm) root:41000 0660 in session namespace" >> /gnome-shell-attempt.log
		else
			echo "$(date) runner(gnome-shell): d5 private video node FAILED - tab apps use software decode" >> /gnome-shell-attempt.log
		fi
	else
		echo "$(date) runner(gnome-shell): d5 video2 is not mtk-vcodec-dec ($(cat $_v/name 2>/dev/null)) - no private node" >> /gnome-shell-attempt.log
	fi
fi
