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
One bench run: the steps in order, each timed, the leak check last.

This module starts virtual machines and talks to the network, so it holds
order and timing; the decisions live in tested modules (whether out/ may be
uploaded in bench/leak.py), and finish(), which needs no VM, has tests of
its own. It is excluded from coverage by name (sonar-project.properties).
"""

from __future__ import annotations

import importlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from bench import (
    RECORD_VERSION,
    console,
    firmware,
    inspect_iso,
    iso,
    layout,
    leak,
    qemu,
    remaster,
    sbproof,
    seed,
    vm,
)
from bench.qmp import Qmp, QmpError
from bench.report import Check, all_ok, summary, write_checks

SERIES = "26.04"
INSTALL_TIMEOUT_S = 2700  # twice the longest install measured (1309 s, run 46362238432)
UNLOCK_TIMEOUT_S = 600
LOGIN_TIMEOUT_S = 600
SSH_TIMEOUT_S = 300
NEGATIVE_TIMEOUT_S = 180
SCREEN_EVERY_S = 60
# One line in the job's log this often during the install, so a run that
# stops shows where.
HEARTBEAT_EVERY_S = 300
POWER_OFF_SSH_TIMEOUT_S = 60
# QMP's per-read bound, and stop()'s waits: quit over QMP, then SIGTERM.
QMP_IO_TIMEOUT_S = 30.0
STOP_QUIT_WAIT_S = 30.0
STOP_TERM_WAIT_S = 10.0


class StepFailed(Exception):
    """A step's own verdict: the run stops here (the leak check still runs)."""


def log(message: str) -> None:
    """One line in the job's log."""
    print(message, flush=True)


