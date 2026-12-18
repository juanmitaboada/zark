# Copyright 2026 Juanmi Taboada
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Mode full: zark built, installed, backed up and recovered, after the install.

Like bench/run.py, this module starts virtual machines and talks to the
network, so it holds order and timing only; the decisions live in tested
modules (zark's questions in bench/drive.py, the readings in
bench/zarkcheck.py, the leak verdict in bench/leak.py). It is excluded from
coverage by name (sonar-project.properties).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from bench import (
    console,
    drive,
    iso,
    qemu,
    remaster,
    seed,
    vm,
    zarkcheck,
)
from bench.qmp import Qmp, QmpError
from bench.report import Check
from bench.run import (
    QMP_IO_TIMEOUT_S,
    Run,
    StepFailed,
    _common,
    _screens,
    check_layout,
    collect,
    finish,
    free_port,
    guest,
    guest_leak_check,
    guest_reading,
    inspect,
    log,
    machine,
    power_off,
    prove_secure_boot,
    remaster_iso,
    secrets_to_boot,
    ssh_argv,
    start,
    unlock_to_ssh,
)

# Mode full: zark built, installed, backed up and recovered (steps 4 to 6).
REPO = Path(__file__).resolve().parents[1]
USB_SERIAL = "ZB0Q3USB0001"  # invented, as every serial the bench gives
NEW_DISK_SERIAL = "ZB0Q3NEW0001"
BACKUP_DISK_SIZE = "32G"
NEW_DISK_SIZE = "40G"
APT_IDLE_TIMEOUT_S = 600
LIVE_SSH_TIMEOUT_S = 900
USB_WAIT_S = 120
MARKER_BYTES = 1 << 20
MARKER_PATHS = ("/root/zark-bench-marker", f"/home/{seed.USERNAME}/zark-bench-marker")
# Each zark command's limit, near ten times its longest measured time (runs
# 46362238432 and 46370015143: setup 10, prepare 85, backup 50, recover 144,
# finish 39 s), so that mode full's waits fit the steps' budget.
ZARK_LIMIT_S = {"setup": 300, "prepare": 900, "backup": 600, "recover": 1200, "finish": 600}
# apt, apt-get, dpkg, apt's daily script and unattended-upgrade itself, not
# its shutdown helper, which waits for ever by design.
APT_BUSY = r"(^|/)(apt|apt-get|dpkg|apt\.systemd\.daily)( |$)|/unattended-upgrade( |$)"


# ── mode full: zark built, installed, backed up, recovered (Q3) ────────────


