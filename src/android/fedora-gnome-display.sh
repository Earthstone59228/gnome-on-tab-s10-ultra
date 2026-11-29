#!/system/bin/sh
R=/data/fedora
[ -n "$(pidof gnome-shell)" ] || exit 1
BUS=$(sed -n 's/^.*session bus at \(unix:.*\)$/\1/p' "$R/gnome-shell-attempt.log" | head -1)
[ -n "$BUS" ] || exit 1
exec chroot "$R" /usr/bin/env HOME=/root PATH=/usr/bin:/usr/sbin:/bin DBUS_SESSION_BUS_ADDRESS="$BUS" /usr/bin/python3 /usr/local/bin/gnome-display-transition.py "$@"