def free_port() -> int:
    """A TCP port on the host's loopback that nothing listens on now."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass
class Run:  # pylint: disable=too-many-instance-attributes  # one run's whole state
    """The state of one run; only ``out`` is ever uploaded."""

    mode: str
    out: Path
    work: Path
    iso_wanted: str = ""
    steps: list[dict[str, object]] = field(default_factory=list)
    secrets: list[str] = field(default_factory=list)
    # The disk passphrase, by name: the only text secret the images are searched for.
    passphrase: str = ""
    iso_path: Path | None = None
    remastered: Path | None = None
    fw: firmware.Firmware | None = None
    key: Path | None = None
    ssh_port: int = 0
    guest_up: bool = False
    # Ever up over SSH in this run; guest_up goes back to False at power-off.
    guest_seen: bool = False
    out_of_time: bool = False
    # Every QEMU started, with its QMP socket: none is left running at the end.
    vms: list[tuple[subprocess.Popen[bytes], Path]] = field(default_factory=list)
    # Mode full: secrets that are bytes (rpool's raw key), the other disk
    # images the host's search reads, the guests up over SSH after the first.
    byte_secrets: list[bytes] = field(default_factory=list)
    images: list[Path] = field(default_factory=list)
    seen_stages: set[str] = field(default_factory=set)
    verdicts: list[Check] = field(default_factory=list)
    deb: Path | None = None
    tarball: Path | None = None
    zark_version: str = ""
    marker_sha256: str = ""
    # Step 4's backup point, the label recover gives it (its boot environment
    # root's snapshot's creation), its drive's pool GUID; how many datasets
    # recover anchored for that drive.
    point: str = ""
    point_label: int = 0
    drive_guid: str = ""
    anchored: int = 0

    def path(self, *parts: str) -> Path:
        """A file under the work directory (never uploaded)."""
        p = self.work.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def keep(self, *parts: str) -> Path:
        """A file under ``out`` (uploaded after the leak check)."""
        p = self.out.joinpath(*parts)
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def sh(
        self, argv: list[str], stdin: bytes | None = None, timeout_s: float | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        """
        A command, logged by its arguments, which never carry a secret; a
        secret goes in ``stdin`` only. With ``timeout_s`` it is killed then,
        and ``subprocess.TimeoutExpired`` raised.
        """
        qemu.assert_no_secret(argv, self.secrets)
        with self.keep("commands.log").open("a", encoding="utf-8") as f:
            f.write(" ".join(argv) + "\n")
        return subprocess.run(
            argv, input=stdin, check=False, capture_output=True, timeout=timeout_s
        )

    def must(self, argv: list[str], stdin: bytes | None = None) -> str:
        """A command that has to succeed; its output as text."""
        proc = self.sh(argv, stdin)
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", "replace").strip()[-400:]
            raise StepFailed(f"{argv[0]} exited {proc.returncode}: {err}")
        return proc.stdout.decode("utf-8", "replace")

    def step(self, name: str, fn: Callable[[], None]) -> bool:
        """Run one step, record its status and seconds; False stops the run."""
        log(f"== {name}")
        if self.out_of_time:
            return self._record(name, 1, 0.0, "not run: the steps' budget ran out")
        began = time.monotonic()
        status, detail = 0, ""
        try:
            fn()
        except vm.BudgetExpired as err:
            self.out_of_time = True
            status, detail = 1, f"BudgetExpired: {err}"
            log(f"FAIL {name}: {detail}")
        # A step that fails in any way is recorded as failed and stops the
        # run; the leak check and the upload decision still follow.
        except Exception as err:  # pylint: disable=broad-exception-caught
            status, detail = 1, f"{type(err).__name__}: {err}"
            log(f"FAIL {name}: {detail}")
        return self._record(name, status, round(time.monotonic() - began, 1), detail)

    def _record(self, name: str, status: int, seconds: float, detail: str) -> bool:
        self.steps.append({"step": name, "status": status, "seconds": seconds, "detail": detail})
        self.keep("steps.json").write_text(
            json.dumps({"record_version": RECORD_VERSION, "steps": self.steps}, indent=2) + "\n",
            encoding="utf-8",
        )
        log(f"   {name}: {'ok' if status == 0 else 'failed'} in {seconds} s")
        return status == 0

    def checks(self, name: str, checks: list[Check]) -> None:
        """Record named verdicts; any failure fails the step."""
        write_checks(self.keep(f"{name}.json"), checks)
        if self.mode == "full":
            self.verdicts.extend(Check(f"{name}/{c.name}", c.ok, c.detail) for c in checks)
            write_checks(self.keep("full.json"), self.verdicts)
        log(summary(checks))
        if not all_ok(checks):
            raise StepFailed(f"{name}: " + ", ".join(c.name for c in checks if not c.ok))


# ── the ISO ────────────────────────────────────────────────────────────────


def fetch_iso(run: Run) -> None:
    """Choose, fetch and verify the ISO."""
    base = iso.RELEASES.format(series=SERIES)
    with urllib.request.urlopen(base, timeout=60) as resp:
        listing = resp.read().decode("utf-8", "replace")
    choice = iso.choose(listing, SERIES, run.iso_wanted)
    log(f"   ISO: {choice.name}")
    sums, sig = run.path("SHA256SUMS"), run.path("SHA256SUMS.gpg")
    iso.download(base + "SHA256SUMS", sums)
    iso.download(base + "SHA256SUMS.gpg", sig)
    shutil.copyfile(sums, run.keep("iso", "SHA256SUMS"))
    status = iso.gpgv_status(sums, sig)
    run.keep("iso", "gpgv-status.txt").write_text(status, encoding="utf-8")
    error = iso.signature_error(status)
    if error:
        raise StepFailed(f"SHA256SUMS: {error}")
    expected = iso.parse_sha256sums(sums.read_text(encoding="utf-8")).get(choice.name)
    if not expected:
        raise StepFailed(f"{choice.name} has no line in SHA256SUMS")
    run.iso_path = run.path(choice.name)
    began = time.monotonic()
    iso.download(choice.url, run.iso_path)
    fetched_s = round(time.monotonic() - began, 1)
    actual = iso.sha256_file(run.iso_path)
    record = {
        "name": choice.name,
        "url": choice.url,
        "sha256": actual,
        "expected": expected,
        "bytes": run.iso_path.stat().st_size,
        "fetch_seconds": fetched_s,
        "signer": iso.CDIMAGE_FINGERPRINT,
    }
    run.keep("iso", "iso.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if actual != expected:
        raise StepFailed(f"{choice.name}: sha256 {actual}, SHA256SUMS says {expected}")


def remaster_iso(
    run: Run, args: tuple[str, ...] = remaster.INSTALL_ARGS, name: str = "remastered"
) -> None:
    """grub.cfg edited, boot records compared."""
    assert run.iso_path is not None
    original = run.path("grub.cfg.orig")
    original.unlink(missing_ok=True)
    run.must(remaster.extract_cmd(run.iso_path, remaster.GRUB_CFG, original))
    text = original.read_text(encoding="utf-8")
    edited = remaster.edit_grub_cfg(text, args)
    suffix = "" if name == "remastered" else f".{name}"
    shutil.copyfile(original, run.keep("iso", "grub.cfg.orig"))
    run.keep("iso", f"grub.cfg{suffix}").write_text(edited, encoding="utf-8")
    new_cfg = run.path(f"grub.cfg{suffix}")
    new_cfg.write_text(edited, encoding="utf-8")
    if run.remastered is not None:
        # One remastered ISO on the runner at a time (6 GB each).
        run.remastered.unlink(missing_ok=True)
    run.remastered = run.path(f"{name}.iso")
    run.remastered.unlink(missing_ok=True)
    run.must(remaster.remaster_cmd(run.iso_path, run.remastered, new_cfg))
    before = run.must(remaster.report_cmd(run.iso_path))
    after = run.must(remaster.report_cmd(run.remastered))
    run.keep("iso", "boot-records.orig.txt").write_text(before, encoding="utf-8")
    run.keep("iso", f"boot-records{suffix}.txt").write_text(after, encoding="utf-8")
    if remaster.boot_shape(before) != remaster.boot_shape(after):
        raise StepFailed("the remaster changed the ISO's boot records")


# ── firmware and the negative control ─────────────────────────────────────


def machine(run: Run, name: str, vars_file: Path, memory_mib: int = 8192) -> qemu.Machine:
    """The bench's machine shape, with this boot's sockets and serial log."""
    assert run.fw is not None
    return qemu.Machine(
        firmware=run.fw,
        vars_file=vars_file,
        serial_socket=run.path(f"{name}.serial.sock"),
        serial_log=run.keep(f"serial-{name}.log"),
        qmp_socket=run.path(f"{name}.qmp.sock"),
        # BENCH_ACCEL=tcg runs the bench without KVM, for checks by hand.
        accel=os.environ.get("BENCH_ACCEL", "kvm"),
        memory_mib=memory_mib,
    )


def start(run: Run, name: str, argv: list[str]) -> subprocess.Popen[bytes]:
    """Start QEMU; its own messages go to out/qemu-<name>.log."""
    qemu.assert_no_secret(argv, run.secrets)
    run.keep(f"qemu-{name}.argv").write_text(" ".join(argv) + "\n", encoding="utf-8")
    err = run.keep(f"qemu-{name}.log").open("wb")
    # Outlives this call by design: stop() or finish() ends it.
    proc = subprocess.Popen(  # pylint: disable=consider-using-with
        argv, stdin=subprocess.DEVNULL, stdout=err, stderr=err
    )
    run.vms.append((proc, run.path(f"{name}.qmp.sock")))
    return proc


def stop(proc: subprocess.Popen[bytes], qmp_socket: Path) -> None:
    """End QEMU, every wait bounded, and say how it ended."""
    how = vm.stop(
        proc,
        qmp_socket,
        qmp_timeout_s=min(QMP_IO_TIMEOUT_S, 5.0),
        quit_wait_s=STOP_QUIT_WAIT_S,
        term_wait_s=STOP_TERM_WAIT_S,
    )
    if how != "exited":
        log(f"   QEMU {how}")


def pick_firmware(run: Run) -> None:
    """The runner's Secure Boot firmware."""
    run.fw = firmware.find()
    log(f"   firmware {run.fw.code} with {run.fw.vars_template} ({run.fw.descriptor.name})")
    run.keep("firmware.json").write_text(
        json.dumps({k: str(v) for k, v in vars(run.fw).items()}, indent=2) + "\n",
        encoding="utf-8",
    )