def build_zark(run: Run) -> None:
    """The package and the release tarball, from the commit checked out (Q3-1a)."""
    src = run.work / "src"
    run.sh(["git", "-C", str(REPO), "worktree", "remove", "--force", str(src)])
    shutil.rmtree(src, ignore_errors=True)
    for old in run.work.glob("zark_*"):
        old.unlink()
    run.must(["git", "-C", str(REPO), "worktree", "add", "--detach", str(src), "HEAD"])
    commit = run.must(["git", "-C", str(src), "rev-parse", "HEAD"]).strip()
    # make deb runs make dist; both write next to the tree (Makefile:281, :543).
    began = time.monotonic()
    run.must(["make", "-C", str(src), "deb"])
    debs = sorted(run.work.glob("zark_*_amd64.deb"))
    tarballs = sorted(p for p in src.glob("zark_*.tar.gz") if ".orig." not in p.name)
    if len(debs) != 1 or len(tarballs) != 1:
        raise StepFailed(f"make deb left {len(debs)} .deb and {len(tarballs)} tarball(s)")
    run.deb, run.tarball = debs[0], tarballs[0]
    fields = run.must(["dpkg-deb", "-f", str(run.deb), "Version", "Depends"])
    match = VERSION_RE.search((src / "lib" / "config.py").read_text(encoding="utf-8"))
    run.zark_version = match.group(1) if match else ""
    record = {
        "commit": commit,
        "version": run.zark_version,
        "seconds": round(time.monotonic() - began, 1),
        "control": fields.strip().splitlines(),
        **{
            kind: {"name": p.name, "bytes": p.stat().st_size, "sha256": iso.sha256_file(p)}
            for kind, p in (("deb", run.deb), ("tarball", run.tarball))
        },
    }
    run.keep("zark", "build.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


# zark's own version, read as debian/rules reads it.
VERSION_RE = re.compile(r'^VERSION = "([^"]+)"', re.M)


def scp_to_guest(run: Run, local: Path, remote: str) -> None:
    """A file into the guest, as the bench user."""
    assert run.key is not None
    run.must(
        [
            "scp",
            "-i",
            str(run.key),
            "-P",
            str(run.ssh_port),
            "-o",
            "BatchMode=yes",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            f"UserKnownHostsFile={run.path('ssh', 'known_hosts')}",
            str(local),
            f"{seed.USERNAME}@127.0.0.1:{remote}",
        ]
    )


def keep_guest(run: Run, where: str, name: str, command: str) -> str:
    """A read-only command in the guest, as root, its output kept as out/<where>/<name>."""
    text = guest(run, command).decode("utf-8", "replace")
    run.keep(where, name).write_text(text, encoding="utf-8")
    return text


def apt_idle(run: Run) -> None:
    """apt's timers off, and apt idle, before zark runs (Q3-4a)."""
    guest(run, "systemctl disable --now apt-daily.timer apt-daily-upgrade.timer")
    began = time.monotonic()
    idle = 0
    while time.monotonic() - began < APT_IDLE_TIMEOUT_S:
        busy = run.sh(ssh_argv(run, f"pgrep -f '{APT_BUSY}'"), timeout_s=60)
        # pgrep exits 1 when nothing matches: two idle reads in a row.
        idle = idle + 1 if busy.returncode == 1 else 0
        if idle >= 2:
            waited = round(time.monotonic() - began, 1)
            run.keep("guest-installed", "apt-idle.txt").write_text(
                f"apt idle after {waited} s\n", encoding="utf-8"
            )
            return
        time.sleep(5)
    raise StepFailed(f"apt still busy after {APT_IDLE_TIMEOUT_S} s")


def system_key(run: Run) -> None:
    """rpool's raw key, into memory only, as a needle for the host's search (Q3-5a)."""
    key = guest(run, "cat /run/keystore/rpool/system.key")
    if len(key) < 16:
        raise StepFailed(f"the system key read back has {len(key)} bytes")
    run.byte_secrets.append(key)
    log(f"   rpool's key read: {len(key)} bytes, kept in memory as a needle")


def write_marker(run: Run) -> None:
    """Random data that must come back after the recover (Q3-7a); it opens nothing."""
    data = os.urandom(MARKER_BYTES)
    run.must(ssh_argv(run, "sudo -n tee " + " ".join(MARKER_PATHS) + " >/dev/null"), stdin=data)
    digest = hashlib.sha256(data).hexdigest()
    run.marker_sha256 = digest
    record = {"paths": list(MARKER_PATHS), "bytes": len(data), "sha256": digest}
    run.keep("zark", "marker.json").write_text(
        json.dumps(record, indent=2) + "\n", encoding="utf-8"
    )


def install_zark(run: Run) -> None:
    """The package into the installed system, as apt installs a release's .deb."""
    assert run.deb is not None
    scp_to_guest(run, run.deb, f"/tmp/{run.deb.name}")
    guest(run, "apt-get update -q")
    guest(run, f"env DEBIAN_FRONTEND=noninteractive apt-get install -y -q /tmp/{run.deb.name}")
    shown = keep_guest(run, "guest-installed", "zark-version.txt", "zark --version")
    keep_guest(run, "guest-installed", "zark-package.txt", "dpkg-query -W zark")
    run.checks(
        "zark-installed",
        [
            Check(
                "version",
                bool(run.zark_version) and run.zark_version in shown,
                (shown.strip().splitlines() or [""])[0],
            )
        ],
    )


def _progress(run: Run) -> Callable[[], str]:
    """Reads /run/zark/progress.json in the guest; "" when there is none."""

    def poll() -> str:
        try:
            got = run.sh(ssh_argv(run, "sudo -n cat /run/zark/progress.json"), timeout_s=30)
        except subprocess.TimeoutExpired:
            return ""
        return got.stdout.decode("utf-8", "replace") if got.returncode == 0 else ""

    return poll


def _ended(proc: subprocess.Popen[bytes]) -> int:
    """The SSH session's exit status (the command's), its input closed first."""
    try:
        if proc.stdin is not None:
            proc.stdin.close()
    except OSError:
        pass
    try:
        return proc.wait(timeout=60)
    except subprocess.TimeoutExpired:
        proc.kill()
        return proc.wait()


def run_zark(  # pylint: disable=too-many-arguments
    run: Run, where: str, command: str, remote: str, passphrase: str, expect: drive.Expect
) -> tuple[bytes, Check]:
    """One zark command under a pty in the guest, answered from its table (Q3-3a)."""
    argv = ssh_argv(run, remote, tty=True)
    qemu.assert_no_secret(argv, run.secrets)
    with run.keep("commands.log").open("a", encoding="utf-8") as f:
        f.write(" ".join(argv) + "\n")
    path = run.keep("zark", f"{where}-{command}.transcript")
    # Outlives this call only until _ended() below.
    proc = subprocess.Popen(  # pylint: disable=consider-using-with
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    assert proc.stdin is not None and proc.stdout is not None
    os.set_blocking(proc.stdout.fileno(), False)
    try:
        with path.open("wb") as transcript:
            outcome = drive.Session(
                drive.TABLES[command],
                expect,
                drive.pty_reader(proc.stdout.fileno()),
                drive.pipe_writer(proc.stdin),
                _progress(run),
                passphrase,
                transcript,
            ).run(ZARK_LIMIT_S[command])
    finally:
        status = _ended(proc)
    run.keep("zark", f"{where}-{command}.questions.json").write_text(
        json.dumps({"exit": status, "asked": outcome.asked}, indent=2) + "\n", encoding="utf-8"
    )
    output = path.read_bytes()
    return output, drive.verdict(command, status, output, outcome)


def plug_usb(run: Run, m: qemu.Machine, where: str) -> str:
    """The backup drive plugged in over QMP; its /dev/disk/by-id name in the guest."""
    q = Qmp.connect(m.qmp_socket, io_timeout_s=QMP_IO_TIMEOUT_S)
    try:
        q.execute("device_add", **qemu.usb_plug(USB_SERIAL))
    finally:
        q.close()
    deadline = time.monotonic() + USB_WAIT_S
    while True:
        names = guest(run, "ls -1 /dev/disk/by-id").decode("utf-8", "replace").splitlines()
        try:
            name = zarkcheck.by_id_name(names, USB_SERIAL)
        except zarkcheck.ReadBackError:
            if time.monotonic() > deadline:
                run.keep(where, "by-id.txt").write_text("\n".join(names) + "\n", encoding="utf-8")
                raise
            time.sleep(3)
            continue
        run.keep(where, "by-id.txt").write_text("\n".join(names) + "\n", encoding="utf-8")
        log(f"   backup drive: /dev/disk/by-id/{name}")
        return name


def zark_setup(run: Run, passphrase: str) -> None:
    """zark setup, then what it says it did."""
    timer_argv = ssh_argv(run, "systemctl is-active sanoid.timer")
    # Read by its output: is-active exits non-zero for any state but active.
    before = run.sh(timer_argv).stdout.decode("utf-8", "replace")
    _, check = run_zark(run, "installed", "setup", "sudo -n zark setup", passphrase, drive.Expect())
    conf = run.sh(ssh_argv(run, "test -s /etc/sanoid/sanoid.conf")).returncode == 0
    after = run.sh(timer_argv).stdout.decode("utf-8", "replace")
    snaps = guest(run, "zfs list -H -t snapshot -o name -r rpool/ROOT").decode()
    autosnaps = sum(1 for ln in snaps.splitlines() if "@autosnap_" in ln)
    run.checks(
        "zark-setup",
        [
            check,
            Check("sanoid-conf", conf, "/etc/sanoid/sanoid.conf"),
            zarkcheck.timer_check(before, after),
            Check(
                "first-snapshots", autosnaps > 0, f"{autosnaps} autosnap_ snapshot(s) in rpool/ROOT"
            ),
        ],
    )


def zark_prepare(run: Run, passphrase: str, m: qemu.Machine) -> None:
    """The backup drive plugged in, then zark prepare on its by-id name."""
    name = plug_usb(run, m, "guest-installed")
    remote = f"sudo -n zark prepare /dev/disk/by-id/{name}"
    _, check = run_zark(run, "installed", "prepare", remote, passphrase, drive.Expect())
    registry = guest(run, "cat /etc/zark/known_drives.json").decode("utf-8", "replace")
    run.checks("zark-prepare", [check, zarkcheck.registered_check(registry, "backup")])


def status_record(run: Run, where: str) -> dict[str, object]:
    """status.json kept, and its backup drive's entry."""
    text = keep_guest(run, f"guest-{where}", "status.json", "cat /var/lib/zark/status.json")
    return zarkcheck.status_drive(text, "backup")


def zark_backup(run: Run, passphrase: str, where: str, after: str = "") -> bytes:
    """zark backup on the plugged-in drive; its point recorded."""
    output, check = run_zark(
        run, where, "backup", "sudo -n zark backup", passphrase, drive.Expect()
    )
    entry = status_record(run, where)
    checks = [check, zarkcheck.last_run_check(entry, "last-run", after)]
    if where == "installed":
        run.point = str(entry.get("last_backup_point") or "")
        run.drive_guid = str(entry.get("guid") or "")
        listing = guest(
            run, "zfs list -Hp -t snapshot,bookmark -o name,creation -r rpool/ROOT"
        ).decode()
        run.point_label, label = zarkcheck.point_label(listing, run.point, run.drive_guid)
        checks.append(label)
    else:
        text = console.clean(output).decode("utf-8", "replace")
        try:
            checks.append(zarkcheck.anchors_kept(zarkcheck.plan_states(text)))
        except zarkcheck.ReadBackError as err:
            checks.append(Check("anchors-kept", False, str(err)))
    run.checks(f"zark-backup-{where}", checks)
    return output


def collect_zark(run: Run, where: str) -> None:
    """What zark left in the guest, for the record."""
    for name, command in zarkcheck.SYSTEM_READS.items():
        guest_reading(run, name, command, f"guest-{where}")


def power_down(run: Run, booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]]) -> None:
    """The guest that is up, shut down; it is no longer the current one."""
    if booted:
        power_off(run, *booted.pop())


