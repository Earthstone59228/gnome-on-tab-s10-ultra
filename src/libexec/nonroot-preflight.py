#!/usr/bin/python3
"""Read-only root dependency inventory. No device nodes are opened."""
import grp
import json
import os
from pathlib import Path
import re
import sys

UID = 41000
GROUPS = sorted({41000, 3003, 1023} | {
    group.gr_gid for group in grp.getgrall() if "tab" in group.gr_mem
})
PREFIXES = ("/dev/", "/sys/", "/run/", "/proc/sys/")
PATTERN = re.compile(r"/sys/|/dev/|/proc/sys|\bnsenter\b|/data/local/tmp/root|\bandroid-[\w-]*|/root\b")
errors = 0


def report_error(where, error):
    global errors
    errors += 1
    print("ERROR", where, str(error))


def processes():
    result = []
    for proc in sorted(Path("/proc").iterdir(), key=lambda p: int(p.name) if p.name.isdecimal() else -1):
        if not proc.name.isdecimal() or int(proc.name) == os.getpid():
            continue
        try:
            if not os.path.samestat(proc.joinpath("root").stat(), Path("/").stat()):
                continue
            command = proc.joinpath("cmdline").read_bytes().split(b"\0")
            command = [arg.decode(errors="replace") for arg in command if arg]
            comm = proc.joinpath("comm").read_text().strip()
            result.append((proc, comm, command))
        except (FileNotFoundError, ProcessLookupError):
            continue
        except PermissionError as error:
            report_error(str(proc), error)
    return result


def is_shell(comm, command):
    return comm in {"gnome-shell", ".gnome-shell-rea"} or bool(
        command and Path(command[0]).name in {"gnome-shell", ".gnome-shell-real"}
    )


def access_as_tab(requests):
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(reader)
        try:
            os.setgroups(GROUPS)
            os.setresgid(UID, UID, UID)
            os.setresuid(UID, UID, UID)
            status = Path("/proc/self/status").read_text()
            caps = next(line.split()[1] for line in status.splitlines() if line.startswith("CapEff:"))
            if os.getresuid() != (UID, UID, UID) or int(caps, 16):
                raise RuntimeError("uid drop left unexpected credentials/capabilities")
            answer = {"checks": [os.access(path, mode, effective_ids=True) for path, mode in requests]}
        except Exception as error:
            answer = {"error": str(error)}
        with os.fdopen(writer, "w") as stream:
            json.dump(answer, stream)
        os._exit(0)
    os.close(writer)
    with os.fdopen(reader) as stream:
        answer = json.load(stream)
    _, status = os.waitpid(pid, 0)
    if status or "error" in answer:
        raise RuntimeError(answer.get("error", "credential child failed"))
    return answer["checks"]


print("INFO uid=41000 gid=41000 supplementary_groups=" + ",".join(map(str, GROUPS)))
peers = processes()
shells = [(proc, comm, argv) for proc, comm, argv in peers if is_shell(comm, argv)]
fd_records = []
if not shells:
    print("SKIP session-process FDs: no running gnome-shell in this chroot; runtime dependencies unmeasured")
else:
    print("INFO session present; conservatively scan every process rooted in this chroot")
    for proc, comm, command in peers:
        print("PROCESS", proc.name, comm, json.dumps(command))
        try:
            fds = sorted(proc.joinpath("fd").iterdir(), key=lambda p: int(p.name))
        except FileNotFoundError:
            print("SKIP process exited", proc.name)
            continue
        except PermissionError as error:
            report_error(str(proc / "fd"), error)
            continue
        for fd in fds:
            try:
                path = os.readlink(fd)
                if path.startswith("/data/fedora/"):
                    path = path[len("/data/fedora"):]
                if not path.startswith(PREFIXES):
                    continue
                if path.endswith(" (deleted)"):
                    print("SKIP deleted FD", proc.name, fd.name, json.dumps(path))
                    continue
                info = proc.joinpath("fdinfo", fd.name).read_text()
                flags = int(next(line.split()[1] for line in info.splitlines() if line.startswith("flags:")), 8)
                mode = os.F_OK
                if not flags & os.O_PATH:
                    mode = {os.O_RDONLY: os.R_OK, os.O_WRONLY: os.W_OK,
                            os.O_RDWR: os.R_OK | os.W_OK}[flags & os.O_ACCMODE]
                fd_records.append((proc.name, comm, fd.name, path, flags, mode))
            except (FileNotFoundError, ProcessLookupError):
                print("SKIP FD closed during scan", proc.name, fd.name)
            except (OSError, ValueError, StopIteration) as error:
                report_error(str(fd), error)

if fd_records:
    try:
        checks = access_as_tab([(row[3], row[5]) for row in fd_records])
        for row, allowed in zip(fd_records, checks):
            pid, comm, fd, path, flags, mode = row
            print("ACCESS" if allowed else "DEPENDENCY", "pid=" + pid, "comm=" + comm,
                  "fd=" + fd, "flags=" + oct(flags), "access=" + str(mode), json.dumps(path))
    except Exception as error:
        report_error("forked uid41000 access checks", error)
else:
    # Exercise the uid-drop/access mechanism without claiming a session check passed.
    try:
        access_as_tab([("/", os.X_OK)])
        print("INFO uid41000 access child ran with zero effective capabilities; no session FD result inferred")
    except Exception as error:
        report_error("forked uid41000 access mechanism", error)

home = Path("/root")
if shells:
    try:
        entries = shells[0][0].joinpath("environ").read_bytes().split(b"\0")
        env = dict(entry.split(b"=", 1) for entry in entries if b"=" in entry)
        home = Path(os.fsdecode(env.get(b"HOME", b"/root")))
    except OSError as error:
        report_error("session HOME", error)
roots = [Path("/usr/local/bin"), Path("/usr/local/lib"),
         home / ".local/share/gnome-shell/extensions", Path("/usr/share/gnome-shell/extensions")]
files = hits = binaries = 0
for top in roots:
    if not top.is_dir():
        print("SKIP static scan directory absent", str(top))
        continue
    print("SCAN", str(top))
    for directory, dirs, names in os.walk(top, followlinks=False, onerror=lambda e: report_error("walk", e)):
        dirs.sort()
        for name in sorted(names):
            path = Path(directory) / name
            try:
                if path.is_symlink():
                    print("REFERENCE symlink", str(path), "->", os.readlink(path))
                    continue
                if not path.is_file():
                    continue
                with path.open("rb") as stream:
                    if b"\0" in stream.read(8192):
                        binaries += 1
                        continue
                files += 1
                with path.open(errors="replace") as stream:
                    for number, line in enumerate(stream, 1):
                        if PATTERN.search(line):
                            hits += 1
                            print("REFERENCE", str(path) + ":" + str(number) + ":", line.rstrip())
            except OSError as error:
                report_error(str(path), error)
print("SUMMARY session_shells=%d fd_paths=%d text_files=%d binary_files=%d reference_lines=%d errors=%d" %
      (len(shells), len(fd_records), files, binaries, hits, errors))
print("INFO static references include comments/backups; review before whitelisting; SKIP is not PASS")
sys.exit(1 if errors else 0)