def negative_control(run: Run) -> None:
    """An unsigned EFI binary must be refused."""
    unsigned = run.path("negative", "BOOTX64.EFI")
    run.must(["grub-mkimage", "-O", "x86_64-efi", "-o", str(unsigned), "-p", "/EFI/BOOT", "normal"])
    image = run.path("negative", "esp.img")
    image.unlink(missing_ok=True)
    run.must(["mkfs.vfat", "-C", str(image), "8192"])
    run.must(["mmd", "-i", str(image), "::/EFI", "::/EFI/BOOT"])
    run.must(["mcopy", "-i", str(image), str(unsigned), "::/EFI/BOOT/BOOTX64.EFI"])
    assert run.fw is not None
    # The firmware alone runs here: 1 GiB is plenty.
    vars_file = firmware.fresh_vars(run.fw, run.path("negative", "vars.fd"))
    m = machine(run, "negative", vars_file, memory_mib=1024)
    proc = start(run, "negative", qemu.negative_argv(m, image))
    deadline = time.monotonic() + NEGATIVE_TIMEOUT_S
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(2)
        if sbproof.negative_check(_text(m.serial_log)).ok:
            break
    stop(proc, m.qmp_socket)
    # Read once more: QEMU may have ended between two reads.
    run.checks("negative-control", [sbproof.negative_check(_text(m.serial_log))])


def _text(path: Path) -> str:
    try:
        return console.clean(path.read_bytes()).decode("utf-8", "replace")
    except FileNotFoundError:
        return ""