def installed_steps(
    run: Run, passphrase: str, booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]]
) -> bool:
    """Step 4: zark on the installed system, a drive prepared, a backup."""
    m = booted[-1][1]
    done = (
        run.step("system-key", lambda: system_key(run))
        and run.step("apt-idle", lambda: apt_idle(run))
        and run.step("marker", lambda: write_marker(run))
        and run.step("zark-install", lambda: install_zark(run))
        and run.step("zark-setup", lambda: zark_setup(run, passphrase))
        and run.step("zark-prepare", lambda: zark_prepare(run, passphrase, m))
        and run.step("zark-backup", lambda: _ignore(zark_backup(run, passphrase, "installed")))
    )
    # Whatever happened above, the guest searches itself before it goes.
    run.step("collect-installed", lambda: collect_zark(run, "installed"))
    searched = run.step("guest-leak-check", lambda: guest_leak_check(run, "guest-installed"))
    return bool(done) and searched


def _ignore(_value: object) -> None:
    """A step's function whose value is not the step's verdict."""


def make_live_seed(run: Run) -> Path:
    """The live's CIDATA image: the bench user, its key, the SSH server (Q3-6a)."""
    assert run.key is not None
    public = run.key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    text = seed.render_cloud_config(seed.live_user_data(public))
    user_data, meta = run.path("seed", "live-user-data"), run.path("seed", "live-meta-data")
    user_data.write_text(text, encoding="utf-8")
    meta.write_text(seed.meta_data(f"zark-bench-live-{int(time.time())}"), encoding="utf-8")
    image = run.path("seed", "live-seed.img")
    image.unlink(missing_ok=True)
    run.must(seed.cloud_localds_cmd(image, user_data, meta))
    # No secret in it: kept as it is.
    run.keep("live-seed-user-data.txt").write_text(text, encoding="utf-8")
    return image


