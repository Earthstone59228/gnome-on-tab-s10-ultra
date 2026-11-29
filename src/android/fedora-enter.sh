#!/system/bin/sh
# Fedora Phase-0 session (re)entry — gts10u (SM-X926B).
# Run from an already-rooted shell: sh /data/local/tmp/fedora-enter.sh
# Safe to re-run: every step is idempotent.
# Requires: active root access and a /data/fedora rootfs (persistent on /data).
R=/data/fedora
T=/data/local/tmp

# 1. DEFEX bypass module — required before ANY chroot exec, else every
#    uid-0 exec of a non-/system binary gets SIGKILLed by Samsung DEFEX.
if grep -q defex_off /proc/modules; then
  echo "defex_off: already loaded"
else
  insmod "$T/defex_off.ko" && echo "defex_off: loaded (DEFEX enforcement off)"
fi

# 2. chroot mounts (guard against stacked duplicates)
mkdir -p "$R/dev/pts" "$R/proc" "$R/sys" "$R/run"
grep -q " $R/dev " /proc/mounts || mount -o bind /dev "$R/dev"
grep -q " $R/dev/pts " /proc/mounts || mount -o bind /dev/pts "$R/dev/pts"
grep -q " $R/proc " /proc/mounts || mount -t proc proc "$R/proc"
grep -q " $R/sys " /proc/mounts || mount -o bind /sys "$R/sys"
grep -q " $R/run " /proc/mounts || mount -t tmpfs -o mode=0755,nosuid,nodev tmpfs "$R/run"
# Android-visible shared files. Keep this mount idempotent across session entries.
SHARE_SRC=/data/media/0/FedoraShared
SHARE_DST=$R/mnt/android-share
if [ -d "$SHARE_SRC" ]; then
  mkdir -p "$SHARE_DST"
  grep -q " $SHARE_DST " /proc/mounts || mount -o bind "$SHARE_SRC" "$SHARE_DST"
else
  echo "shared storage unavailable: $SHARE_SRC" >&2
fi
# wlroots needs POSIX shm for keymaps; Android's /dev has none. Missing this
# causes "Failed to allocate shm file for keymap" -> "cannot set keymap" and
# a fatal labwc exit during seat init (found 2026-09-18: this step was never
# actually persisted here before, only ever done ad hoc in a live session,
# and silently regressed on the next reboot).
mkdir -p "$R/dev/shm"
grep -q " $R/dev/shm " /proc/mounts || mount -t tmpfs -o mode=1777 tmpfs "$R/dev/shm"
# Binder must be reachable from the chroot or libbinder falls back to its
# RPC-over-UDS path (/dev/socket/rpc_servicemanager, never present here) and
# retries forever on the main thread — mutter stalls at "Queue mode set"
# (found 2026-09-20: this mount was applied ad hoc during the 2026-09-19
# morning session's bug #2 fix, never persisted here, and silently regressed
# on that evening's panic reboot; same class as the /dev/shm gap above).
# /dev/binderfs is its own separate mount on the Android side, so the plain
# /dev bind above never captures it.
mkdir -p "$R/dev/binderfs"
grep -q " $R/dev/binderfs " /proc/mounts || mount -o bind /dev/binderfs "$R/dev/binderfs"
echo "mounts: $(grep -c " $R/" /proc/mounts) fedora entries"

# 3. sshd: opt-in only (2026-11-29). fedora-ssh.sh starts it when $T/fedora-ssh-enable exists, with
#    /etc/ssh/sshd_config.fedora-tab: 127.0.0.1:22 only, keys only. Without the flag it stops any chroot sshd, so an
#    upgrade also shuts down an old listener on all addresses. Access: adb forward tcp:2222 tcp:22, then ssh -p 2222.
if [ -f "$T/fedora-ssh.sh" ]; then
  sh "$T/fedora-ssh.sh" start
else
  echo "sshd: not started ($T/fedora-ssh.sh is missing)"
fi

# Upgrade cleanup (2026-11-29): earlier installs shipped a recovery-code unlock for the GNOME lock screen.
rm -f "$T/fedora-unlock.sh"

# 4. GNOME switcher (2026-09-27): VOL UP, DOWN, UP, DOWN within 2 s in unlocked Android starts the GNOME session.
#    Single instance; opt-out: touch /data/local/tmp/no-gnome-switcher
if [ -f "$T/gnome-switcher.sh" ] && [ ! -e "$T/no-gnome-switcher" ]; then
  setsid sh "$T/gnome-switcher.sh" </dev/null >/dev/null 2>&1 &
  echo "gnome switcher: armed (VOL UP, DOWN, UP, DOWN within 2 s in unlocked Android)"
fi