# ── probe: the ISO read without booting it ─────────────────────────────────


def _squashfs_list(run: Run, layer: Path) -> list[str]:
    return inspect_iso.listed_paths(run.must(inspect_iso.unsquashfs_list_cmd(layer)))


def _extract(run: Run, image: Path, inner: str, dest: Path) -> None:
    run.must(inspect_iso.unsquashfs_extract_cmd(image, inner, dest))


def _layers(run: Run, iso_path: Path, chain: list[str]) -> dict[str, Path]:
    """The probe's files out of the live's layers; the top layer wins."""
    files: dict[str, Path] = {}
    for layer in reversed(chain):
        local = run.path("layers", layer)
        local.unlink(missing_ok=True)
        run.must(remaster.extract_cmd(iso_path, f"/casper/{layer}", local))
        dest = run.path("rootfs", layer)
        for inner in _squashfs_list(run, local):
            if inner not in files and inspect_iso.wanted_from_layer(inner):
                _extract(run, local, inner, dest)
                files[inner] = dest / inner
        local.unlink()
    return files


def _cloud(run: Run, files: dict[str, Path]) -> list[str]:
    lines: list[str] = []
    for inner, path in sorted(files.items()):
        if inner.startswith(inspect_iso.CLOUD_FILES) and path.is_file():
            text = path.read_text(encoding="utf-8", errors="replace")
            shutil.copyfile(path, run.keep("probe", "cloud", inner.replace("/", "_")))
            lines.extend(f"{inner}: {ln}" for ln in inspect_iso.datasource_lines(text))
    return lines


def _snap(run: Run, snap: Path, report: dict[str, object]) -> None:
    listing = _squashfs_list(run, snap)
    for inner in [p for p in listing if inspect_iso.wanted_from_snap(p)]:
        _extract(run, snap, inner, run.path("snap"))
        shutil.copyfile(run.path("snap", inner), run.keep("probe", "snap", inner.replace("/", "_")))
    if inspect_iso.SNAP_YAML in listing:
        meta = run.path("snap", inspect_iso.SNAP_YAML).read_text(encoding="utf-8", errors="replace")
        report["installer-snap-version"] = inspect_iso.snap_version(meta)
    sources = [p for p in listing if p.endswith(inspect_iso.SUBIQUITY_FILE)]
    if sources:
        report["subiquity-filesystem-py"] = sources[0]
        data = run.path("snap", sources[0]).read_bytes()
        report["subiquity-filesystem-py-blob"] = inspect_iso.git_blob_id(data)


def inspect(run: Run) -> None:
    """What the live carries: installer snap, cloud-init, sshd."""
    assert run.iso_path is not None
    found = run.must(
        ["xorriso", "-indev", str(run.iso_path), "-find", "/casper", "-name", "*.squashfs"]
    )
    available = inspect_iso.squashfs_names(found)
    args = remaster.first_linux_args(run.path("grub.cfg.orig").read_text(encoding="utf-8"))
    chain = inspect_iso.layer_chain(inspect_iso.layerfs_path(args), available)
    chain = chain or inspect_iso.default_chain(available)
    report: dict[str, object] = {"layers": available, "chain": chain}
    files = _layers(run, run.iso_path, chain)
    status = files.get(inspect_iso.DPKG_STATUS)
    text = status.read_text(encoding="utf-8", errors="replace") if status else ""
    for package in ("openssh-server", "cloud-init"):
        report[package] = inspect_iso.package_installed(text, package) or "absent"
    report["recover-packages"] = {
        p: inspect_iso.package_installed(text, p) or "absent" for p in inspect_iso.RECOVER_PACKAGES
    }
    report["cloud-init-datasources"] = _cloud(run, files)
    report.update(inspect_iso.cloud_modules_report(files))
    report.update(inspect_iso.apt_sources_report(files))
    snaps = [p for i, p in files.items() if i.endswith(".snap")]
    report["installer-snap"] = [p.name for p in snaps]
    for snap in snaps:
        _snap(run, snap, report)
    out = json.dumps(report, indent=2) + "\n"
    run.keep("probe", "probe.json").write_text(out, encoding="utf-8")
    log(out)


# ── install: secrets, seed, the installer, the installed boot ──────────────