def boot_live(
    run: Run, vars_file: Path, booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]]
) -> None:
    """The live with the backup drive's port and the new blank disk; SSH from its seed."""
    assert run.remastered is not None
    image = make_live_seed(run)
    new = run.path("new.qcow2")
    new.unlink(missing_ok=True)
    run.must(["qemu-img", "create", "-q", "-f", "qcow2", str(new), NEW_DISK_SIZE])
    run.images.append(new)
    m = machine(run, "live", vars_file)
    run.ssh_port = free_port()
    argv = qemu.live_argv(
        m, run.remastered, image, new, NEW_DISK_SERIAL, run.path("backup.qcow2"), run.ssh_port
    )
    proc = start(run, "live", argv)
    run.keep("qemu-live.argv.json").write_text(json.dumps(argv) + "\n", encoding="utf-8")
    booted.append((proc, m))
    q: Qmp | None = None
    try:
        q = Qmp.connect(m.qmp_socket, io_timeout_s=QMP_IO_TIMEOUT_S)
    except (OSError, QmpError) as err:
        log(f"   no QMP session: {err}; no screens")
    try:
        deadline = time.monotonic() + LIVE_SSH_TIMEOUT_S
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise StepFailed(f"QEMU exited {proc.returncode} while the live started")
            if run.sh(ssh_argv(run, "true"), timeout_s=60).returncode == 0:
                run.guest_up = True
                run.seen_stages.add("live")
                return
            q = _screens(q, run, "live")
            time.sleep(15)
        # The live's serial lines and one more attempt's ssh -v, in the job log too.
        last = run.sh(["ssh", "-v", *ssh_argv(run, "true")[1:]], timeout_s=60).stderr
        lines = zarkcheck.live_timeout_lines(m.serial_log.read_bytes(), last)
        run.keep("live-ssh-timeout.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        log("\n".join(f"   live: {line}" for line in lines))
        raise StepFailed(f"no SSH in the live within {LIVE_SSH_TIMEOUT_S} s")
    finally:
        if q is not None:
            q.close()


def zark_recover(run: Run, passphrase: str, m: qemu.Machine) -> None:
    """The release tarball into /tmp, then zark recover onto the blank disk."""
    assert run.tarball is not None
    plug_usb(run, m, "guest-live")
    scp_to_guest(run, run.tarball, f"/tmp/{run.tarball.name}")
    guest(run, f"tar xzf /tmp/{run.tarball.name} -C /tmp")
    expect = drive.Expect(point=run.point, point_label=run.point_label, disk_serial=NEW_DISK_SERIAL)
    output, check = run_zark(
        run, "live", "recover", "sh -c 'cd /tmp/zark && sudo -n ./zark recover'", passphrase, expect
    )
    text = console.clean(output).decode("utf-8", "replace")
    run.anchored, not_anchored = zarkcheck.anchored_by_recover(text)
    run.checks("zark-recover", [check, zarkcheck.anchored_check(run.anchored, not_anchored)])


def collect_live(run: Run) -> None:
    """The live's own record of the recover."""
    for name, command in zarkcheck.LIVE_READS.items():
        guest_reading(run, name, command, "guest-live")


def live_steps(
    run: Run,
    vars_file: Path,
    passphrase: str,
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]],
) -> bool:
    """Step 5: the live, recover onto the new disk."""
    if not (
        run.step("live-remaster", lambda: remaster_iso(run, remaster.LIVE_ARGS, "live"))
        and run.step("live-boot", lambda: boot_live(run, vars_file, booted))
    ):
        return False
    m = booted[-1][1]
    done = (
        run.step(
            "live-secure-boot", lambda: prove_secure_boot(run, m, "guest-live", "live-secure-boot")
        )
        and run.step(
            # What the live has of recover's tools, and apt's lists (recorded).
            "live-tools",
            lambda: _ignore(guest_reading(run, "tools.txt", zarkcheck.LIVE_TOOLS, "guest-live")),
        )
        and run.step("zark-recover", lambda: zark_recover(run, passphrase, m))
    )
    # Whatever happened above, the live searches itself before it goes.
    run.step("collect-live", lambda: collect_live(run))
    return run.step("guest-leak-check-live", lambda: guest_leak_check(run, "guest-live")) and done


