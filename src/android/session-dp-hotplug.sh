#!/system/bin/sh
T=/data/local/tmp
[ ! -e "$T/no-dp-hotplug" ] || exit 0
trap 'exit 0' TERM INT HUP
n=0
while [ $n -lt 90 ]; do
  [ ! -e "$T/no-dp-hotplug" ] && [ ! -e /data/fedora/tmp/.gnome-dp-exit ] || exit 0
  if [ -n "$(pidof gnome-shell)" ] && [ "$(getprop init.svc.surfaceflinger)" != running ]; then
    if timeout -k 1 4 sh "$T/fedora-gnome-display.sh" inspect >/dev/null 2>&1; then
      echo "$(date +%T) hotplug armed for this GNOME session"
      exec sh "$T/dp-hotplug-enable.sh"
    fi
  fi
  sleep 1; n=$((n+1))
done
echo "$(date +%T) hotplug not armed: GNOME did not become ready"
exit 1