def make_secrets(run: Run) -> tuple[str, str]:
    """
    The disk passphrase and the user's password, in memory, masked in the
    job's log (Q2-2a); the SSH key in the work directory.
    """
    passphrase = secrets.token_urlsafe(24)
    password = secrets.token_urlsafe(24)
    run.secrets.extend([passphrase, password])
    run.passphrase = passphrase
    for value in (passphrase, password):
        # GitHub replaces a masked value with *** wherever the log shows it.
        log(f"::add-mask::{value}")
    keydir = run.work / "ssh"
    keydir.mkdir(mode=0o700, exist_ok=True)
    run.key = keydir / "id_ed25519"
    run.key.unlink(missing_ok=True)
    run.must(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "zark-bench", "-f", str(run.key)]
    )
    return passphrase, password


def make_seed(run: Run, passphrase: str, password: str) -> Path:
    """The CIDATA image, the one file holding the passphrase."""
    assert run.key is not None
    hashed = run.must(["openssl", "passwd", "-6", "-stdin"], stdin=password.encode()).strip()
    public = run.key.with_suffix(".pub").read_text(encoding="utf-8").strip()
    doc = seed.autoinstall(passphrase, hashed, public)
    user_data, meta = run.path("seed", "user-data"), run.path("seed", "meta-data")
    user_data.write_text(seed.render_user_data(doc), encoding="utf-8")
    meta.write_text(seed.meta_data(f"zark-bench-{int(time.time())}"), encoding="utf-8")
    image = run.path("seed", "seed.img")
    run.must(seed.cloud_localds_cmd(image, user_data, meta))
    user_data.unlink()
    # What the seed held, with the secrets out, for the record.
    shown = seed.autoinstall("<passphrase>", "<hash>", public)
    run.keep("seed-user-data.redacted.json").write_text(
        json.dumps(shown, indent=2) + "\n", encoding="utf-8"
    )
    return image


def _screens(q: Qmp | None, run: Run, label: str) -> Qmp | None:
    """A screen into out/screens; the session, or None once QMP has failed."""
    if q is None:
        return None
    try:
        q.screendump(run.keep("screens", f"{label}-{int(time.time())}.png"))
    except (OSError, QmpError) as err:
        # Said once, then no more screens: every later call would wait again.
        log(f"   QMP stopped answering: {err}; no more screens")
        q.close()
        return None
    return q


def _vm_state(q: Qmp | None) -> str:
    if q is None:
        return "unknown (no QMP)"
    try:
        return q.status()
    except (OSError, QmpError) as err:
        return f"unknown ({err})"


def install(run: Run, seed_image: Path, disk: Path, vars_file: Path) -> None:
    """The installer runs from the remastered ISO and powers off."""
    assert run.remastered is not None
    run.must(["qemu-img", "create", "-q", "-f", "qcow2", str(disk), "40G"])
    m = machine(run, "install", vars_file)
    run.ssh_port = free_port()
    proc = start(
        run, "install", qemu.install_argv(m, run.remastered, seed_image, disk, run.ssh_port)
    )
    q: Qmp | None = None
    try:
        try:
            q = Qmp.connect(m.qmp_socket, io_timeout_s=QMP_IO_TIMEOUT_S)
        except (OSError, QmpError) as err:
            log(f"   no QMP session: {err}; no screens")
        began = time.monotonic()
        deadline = began + INSTALL_TIMEOUT_S
        next_screen = next_beat = began
        while proc.poll() is None and time.monotonic() < deadline:
            now = time.monotonic()
            if now >= next_screen:
                q = _screens(q, run, "install")
                next_screen = now + SCREEN_EVERY_S
            if now >= next_beat:
                log(f"   install: {int(now - began)} s, QEMU running, VM {_vm_state(q)}")
                next_beat = now + HEARTBEAT_EVERY_S
            time.sleep(5)
        if proc.poll() is None:
            # Kept for the upload: what the guest showed and where it stood.
            q = _screens(q, run, "install-timeout")
            state = _vm_state(q)
            df = run.sh(["df", "-h", str(run.work)], timeout_s=30)
            run.keep("install-timeout.txt").write_text(
                f"VM {state}\n{df.stdout.decode('utf-8', 'replace')}", encoding="utf-8"
            )
            raise StepFailed(f"the install did not end within {INSTALL_TIMEOUT_S} s (VM {state})")
        if proc.returncode != 0:
            raise StepFailed(f"QEMU exited {proc.returncode} during the install")
    finally:
        # On a timeout, a failure or the budget's end alike: no QEMU left behind.
        if q is not None:
            q.close()
        stop(proc, m.qmp_socket)


def ssh_argv(run: Run, command: str, tty: bool = False) -> list[str]:
    """
    SSH into the guest as the bench user; the command is a remote shell line.
    ``tty``: a pty in the guest (``-tt``), for a command that reads its terminal.
    """
    assert run.key is not None
    return [
        "ssh",
        *(["-tt"] if tty else []),
        "-i",
        str(run.key),
        "-p",
        str(run.ssh_port),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={run.path('ssh', 'known_hosts')}",
        f"{seed.USERNAME}@127.0.0.1",
        command,
    ]