def boot_recovered(
    run: Run,
    passphrase: str,
    vars_file: Path,
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]],
) -> None:
    """The recovered disk alone, the backup drive unplugged; one passphrase."""
    m = machine(run, "recovered", vars_file)
    run.ssh_port = free_port()
    argv = qemu.recovered_argv(
        m, run.path("new.qcow2"), NEW_DISK_SERIAL, run.path("backup.qcow2"), run.ssh_port
    )
    proc = start(run, "recovered", argv)
    run.keep("qemu-recovered.argv.json").write_text(json.dumps(argv) + "\n", encoding="utf-8")
    unlock_to_ssh(run, passphrase, proc, m, "recovered")
    run.seen_stages.add("recovered")
    booted.append((proc, m))


def recovered_data(run: Run) -> None:
    """The marker files back, the drive's anchors, and every dataset step 4 had."""
    sums = guest(run, "sha256sum " + " ".join(MARKER_PATHS)).decode("utf-8", "replace")
    found: dict[str, str] = {}
    for line in sums.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            found[parts[1].strip()] = parts[0]
    bookmarks = keep_guest(
        run, "guest-recovered", "bookmarks.txt", "zfs list -H -t bookmark -o name -r rpool"
    )
    snaps = keep_guest(
        run, "guest-recovered", "bpool-snapshots.txt", "zfs list -H -t snapshot -o name -r bpool"
    )
    # Step 4's listing, taken by collect-installed (SYSTEM_READS).
    kept = run.out / "guest-installed" / "zfs-all.txt.out"
    installed = kept.read_text(encoding="utf-8", errors="replace") if kept.exists() else ""
    recovered = keep_guest(
        run, "guest-recovered", "datasets.txt", zarkcheck.SYSTEM_READS["zfs-all.txt"]
    )
    run.checks(
        "recovered-data",
        [
            *(
                zarkcheck.same_digest(f"marker {p}", run.marker_sha256, found.get(p, ""))
                for p in MARKER_PATHS
            ),
            zarkcheck.anchors_check(
                bookmarks.splitlines(), snaps.splitlines(), run.drive_guid, run.anchored
            ),
            zarkcheck.datasets_check(installed, recovered),
        ],
    )


