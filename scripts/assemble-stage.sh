#!/usr/bin/env bash
# Make a directory tree matching the paths expected by the current scripts.
# This only copies public text assets; native binaries and vendor libraries
# must be built or obtained separately for the matching device.
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
stage=${1:-"$repo/out/stage"}
if [ -d "$stage" ] && [ -n "$(find "$stage" -mindepth 1 -print -quit)" ]; then
  echo "Stage directory is not empty: $stage" >&2
  echo "Use a new destination so old files cannot leak into a deployment." >&2
  exit 2
fi
mkdir -p "$stage/android/data/local/tmp" \
  "$stage/fedora/root" "$stage/fedora/usr/local/bin" \
  "$stage/fedora/usr/local/sbin" \
  "$stage/fedora/usr/local/etc" "$stage/fedora/usr/local/share/gnome-shell-fixes" \
  "$stage/fedora/usr/local/share/gnome-shell/extensions" \
  "$stage/fedora/usr/local/share/applications" \
  "$stage/fedora/usr/local/share/glvnd/egl_vendor.d" \
  "$stage/fedora/usr/local/lib/udev/rules.d" \
  "$stage/fedora/usr/share/dbus-1/services" \
  "$stage/fedora/etc/NetworkManager/conf.d" \
  "$stage/fedora/etc/libinput" "$stage/termux/home" \
  "$stage/fedora/usr/local/lib/btd" "$stage/fedora/usr/local/libexec" \
  "$stage/fedora/etc/dbus-1/system.d" "$stage/fedora/etc/udev/rules.d" \
  "$stage/fedora/etc/ssh"

android_files=(
  android-bridge.sh fedora-enter.sh fedora-session-gnome-shell.sh
  fedora-restore.sh fedora-android-settings.sh
  gnome-switcher.sh input-hide.sh usb-watch.sh fedora-ssh.sh
  audio-watchdog2.sh fedora-session-ime.sh fedora-android-ram.sh
  fedora-gnome-display.sh session-dp-hotplug.sh dp-hotplug-enable.sh
)
for name in "${android_files[@]}"; do
  cp -p "$repo/src/android/$name" "$stage/android/data/local/tmp/$name"
done
cp -p "$repo/src/android/haptic" "$stage/fedora/usr/local/bin/haptic"
cp -p "$repo/src/android/fedora-audio-bridge.sh" "$stage/termux/home/"
cp -p "$repo/src/android/start-audio-bridge.sh" "$stage/termux/home/"
cp -p "$repo/src/android/sensor-bridge-termux.sh" "$stage/termux/home/"

cp -p "$repo/src/fedora/gnome-shell-session-runner.sh" \
  "$repo/src/fedora/gnome-peripherals.sh" "$stage/fedora/root/"
for source in "$repo"/src/fedora/*; do
  case "${source##*/}" in
    gnome-shell-session-runner.sh|gnome-peripherals.sh|pkexec-chroot-wrapper.sh) ;;
    fedora-usb-hotplug.py) cp -p "$source" "$stage/fedora/usr/local/sbin/" ;;
    *) cp -p "$source" "$stage/fedora/usr/local/bin/" ;;
  esac
done
cp -p "$repo/src/fedora/pkexec-chroot-wrapper.sh" \
  "$stage/fedora/usr/local/bin/pkexec"

cp -p "$repo/config/android-brightness-map.json" "$stage/fedora/usr/local/etc/"
cp -p "$repo/config/95-wifi-preserve-mac.conf" \
  "$stage/fedora/etc/NetworkManager/conf.d/"
cp -p "$repo/config/gnome-wifi.conf" \
  "$stage/fedora/etc/NetworkManager/conf.d/90-gnome-wifi.conf"
cp -p "$repo/config/10_libhybris.json" \
  "$stage/fedora/usr/local/share/glvnd/egl_vendor.d/"
cp -p "$repo"/config/input/*.rules \
  "$stage/fedora/usr/local/lib/udev/rules.d/"
cp -p "$repo/config/input/local-overrides.quirks" \
  "$stage/fedora/etc/libinput/"
cp -a "$repo/integration/gnome-shell-fixes/." \
  "$stage/fedora/usr/local/share/gnome-shell-fixes/"
cp -a "$repo"/integration/extensions/. \
  "$stage/fedora/usr/local/share/gnome-shell/extensions/"
cp -p "$repo"/src/btd/* "$stage/fedora/usr/local/lib/btd/"
cp -a "$repo"/src/libexec/. "$stage/fedora/usr/local/libexec/"
cp -p "$repo/config/dbus/session-local.conf" "$stage/fedora/etc/dbus-1/"
cp -p "$repo/config/dbus/tab-nonroot.conf" "$stage/fedora/etc/dbus-1/system.d/"
cp -p "$repo"/config/udev/*.rules "$stage/fedora/etc/udev/rules.d/"
cp -p "$repo/config/ssh/sshd_config.fedora-tab" "$stage/fedora/etc/ssh/"
cp -p "$repo"/integration/desktop/*.desktop \
  "$stage/fedora/usr/local/share/applications/"
cp -p "$repo/integration/org.gnome.ScreenSaver.service" \
  "$stage/fedora/usr/share/dbus-1/services/"

printf 'Staged text assets at %s\n' "$stage"
printf 'Build native helpers and provide matching device vendor libraries before deployment.\n'