def boot_installed(
    run: Run, passphrase: str, disk: Path, vars_file: Path
) -> tuple[subprocess.Popen[bytes], qemu.Machine]:
    """Boot the installed disk, answer the unlock prompt, reach SSH."""
    m = machine(run, "installed", vars_file)
    run.ssh_port = free_port()
    # Mode full: the USB port the backup drive is plugged into later.
    usb = qemu.usb_port(run.path("backup.qcow2")) if run.mode == "full" else []
    argv = qemu.installed_argv(m, disk, run.ssh_port, tuple(usb))
    proc = start(run, "installed", argv)
    run.keep("qemu-installed.argv.json").write_text(json.dumps(argv) + "\n", encoding="utf-8")
    unlock_to_ssh(run, passphrase, proc, m, "installed")
    run.guest_seen = True
    return proc, m


def unlock_to_ssh(
    run: Run, passphrase: str, proc: subprocess.Popen[bytes], m: qemu.Machine, name: str
) -> None:
    """Answer the unlock prompt on the serial console, then wait for SSH."""
    try:
        with run.keep(f"console-{name}.log").open("wb") as transcript:
            con = console.Console.connect(m.serial_socket, transcript)
            try:
                answered = console.unlock(con, passphrase, UNLOCK_TIMEOUT_S, LOGIN_TIMEOUT_S)
            except console.ConsoleError as err:
                raise StepFailed(str(err)) from err
            finally:
                con.close()
        log(f"   unlock prompt answered: {answered}")
        wait_ssh(run, SSH_TIMEOUT_S)
    except BaseException:
        # Not left running: the leak check reads the disk image next.
        stop(proc, m.qmp_socket)
        raise


def wait_ssh(run: Run, timeout_s: float) -> None:
    """SSH answers within ``timeout_s``, or the step fails."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if run.sh(ssh_argv(run, "true"), timeout_s=60).returncode == 0:
            run.guest_up = True
            return
        time.sleep(5)
    raise StepFailed(f"no SSH within {int(timeout_s)} s")


def guest(run: Run, command: str) -> bytes:
    """A read-only command in the guest, as root; its output, filed by name."""
    proc = run.sh(ssh_argv(run, f"sudo -n {command}"))
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()[-300:]
        raise StepFailed(f"guest: {command} exited {proc.returncode}: {err}")
    return proc.stdout


def guest_reading(run: Run, name: str, command: str, where: str = "guest") -> sbproof.Reading:
    """A read-only command in the guest, as root, kept under its name whatever its exit."""
    proc = run.sh(ssh_argv(run, f"sudo -n {command}"))
    err = proc.stderr.decode("utf-8", "replace")
    run.keep(where, f"{name}.out").write_bytes(proc.stdout)
    run.keep(where, f"{name}.status").write_text(
        f"{command}\nexit {proc.returncode}\n{err}", encoding="utf-8"
    )
    return sbproof.Reading(proc.returncode, proc.stdout, err)


def check_layout(run: Run, where: str = "guest", name: str = "layout") -> None:
    """The installer's layout; every listing kept for Q3."""
    outputs: dict[str, str] = {}
    for item, command in layout.COMMANDS.items():
        outputs[item] = guest(run, command).decode("utf-8", "replace")
        run.keep(where, f"{item}.txt").write_text(outputs[item], encoding="utf-8")
    run.checks(name, layout.check(outputs, seed.USERNAME))


def prove_secure_boot(
    run: Run, m: qemu.Machine, where: str = "guest", name: str = "secure-boot"
) -> None:
    """Secure Boot from the guest, the kernel's line and the host's command line."""
    assert run.fw is not None
    mokutil = guest_reading(run, "mokutil-sb-state", "mokutil --sb-state", where)
    efivar = guest_reading(run, "efivar-secureboot", f"cat {sbproof.EFIVAR}", where)
    for item, command in sbproof.EFIVAR_CONTEXT.items():
        guest_reading(run, item, command, where)
    kernel = guest(run, "journalctl -k -b --no-pager").decode("utf-8", "replace")
    run.keep(where, "journal-kernel.txt").write_text(kernel, encoding="utf-8")
    boot = m.serial_log.name.removeprefix("serial-").removesuffix(".log")
    argv = json.loads(run.keep(f"qemu-{boot}.argv.json").read_text(encoding="utf-8"))
    run.checks(
        name,
        [
            *sbproof.guest_checks(mokutil, efivar),
            sbproof.kernel_check(_text(m.serial_log)),
            sbproof.host_check(argv, run.fw, m.vars_file),
        ],
    )


