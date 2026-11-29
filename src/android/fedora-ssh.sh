#!/system/bin/sh
# fedora-ssh.sh — opt-in SSH into the Fedora chroot for the adb workflow (2026-11-29).
#
# SSH is off unless /data/local/tmp/fedora-ssh-enable exists. When it runs, sshd reads only
# /etc/ssh/sshd_config.fedora-tab inside the chroot: it listens on 127.0.0.1:22 and accepts keys only.
# The laptop reaches it through adb: adb forward tcp:2222 tcp:22 && ssh -p 2222 <user>@localhost
#
#   sh fedora-ssh.sh start     fedora-enter.sh: start sshd if enabled; stop any listener that is not the strict one
#   sh fedora-ssh.sh enforce   fedora-restore.sh: never start; stop sshd if SSH is disabled or not the strict one
#   sh fedora-ssh.sh stop      stop the chroot's sshd and its login sessions
#   sh fedora-ssh.sh status    print the port 22 listeners
#
# Enable:  touch /data/local/tmp/fedora-ssh-enable && sh /data/local/tmp/fedora-ssh.sh start
# Disable: rm /data/local/tmp/fedora-ssh-enable && sh /data/local/tmp/fedora-ssh.sh stop

R=/data/fedora
T=/data/local/tmp
FLAG=$T/fedora-ssh-enable
CONF=/etc/ssh/sshd_config.fedora-tab     # path inside the chroot

say() { echo "sshd: $*"; }

# Local addresses of the TCP listeners on port 22 (hex 0016, state 0A = LISTEN), IPv4 and IPv6.
listeners() {
	for f in /proc/net/tcp /proc/net/tcp6; do
		[ -r "$f" ] || continue
		while read -r _sl local _rem st _rest; do
			[ "$st" = 0A ] || continue
			case "$local" in *:0016) echo "$local" ;; esac
		done <"$f"
	done
}

# True when port 22 has listeners and every one of them is 127.0.0.1.
loopback_only() {
	l=$(listeners)
	[ -n "$l" ] || return 1
	for a in $l; do
		[ "$a" = 0100007F:0016 ] || return 1
	done
	return 0
}

proc_root() {
	r=$(readlink /proc/$1/root 2>/dev/null)
	if [ -z "$r" ]; then
		for t in /proc/$1/task/*; do r=$(readlink $t/root 2>/dev/null) && [ -n "$r" ] && break; done
	fi
	echo "$r"
}

# sshd processes rooted in the chroot. $1 = listener: only the listener; all: also sshd-session/sshd-auth.
chroot_sshd_pids() {
	for d in /proc/[0-9]*; do
		p=${d#/proc/}
		# shell builtin on purpose: one fork per process made each check take ~28 s on the tablet
		c=
		{ read -r c <"$d/comm"; } 2>/dev/null
		case "$c" in
		sshd) ;;
		sshd-session | sshd-auth) [ "$1" = all ] || continue ;;
		*) continue ;;
		esac
		[ "$(proc_root "$p")" = "$R" ] && echo "$p"
	done
}

# True when the chroot's only sshd listener is the strict one: started with $CONF and bound to loopback only.
strict_running() {
	pids=$(chroot_sshd_pids listener)
	[ -n "$pids" ] || return 1
	for p in $pids; do
		tr '\0' ' ' <"/proc/$p/cmdline" 2>/dev/null | grep -q "sshd_config.fedora-tab" || return 1
	done
	loopback_only
}

stop_sshd() {
	pids=$(chroot_sshd_pids all)
	[ -n "$pids" ] || return 0
	kill $pids 2>/dev/null
	i=0
	while [ "$i" -lt 10 ] && [ -n "$(chroot_sshd_pids all)" ]; do sleep 0.3; i=$((i + 1)); done
	pids=$(chroot_sshd_pids all)
	[ -n "$pids" ] && kill -9 $pids 2>/dev/null && sleep 0.3
	if [ -n "$(chroot_sshd_pids all)" ]; then
		say "FAILED to stop ($1): pids $(chroot_sshd_pids all | tr '\n' ' ')still running"
		return 1
	fi
	say "stopped ($1)"
}

start_sshd() {
	if [ ! -f "$R$CONF" ]; then
		say "NOT started: $CONF is missing in the Fedora rootfs (install the current Fedora-side files)"
		return 1
	fi
	if [ -n "$(listeners)" ]; then
		say "NOT started: port 22 is still in use by something outside the chroot"
		return 1
	fi
	mkdir -p "$R/run/sshd"
	if ! chroot "$R" /usr/sbin/sshd -t -f "$CONF"; then
		say "NOT started: $CONF failed sshd -t"
		return 1
	fi
	chroot "$R" /usr/sbin/sshd -f "$CONF" || { say "NOT started: sshd exited with an error"; return 1; }
	i=0
	while [ "$i" -lt 10 ] && ! loopback_only; do sleep 0.3; i=$((i + 1)); done
	if strict_running; then
		say "listening on 127.0.0.1:22 (keys only); adb forward tcp:2222 tcp:22 && ssh -p 2222 <user>@localhost"
	else
		stop_sshd "listener was not loopback-only after start"
		return 1
	fi
}

case "$1" in
start)
	if [ ! -e "$FLAG" ]; then
		stop_sshd "SSH is disabled"
		say "off (opt-in: touch $FLAG)"
	elif strict_running; then
		say "already listening on 127.0.0.1:22 (keys only)"
	else
		[ -n "$(chroot_sshd_pids listener)" ] && stop_sshd "replacing a listener that was not the strict loopback one"
		start_sshd
	fi
	;;
enforce)
	if [ ! -e "$FLAG" ]; then
		stop_sshd "SSH is disabled"
	elif [ -n "$(chroot_sshd_pids listener)" ] && ! strict_running; then
		stop_sshd "listener was not the strict loopback one"
	fi
	;;
stop)
	stop_sshd "requested"
	;;
status)
	l=$(listeners)
	say "port 22 listeners: ${l:-none}; chroot sshd pids: $(chroot_sshd_pids all | tr '\n' ' ')"
	;;
*)
	echo "usage: $0 start|enforce|stop|status" >&2
	exit 2
	;;
esac