def zark_finish(run: Run, passphrase: str) -> None:
    """zark finish, as the recovered system's first command (docs/GUIDE.md:258-263)."""
    _, check = run_zark(
        run, "recovered", "finish", "sudo -n zark finish", passphrase, drive.Expect()
    )
    run.checks("zark-finish", [check])


def recovered_steps(
    run: Run,
    vars_file: Path,
    passphrase: str,
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]],
) -> None:
    """Step 6: the recovered system boots, holds the data, backs up again."""
    if not run.step("recovered-boot", lambda: boot_recovered(run, passphrase, vars_file, booted)):
        return
    m = booted[-1][1]
    for name, fn in (
        (
            "recovered-secure-boot",
            lambda: prove_secure_boot(run, m, "guest-recovered", "recovered-secure-boot"),
        ),
        ("recovered-layout", lambda: check_layout(run, "guest-recovered", "recovered-layout")),
        ("recovered-data", lambda: recovered_data(run)),
    ):
        run.step(name, fn)

    def again() -> None:
        plug_usb(run, m, "guest-recovered")
        zark_backup(run, passphrase, "recovered", after=run.point)

    if run.step("zark-finish", lambda: zark_finish(run, passphrase)):
        run.step("zark-backup-again", again)
    run.step("collect-recovered", lambda: collect_zark(run, "recovered"))
    run.step("guest-leak-check-recovered", lambda: guest_leak_check(run, "guest-recovered"))


def make_backup_disk(run: Run) -> None:
    """The USB backup drive's blank image (Q3-2a)."""
    backup = run.path("backup.qcow2")
    backup.unlink(missing_ok=True)
    run.must(["qemu-img", "create", "-q", "-f", "qcow2", str(backup), BACKUP_DISK_SIZE])
    run.images.append(backup)


def _full_steps(
    run: Run, disk: Path, booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]]
) -> None:
    if not (
        run.step("build", lambda: build_zark(run))
        and _common(run)
        and run.step("inspect", lambda: inspect(run))
    ):
        return
    made = secrets_to_boot(run, disk, booted, lambda: make_backup_disk(run))
    if made is None:
        return
    passphrase, vars_file = made
    m = booted[-1][1]
    q2 = [
        run.step(name, fn)
        for name, fn in (
            ("secure-boot", lambda: prove_secure_boot(run, m)),
            ("layout", lambda: check_layout(run)),
            ("collect", lambda: collect(run)),
        )
    ]
    if not all(q2):
        # Steps 4 to 6 stand on Q2's checks; the guest still searches itself.
        run.step("guest-leak-check", lambda: guest_leak_check(run, "guest-installed"))
        return
    if not installed_steps(run, passphrase, booted):
        return
    power_down(run, booted)
    if not live_steps(run, vars_file, passphrase, booted):
        return
    power_down(run, booted)
    recovered_steps(run, vars_file, passphrase, booted)


def full_run(run: Run) -> int:
    """Mode full: Q2's install, then steps 4 to 6 (Q3)."""
    disk = run.path("target.qcow2")
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]] = []
    try:
        with vm.watchdog(vm.STEPS_BUDGET_S):
            _full_steps(run, disk, booted)
    except vm.BudgetExpired as err:
        log(f"FAIL {err}")
        run.out_of_time = True
    finally:
        try:
            power_down(run, booted)
        finally:
            # finish() runs even when the worktree's removal raises.
            try:
                run.sh(
                    ["git", "-C", str(REPO), "worktree", "remove", "--force", str(run.work / "src")]
                )
            finally:
                status = finish(run, disk)
    return status