def collect(run: Run) -> None:
    """The installer's logs and cloud-init's, as the installed system keeps them."""
    tar = guest(run, "tar -C /var/log -cf - installer")
    run.keep("guest", "var-log-installer.tar").write_bytes(tar)
    # cloud-init's own logs name the datasource it used; either may be absent.
    for name in ("cloud-init.log", "cloud-init-output.log"):
        guest_reading(run, f"var-log-{name}", f"cat /var/log/{name}")


def guest_leak_check(run: Run, where: str = "guest") -> None:
    """The guest searches itself, the secrets on stdin."""
    patterns = "\n".join(run.secrets).encode() + b"\n"
    proc = run.sh(ssh_argv(run, " ".join(leak.guest_grep_argv())), stdin=patterns)
    hits = proc.stdout.decode("utf-8", "replace").split()
    run.keep(where, "leak-check.txt").write_text(
        f"exit {proc.returncode}\n" + "\n".join(hits) + "\n", encoding="utf-8"
    )
    if hits:
        raise StepFailed(f"a secret is in the guest ({where}): " + ", ".join(hits[:20]))
    if proc.returncode not in {0, 1}:
        raise StepFailed(f"the guest's search exited {proc.returncode}")


def power_off(run: Run, proc: subprocess.Popen[bytes], m: qemu.Machine) -> None:
    """Shut the guest down so its disk is quiet before the image is read."""
    try:
        run.sh(ssh_argv(run, "sudo -n systemctl poweroff"), timeout_s=POWER_OFF_SSH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log("   power-off over SSH did not return")
    try:
        proc.wait(timeout=180)
    except subprocess.TimeoutExpired:
        stop(proc, m.qmp_socket)
    run.guest_up = False


# ── the end: the host's leak check, then the marker ────────────────────────


def host_leak_check(run: Run, disks: list[Path]) -> bool:
    """out/ and the disk images hold no secret."""
    needles = leak.needles_of(run.secrets)
    if run.key is not None and run.key.exists():
        needles.extend(leak.key_needles(run.key.read_text(encoding="utf-8")))
    needles.extend(run.byte_secrets)
    present = [d for d in disks if d.exists()]
    if present and run.secrets and not run.passphrase:
        # Without it the images would be searched for rpool's key alone.
        log("FAIL the leak check could not run: no passphrase to search the images for")
        return False
    hits = [str(p.relative_to(run.out)) for p, _ in leak.scan_tree(run.out, needles)]
    # The images: the passphrase and rpool's raw key (Q2-3a, Q3-5a).
    in_images = leak.needles_of([run.passphrase]) + run.byte_secrets
    hits.extend(f"the disk image {d.name}" for d in present if leak.scan_file(d, in_images))
    for hit in hits:
        log(f"LEAK in {hit}")
    image = "".join(f" and {d.name}" for d in present)
    log(f"   leak check, host: {len(hits)} hit(s) in out/{image}")
    return not hits


def stages(run: Run) -> list[tuple[str, bool, int | None]]:
    """Each guest of the run: its name, up over SSH, its own search's status."""
    up = {"installed"} if run.guest_seen else set()
    return leak.stages_of(run.mode, up | run.seen_stages, run.steps)


def guest_leak_note(run: Run) -> str:
    """What the job log says of the guests' own searches, from the recorded steps."""
    up = {"installed"} if run.guest_seen else set()
    return leak.stage_notes(run.mode, up | run.seen_stages, run.steps)


def finish(run: Run, disk: Path | None) -> int:
    """Leak check, removal of every secret file, the upload marker, the exit status."""
    # A machine a failed or interrupted step left running would still hold
    # its disk image while the leak check reads it.
    for proc, qmp_socket in run.vms:
        stop(proc, qmp_socket)
    host_clean = True
    if run.mode in {"install", "full"}:
        log(guest_leak_note(run))
    try:
        host_clean = host_leak_check(run, [*([disk] if disk is not None else []), *run.images])
    except OSError as err:
        log(f"FAIL the leak check could not run: {err}")
        host_clean = False
    for path in (run.path("seed"), run.path("ssh")):
        shutil.rmtree(path, ignore_errors=True)
    may_upload, why = leak.stages_verdict(host_clean, stages(run))
    marker = run.out / leak.MARKER
    if may_upload:
        marker.write_text(why + "\n", encoding="utf-8")
        # The upload's if: reads this marker; the job log says so too.
        log(f"   leak check passed: {marker.name} written, out/ may be uploaded")
    else:
        log(f"the leak check failed: nothing is uploaded ({why})")
    ok = (
        may_upload
        and not run.out_of_time
        and bool(run.steps)
        and all(s["status"] == 0 for s in run.steps)
    )
    log(f"== {run.mode}: {'PASSED' if ok else 'FAILED'}")
    return 0 if ok else 1


def _common(run: Run) -> bool:
    return (
        run.step("iso", lambda: fetch_iso(run))
        and run.step("firmware", lambda: pick_firmware(run))
        and run.step("negative-control", lambda: negative_control(run))
        and run.step("remaster", lambda: remaster_iso(run))
    )


def probe(run: Run) -> int:
    """ISO, firmware, negative control, remaster and the ISO read."""
    try:
        with vm.watchdog(vm.STEPS_BUDGET_S):
            if _common(run):
                run.step("inspect", lambda: inspect(run))
    except vm.BudgetExpired as err:
        log(f"FAIL {err}")
        run.out_of_time = True
    finally:
        status = finish(run, None)
    return status


def secrets_to_boot(
    run: Run,
    disk: Path,
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]],
    also_seed: Callable[[], None] | None = None,
) -> tuple[str, Path] | None:
    """
    The steps "secrets", "seed", "install" and "installed-boot", which modes
    install and full share; ``also_seed`` runs in the seed step (mode full's
    backup disk). The passphrase and the vars file, or None if a step failed.
    """
    made: list[str] = []
    vars_file = run.path("vars.fd")
    image = run.path("seed", "seed.img")

    def secrets_step() -> None:
        made.extend(make_secrets(run))

    def seed_step() -> None:
        assert run.fw is not None
        firmware.fresh_vars(run.fw, vars_file)
        if also_seed is not None:
            also_seed()
        make_seed(run, made[0], made[1])

    def boot_step() -> None:
        booted.append(boot_installed(run, made[0], disk, vars_file))

    if not (
        run.step("secrets", secrets_step)
        and run.step("seed", seed_step)
        and run.step("install", lambda: install(run, image, disk, vars_file))
        and run.step("installed-boot", boot_step)
    ):
        return None
    return made[0], vars_file


