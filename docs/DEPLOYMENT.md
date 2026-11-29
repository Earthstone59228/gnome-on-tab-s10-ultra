# Deployment notes

This source snapshot matches the SM-X926B setup on firmware X926BXXS9DZG1. The session replaces Android's SurfaceFlinger display owner while GNOME runs, then restores it. Keep the supervisor and restore helper together; use the time-boxed launcher.

Read [the architecture](ARCHITECTURE.md) first. It explains which process owns the display and why the Android and Fedora helpers run together. This page is a map of the files and external inputs needed for another installation. It is not a one-command installer.

## Prepare the Fedora rootfs

The tested filesystem is Fedora 44 aarch64 at `/data/fedora`, with GNOME Shell 50.5 and Mutter 50.5. It began with Fedora's official aarch64 container-base rootfs. Extract an OCI rootfs layer with its symlinks, file modes, and ownership preserved; the tested first extraction needed a repair pass because Android's toybox tar rejected absolute symlink targets. Verify `/data/fedora/bin/bash`, `/data/fedora/etc/shadow`, and executable `/data/fedora/usr/bin/python3` before building on top of it.

The runner expects Python 3 and PyGObject, D-Bus, NetworkManager, PipeWire, PulseAudio tools, GStreamer, eudev, GNOME settings daemons, and Xwayland. The exact installed core versions are in [the architecture](ARCHITECTURE.md#tested-package-baseline). The rootfs must also have a writable `/tmp`, a private `/run`, and the bind mounts installed by `fedora-enter.sh`. `dnf` inside the chroot needs `TMPDIR=/tmp` rather than Android's inherited temporary directory.

The graphics path expects the tablet's vendor libraries under `/usr/local/lib/hybris-vendor`, a libhybris build under `/usr/local/lib/hybris` and `/usr/local/lib/hybris-wl`, and the local native helpers below. These libraries depend on the firmware and cannot be substituted with generic Mali downloads.

## Device-specific graphics inputs

The working library set was assembled from the *same tablet and firmware*, then placed in the Fedora rootfs. Source locations are `/apex/com.android.runtime/lib64/bionic/` for bionic `libc`, `libm`, and `libdl`; `/apex/com.android.vndk.v34/lib64/` for VNDK dependencies; `/system/lib64/` for the system versions of `libbinder`, `libbinder_ndk`, `libc++`, `libui`, and `libdrm`; and `/vendor/lib64/` for the Mali and MediaTek vendor libraries. The system versions of the binder, C++, and UI libraries matter: their VNDK versions lacked symbols the working stack needed. Resolve the transitive `DT_NEEDED` closure with `readelf -d`, then verify every name resolves in the staged directory. Keep originals on the tablet untouched; all adaptation happens to copies inside Fedora.

[`vendor-library-names.txt`](vendor-library-names.txt) records the filenames in the working staged closure without publishing any library bytes. It is an inventory for comparison, not a list of packages to download from an unrelated firmware.

The tested libhybris setup also used a staged-copy bionic TLS compatibility change and a gralloc compatibility layer. `src/hybris/ui_compat_ahb.c` is the source for that layer. `src/hybris/build.sh` pins the upstream libhybris revision and applies the local patches; it needs an aarch64 Fedora sysroot, Android headers, Clang, and an Android NDK linker. Device-matched libraries and the compat layer must be built and staged separately. The build script is a starting point and has not been rerun from a clean checkout as a release gate.

No vendor binaries or entire Fedora filesystem are bundled. The tested firmware and the matching stock kernel are essential inputs.

## Native build outputs

| Source | Required output in the tested layout | Build environment |
| --- | --- | --- |
| `src/native/defex_off.c`, `src/native/Makefile` | `/data/local/tmp/defex_off.ko` | Matching Samsung kernel build tree |
| `src/native/sfsentinel.c` | `/data/local/tmp/sfsentinel` | Android NDK and device-matched binder libraries |
| `src/native/runas.c` | `/data/local/tmp/runas` | Static aarch64 build |
| `src/native/mastercheck.c` | `/data/fedora/usr/local/bin/mastercheck` | Fedora aarch64 |
| `src/native/gnome_gbm_shim.c` | `/data/fedora/usr/local/lib/gnome_gbm_shim.so` | Fedora aarch64 plus Android/DRM/EGL headers |
| `src/native/outline-atomics-shim.c` | `/data/fedora/usr/local/lib/liboutline-atomics-shim.so` | aarch64 Clang with `-mno-outline-atomics` |
| `src/native/wlan_keepup_shim.c` | `/data/fedora/usr/local/lib/wlan_keepup_shim.so` | Fedora aarch64 |
| `src/native/libtls-padding.c` | `/data/fedora/usr/local/lib/libtls-padding.so` | Fedora aarch64 |
| `src/native/nautilus_root_shim.c` | `/data/fedora/usr/local/lib/libnautilus_root_shim.so` | Fedora aarch64; optional Files integration |
| `src/hybris/ui_compat_ahb.c` | `/data/fedora/usr/local/lib/hybris-vendor/libui_compat_layer.so` | Android NDK and matching `libui`/`libnativewindow` |

The `src/native/Makefile` builds only the kernel module. Other outputs were built individually during development and need a cross-build recipe adapted to the reader's toolchain. Android binaries and Fedora binaries use different C libraries; do not interchange them.

The host cross-build used Clang targeting aarch64 glibc, a Fedora 44 aarch64 RPM sysroot, and `ld.lld` from the Android 14 6.1 DDK container. [`src/toolchain/ld.lld-podman-wrapper.sh`](../src/toolchain/ld.lld-podman-wrapper.sh) is the original linker wrapper; it maps `/tmp` into that container, so its build directory must live under `/tmp` unless the wrapper is changed. The Android-side `sfsentinel` uses the Android NDK and the matching device's binder libraries instead of the Fedora sysroot.

## Stage the text assets

Run `bash scripts/assemble-stage.sh` on the host. It creates `out/stage/` with three trees:

| Tree | Destination on tablet |
| --- | --- |
| `android/data/local/tmp/` | `/data/local/tmp/` |
| `fedora/` | `/data/fedora/` |
| `termux/home/` | Termux home directory |

Review the tree and copy its contents to the corresponding destinations from an already-rooted environment. Preserve executable modes, ownership, and SELinux labels on existing tablet files. The Termux audio bridge uses the included `start-audio-bridge.sh` and needs Termux PulseAudio with the AAudio sink module available. The sensor feed needs Termux:API, `termux-sensor`, `socat`, `flock`, `timeout`, and external app commands enabled. Fedora's camera path needs the GStreamer OpenH264 decoder and PipeWire sink plugins.

Camera and microphone integration use the open-source [scrcpy v4.1 server](https://github.com/Genymobile/scrcpy/releases/tag/v4.1). `android-bridge.sh` expects its server JAR at `/data/local/tmp/scrcpy/scrcpy-server-v4.1.jar` and copies it to `/data/local/tmp/scrcpy-server-v4.1.jar` as needed. The JAR is not included here. Verify the release checksum before using a copy from outside the official release.

The stage script installs `pkexec-chroot-wrapper.sh` under the executable name `/usr/local/bin/pkexec`, which Mutter's backlight helper expects. Fedora's `android-bt`, `android-camera`, and `android-bluetooth-app` stay in `/usr/local/bin`; `gnome-shell-session-runner.sh` and `gnome-peripherals.sh` go under Fedora's `/root` because the supervisor calls those absolute paths. The stage tree does not contain the native build outputs above or proprietary libraries.

The stage also includes the tested GLVND vendor JSON and the active input rules. The private eudev rules directory must contain the included `60-input-id`, touchscreen, S Pen, and minimal chroot rules; do not expose Android's real `/dev` to the stock broad udev rules. `local-overrides.quirks` supplies the S Pen resolution hint. These input files were read from the working tablet and contain no device serials or Wi-Fi configuration.

For GNOME Files (Nautilus), the tested rootfs also changes `/usr/share/applications/org.gnome.Nautilus.desktop`: set `DBusActivatable=false` and set both `Exec` entries to `env LD_PRELOAD=/usr/local/lib/libnautilus_root_shim.so nautilus`. Apply those changes to the Fedora-installed desktop file so its translations and metadata remain intact.

The GNOME resource overlays under `integration/gnome-shell-fixes` replace select JavaScript modules via `G_RESOURCE_OVERLAYS`. Most were written against GNOME Shell 50.4 and run unchanged on the tested 50.5; a different shell version needs the changes rebased. The extensions under `integration/extensions` are staged to `/usr/local/share/gnome-shell/extensions`. `screen-blank-cover@fedora-tab` handles the power key, book cover, lock screen, and blanking without powering off the panel. It supersedes `screen-blank@fedora-tab`.

The Bluetooth daemon in `src/btd` is staged to `/usr/local/lib/btd`. It needs a Python virtual environment at `/opt/btb-venv` with Bumble 0.0.236. It stores bonding keys in `/var/lib/btd/keys.json`, which is device-specific and not part of this repository.

The unprivileged session (`/usr/local/etc/session-nonroot`) needs the `tab` user (uid 41000, home `/root` with mode 1770 and group 41000), `/usr/bin/setpriv`, and the two D-Bus policy files in `config/dbus`. `tablet-do` runs `/usr/local/libexec/tablet-priv/<action>` through `sudo -n`. That needs a sudoers rule that lets `tab` run exactly those scripts. The rule on the tested tablet is not readable without root, so it is not included; write one that names each script.

## Session helpers and outside inputs

The supervisor depends on helpers in `/data/local/tmp`: `fedora-session-ime.sh` (swaps Android's keyboard for an inert one while GNOME owns the display), `fedora-android-ram.sh` (stops Secure Folder and four Samsung background apps for the session; opt out with `/data/local/tmp/no-android-ram-hook`), `audio-watchdog2.sh`, `fedora-gnome-display.sh`, `session-dp-hotplug.sh` and `dp-hotplug-enable.sh`.

Two of these inputs are built from this repository:

- The Android input-method app `org.fedora.sessionime`, with the service `.InertIme`. The session does not start without it. Build it on the host with `IME_KS_PASS=<passphrase> bash src/inert-ime/build.sh` (Android SDK platform 36, build-tools 36.0.0, and a JDK). The script creates a local signing key under `src/inert-ime/private/`; keep it out of git. Install `src/inert-ime/build/fedora-session-inert-ime.apk` for user 0.
- `/data/local/tmp/runas`, built from `src/native/runas.c`. It posts the "session is starting" notifications as the shell user. Without it the notifications fail silently.

Two optional hooks are not included, and the scripts skip them when absent: `ramblast.sh` and `mullvad-down.sh`.

The launcher refuses to start a session unless `/data/local/tmp/.fedora-ime-runtime-admitted` exists and every SHA-256 hash in it matches. Create it as root after installing the files, and again whenever one of them changes:

```sh
cd /data/local/tmp
sha256sum "$(pm path org.fedora.sessionime | sed 's/^package://')" \
  "$PWD/fedora-session-ime.sh" "$PWD/fedora-android-settings.sh" "$PWD/fedora-android-ram.sh" \
  "$PWD/fedora-session-gnome-shell.sh" "$PWD/fedora-gnome-display.sh" \
  "$PWD/session-dp-hotplug.sh" "$PWD/dp-hotplug-enable.sh" \
  /data/fedora/usr/local/bin/gnome-display-transition.py \
  /data/fedora/usr/local/bin/fake_sessionmanager.py \
  /data/fedora/usr/local/lib/udev/rules.d/99-dp-hotplug-synth.rules > .fedora-ime-runtime-admitted
```

## Lock screen

The lock screen is armed only when `fake_gdm.py` owns `org.gnome.DisplayManager`, the session user has a password in `/etc/shadow`, and both lock overlays are installed: `ui/shellDBus.js` and `ui/unlockDialog.js`. Both are copies of GNOME Shell 50.5. The runner checks the shell version and leaves the lock disabled on any other version, because one overlay without the other is either a bypass or a lock-out.

The password is the only way to unlock. Upstream GNOME Shell lets any session-bus process dismiss the lock with `org.gnome.ScreenSaver.SetActive(false)`; the `shellDBus.js` overlay refuses that call while the screen is locked. Real GDM finishes an unlock through logind, which does not exist here. Instead, `unlockDialog.js` unlocks when the shell's own verifier reports success on its private connection to `fake_gdm.py`. If you forget the password, hold both volume keys for three seconds to return to Android, then set a new one with `passwd` inside the chroot.

Upgrading from an earlier install: older builds shipped a recovery-code unlock (`fake-gdm-recovery`, `/etc/fake-gdm/recovery`, `/data/local/tmp/fedora-unlock.sh`). The runner and `fedora-enter.sh` delete these files on every start. Restart the whole session after upgrading (Power Off, then start GNOME again). Log Out restarts only GNOME Shell and keeps the old runner environment.

## SSH

SSH is off by default. `fedora-enter.sh` calls `fedora-ssh.sh start`, which starts sshd only when `/data/local/tmp/fedora-ssh-enable` exists. sshd then reads only `/etc/ssh/sshd_config.fedora-tab` (from `config/ssh`): it listens on 127.0.0.1:22, accepts public keys only, and refuses passwords. That file does not include the stock `sshd_config`, because sshd adds `ListenAddress` values from every file it reads. Keys go in `/etc/ssh/authorized_keys/<user>` or the user's `~/.ssh/authorized_keys`.

The laptop reaches it through adb:

```sh
adb shell su -c 'touch /data/local/tmp/fedora-ssh-enable && sh /data/local/tmp/fedora-ssh.sh start'
adb forward tcp:2222 tcp:22
ssh -p 2222 <user>@localhost
```

When the flag is absent, `fedora-ssh.sh start` stops any sshd running in the chroot, including an older listener on all addresses. `fedora-restore.sh` runs `fedora-ssh.sh enforce` at the end of every session: it never starts sshd, and it stops sshd when SSH is disabled or the listener is not the strict loopback one. To turn SSH off, remove the flag and run `sh /data/local/tmp/fedora-ssh.sh stop`. Stopping also ends open SSH logins.

## Check and launch

Before launching, check `sh -n` on the Android shell files and `bash -n` on the Fedora shell files. Check that the device copy and host source hashes match, and that `/data/fedora/usr/local/lib/gnome_gbm_shim.so`, `/data/fedora/usr/local/bin/fake_logind.py`, `/data/local/tmp/sfsentinel`, `/data/fedora/usr/local/bin/mastercheck`, and executable `/data/local/tmp/fedora-restore.sh` exist. The launcher checks several of these prerequisites before it stops Android's display service.

In an already-rooted shell:

```sh
sh /data/local/tmp/fedora-enter.sh
sh /data/local/tmp/fedora-session-gnome-shell.sh 15
```

The argument is a maximum duration in minutes. GNOME Power Off or holding both volume keys for three seconds ends it early. GNOME Log Out starts a fresh GNOME session without returning to Android. The supervisor calls `fedora-restore.sh` to return the display to Android. The session log is `/data/local/tmp/fedora-session-gnome-shell.log`.

## Known gaps

The GNOME desktop and GPU compositor work on the tested tablet. General OpenGL and Vulkan applications are broken or incomplete; the [graphics experiments](../experiments/graphics/README.md) contain partial gl4es results. The source tree has no firmware images, proprietary libraries, prebuilt module, or device-specific keys and dumps. A fresh device still needs a matching Fedora rootfs, native builds, and vendor library extraction. There is no verified one-command clean-device installation yet.