def _install_steps(
    run: Run, disk: Path, booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]]
) -> None:
    # The ISO read is cheap (seconds) and names the subiquity each install ran.
    if not (_common(run) and run.step("inspect", lambda: inspect(run))):
        return
    if secrets_to_boot(run, disk, booted) is None:
        return
    m = booted[0][1]
    # All three only read the guest, so one failing does not stop the others:
    # each run then reports every reading it could take.
    for name, fn in (
        ("secure-boot", lambda: prove_secure_boot(run, m)),
        ("layout", lambda: check_layout(run)),
        ("collect", lambda: collect(run)),
    ):
        run.step(name, fn)
    if run.guest_up:
        run.step("guest-leak-check", lambda: guest_leak_check(run))


def install_run(run: Run) -> int:
    """The full Q2 run on one host."""
    disk = run.path("target.qcow2")
    booted: list[tuple[subprocess.Popen[bytes], qemu.Machine]] = []
    try:
        # Steps only: power-off, the leak check and the upload get the time
        # kept back for them.
        with vm.watchdog(vm.STEPS_BUDGET_S):
            _install_steps(run, disk, booted)
    except vm.BudgetExpired as err:
        log(f"FAIL {err}")
        run.out_of_time = True
    finally:
        # finish() stops every QEMU, removes the secret files and runs the
        # leak check even when the power-off raises.
        try:
            if booted:
                power_off(run, *booted[0])
        finally:
            status = finish(run, disk)
    return status


def main(argv: list[str]) -> int:
    """``python3 -m bench {probe|install|full} --out DIR --work DIR [--iso NAME]``."""
    import argparse  # pylint: disable=import-outside-toplevel

    parser = argparse.ArgumentParser(prog="python3 -m bench")
    parser.add_argument("mode", choices=["probe", "install", "full"])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--iso", default="", help="an ISO name; default the newest point release")
    args = parser.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    args.work.mkdir(parents=True, exist_ok=True)
    if leak.drop_stale_marker(args.out):
        log(f"   removed {leak.MARKER} left in {args.out} by an earlier run")
    run = Run(mode=args.mode, out=args.out, work=args.work, iso_wanted=args.iso)
    if args.mode == "probe":
        return probe(run)
    if args.mode == "full":
        # bench.full is built on this module's steps; loaded by name here so
        # that this module does not import it back (no import cycle).
        full = importlib.import_module("bench.full")
        return int(full.full_run(run))
    return install_run(run)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
