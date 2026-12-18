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
What steps 4 to 6 read back from zark and the guests, as named verdicts:
the backup disk's name, the backup's plan, the recover's anchors, the
status file, the data that must survive the recover.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

from bench.console import clean
from bench.report import Check

POINT_PREFIX = "zark_"  # zark's lib/replication.py:52
# The planned states (lib/replication.py:156-168) of a backup that goes on
# from the recovered point: any other (new, rollback, diverged, only on
# backup, modified on backup, excluded, resume) means a dataset lost or
# changed its common ground with the drive.
KEPT_STATES = ("incremental", "at point", "via bookmark")
# The dataset types the recover must bring back, as zfs list names them.
DATASET_TYPES = ("filesystem", "volume")


# What steps 4 and 6 keep of the system (read-only, as root), by file name.
SYSTEM_READS = {
    "zark.log": "cat /var/log/zark.log",
    "known_drives.json": "cat /etc/zark/known_drives.json",
    "sanoid.conf": "cat /etc/sanoid/sanoid.conf",
    "zfs-all.txt": "zfs list -Hp -t all -o name,type,creation -r rpool bpool",
    "lsblk.json": "lsblk -J -o NAME,TYPE,SIZE,FSTYPE,SERIAL,TRAN,MOUNTPOINTS",
    "failed-units.txt": "systemctl --failed --no-legend --plain",
}
# The tools zark recover needs (its commands/recover.py:174-181) and apt's
# index files, read in the live before recover runs.
LIVE_TOOLS = (
    "sh -c 'which zfs zgenhostid sgdisk cryptsetup mkfs.vfat partprobe; "
    "echo apt list files: $(ls /var/lib/apt/lists | wc -l)'"
)
# What step 5 keeps of the live.
LIVE_READS = {
    "zark.log": "cat /var/log/zark.log",
    "lsblk.json": "lsblk -J -o NAME,TYPE,SIZE,FSTYPE,SERIAL,TRAN,MOUNTPOINTS",
    "cloud-init.log": "cat /var/log/cloud-init.log",
    "cloud-init-output.log": "cat /var/log/cloud-init-output.log",
    "journal-kernel.txt": "journalctl -k -b --no-pager",
}


# Lines of the live's serial console that say how far its cloud-init got
# (the seed mirrors cloud-init's output and the SSH install there).
LIVE_SERIAL = re.compile(
    r"zark-bench|cloud-init|Cloud-init|apt-get|openssh|\bGet:|\bErr:|\bE: |ssh"
)


def live_serial_lines(raw: bytes, limit: int = 80) -> list[str]:
    """The last ``limit`` lines of the live's serial log about cloud-init, apt and SSH."""
    text = clean(raw.replace(b"\r\n", b"\n")).decode("utf-8", "replace")
    lines = [ln.rstrip() for ln in text.splitlines() if LIVE_SERIAL.search(ln)]
    return lines[-limit:]


def live_timeout_lines(serial: bytes, ssh_stderr: bytes, limit: int = 80) -> list[str]:
    """The live's serial lines, then the last SSH attempt's own account of its failure."""
    tried = clean(ssh_stderr).decode("utf-8", "replace").splitlines()[-limit:]
    return [*live_serial_lines(serial, limit), "ssh -v, the last attempt:", *tried]


class ReadBackError(Exception):
    """What was read back does not have the expected shape."""


def by_id_name(names: list[str], serial: str) -> str:
    """The one whole-disk ``usb-`` name under /dev/disk/by-id holding ``serial``."""
    found = sorted(
        n
        for n in (x.strip() for x in names)
        if n.startswith("usb-") and serial in n and "-part" not in n
    )
    if len(found) != 1:
        raise ReadBackError(f"{len(found)} whole-disk usb- names hold {serial!r}: {found}")
    return found[0]


def plan_states(transcript: str) -> dict[str, int]:
    """
    The last ``Plan: <n> <state>, ...`` line a backup printed
    (commands/backup.py:287), as counts by state.
    """
    lines = [ln for ln in transcript.splitlines() if "Plan: " in ln]
    if not lines:
        raise ReadBackError("no Plan: line in the backup's output")
    body = lines[-1].split("Plan: ", 1)[1].strip()
    counts: dict[str, int] = {}
    for item in body.split(", "):
        m = re.fullmatch(r"(\d+) (.+)", item.strip())
        if not m:
            raise ReadBackError(f"not a plan item: {item!r}")
        counts[m.group(2)] = counts.get(m.group(2), 0) + int(m.group(1))
    return counts


def anchors_kept(states: dict[str, int]) -> Check:
    """The backup after a recover goes on from the recovered point for every dataset."""
    shown = ", ".join(f"{n} {s}" for s, n in sorted(states.items()))
    ok = bool(states) and all(s in KEPT_STATES for s in states)
    return Check("anchors-kept", ok, f"plan: {shown}")


def dataset_names(listing: str) -> set[str]:
    """
    The filesystems and volumes of a ``zfs list -H ... -o name,type[,...]``
    listing (SYSTEM_READS' zfs-all.txt has creation as a third column).
    """
    names: set[str] = set()
    for line in listing.splitlines():
        cols = line.split("\t")
        if len(cols) >= 2 and cols[1] in DATASET_TYPES:
            names.add(cols[0])
    return names


def datasets_check(installed: str, recovered: str) -> Check:
    """The recovered system holds the installed system's datasets, name for name."""
    before, after = dataset_names(installed), dataset_names(recovered)
    missing, extra = sorted(before - after), sorted(after - before)
    detail = (
        f"{len(before)} dataset(s) installed, {len(after)} recovered; "
        f"missing: {', '.join(missing) or 'none'}; extra: {', '.join(extra) or 'none'}"
    )
    return Check("datasets", bool(before) and not missing and not extra, detail)


def anchored_by_recover(transcript: str) -> tuple[int, list[str]]:
    """
    How many rpool datasets recover anchored for the drive
    (commands/recover.py:844) and the datasets it could not anchor (:822-823).
    """
    counts = re.findall(r"(\d+) rpool dataset\(s\) anchored for \S+", transcript)
    not_anchored = re.findall(r"(\S+): not anchored for \S+", transcript)
    return (int(counts[-1]) if counts else 0), not_anchored


def anchored_check(anchored: int, not_anchored: list[str]) -> Check:
    """recover anchored some datasets for the drive, and none failed to be."""
    detail = f"{anchored} anchored; not anchored: {', '.join(not_anchored) or 'none'}"
    return Check("anchored", anchored > 0 and not not_anchored, detail)


def anchor_pattern(guid: str) -> re.Pattern[str]:
    """
    A drive's anchor name, whatever its stamp (lib/replication.py:55, :78-80):
    recover names each anchor from its snapshot's creation time
    (commands/recover.py:812-818), which need not be the point's own stamp.
    """
    return re.compile(rf"^{POINT_PREFIX}{re.escape(guid)}_\d{{4}}-\d\d-\d\d_\d\d:\d\d:\d\dZ$")


def anchors_check(bookmarks: list[str], bpool_snaps: list[str], guid: str, anchored: int) -> Check:
    """
    As many rpool datasets carry the drive's anchor bookmark as recover said it
    anchored, one each, and bpool keeps a snapshot renamed to the drive's anchor
    (commands/recover.py:826-858).
    """
    pattern = anchor_pattern(guid)
    marked = sorted(
        b.split("#", 1)[0]
        for b in (x.strip() for x in bookmarks)
        if "#" in b and pattern.match(b.split("#", 1)[1])
    )
    boot = sorted(
        s
        for s in (x.strip() for x in bpool_snaps)
        if "@" in s and pattern.match(s.split("@", 1)[1])
    )
    distinct = len(set(marked)) == len(marked)
    ok = anchored > 0 and len(marked) == anchored and distinct and len(boot) >= 1
    detail = (
        f"{len(marked)} rpool dataset(s) with the drive's anchor bookmark, "
        f"{len(boot)} bpool snapshot(s) renamed to it; recover said {anchored}"
    )
    return Check("anchors-after-recover", ok, detail)


def status_drive(status_text: str, pool: str) -> dict[str, Any]:
    """The drive entry for ``pool`` in /var/lib/zark/status.json."""
    try:
        doc = json.loads(status_text)
    except ValueError as err:
        raise ReadBackError(f"status.json: {err}") from err
    drives = doc.get("drives") if isinstance(doc, dict) else None
    for drive in drives if isinstance(drives, list) else []:
        if isinstance(drive, dict) and drive.get("name") == pool:
            return drive
    raise ReadBackError(f"status.json has no drive {pool!r}")


def last_run_check(drive: dict[str, Any], name: str, after: str = "") -> Check:
    """The drive's last backup completed, at a point newer than ``after``."""
    last = drive.get("last_run") or {}
    result = last.get("result") if isinstance(last, dict) else None
    point = str(drive.get("last_backup_point") or "")
    ok = result == "completed" and point.startswith(POINT_PREFIX) and point > after
    return Check(name, ok, f"last_run {result}, last_backup_point {point or '-'}")


def point_label(listing: str, point: str, drive_guid: str) -> tuple[int, Check]:
    """
    The label recover gives ``point``: the creation of the boot environment
    root's snapshot of it (lib/restore_points.py:208-215); the root is the one
    child of rpool/ROOT (lib/backup_layout.py:81-85). From ``zfs list -Hp -t
    snapshot,bookmark -o name,creation -r rpool/ROOT``: once the drive holds
    the point, backup destroys that snapshot and keeps its anchor bookmark
    ``zark_<drive guid>_<stamp>`` (lib/replication.py:78-79), whose creation
    is the snapshot's. 0 when it cannot be read.
    """
    names = {f"@{point}", f"#zark_{drive_guid}_{point.removeprefix('zark_')}"}
    found = [
        (name.split("@")[0].split("#")[0], creation)
        for name, creation in (ln.split("\t") for ln in listing.splitlines() if ln.count("\t") == 1)
        if name.startswith("rpool/ROOT/")
        and name.split("@")[0].split("#")[0].count("/") == 2
        and any(name.endswith(n) for n in names)
    ]
    roots, times = {r for r, _ in found}, {c for _, c in found}
    if not point or len(roots) != 1 or len(times) != 1:
        what = f"{len(found)} root snapshot(s) or anchor(s) of {point or '-'}"
        return 0, Check("point-label", False, f"{what} in {len(roots)} root(s)")
    (creation,) = times
    if not creation.isdigit():
        return 0, Check("point-label", False, f"creation {creation!r} of {point}")
    label = int(creation)
    when = datetime.fromtimestamp(label, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
    return label, Check("point-label", True, f"{point} labelled {when}")


def timer_check(before: str, after: str) -> Check:
    """
    sanoid.timer active after setup; its state before setup recorded, not
    judged (whether the sanoid package alone leaves it active is not known).
    """
    was, now = before.strip() or "-", after.strip() or "-"
    return Check("sanoid-timer", now == "active", f"sanoid.timer before setup: {was}; after: {now}")


def registered_check(text: str, name: str) -> Check:
    """/etc/zark/known_drives.json holds the drive ``name`` (lib/registry.py:155-170)."""
    try:
        doc = json.loads(text)
    except ValueError as err:
        return Check("registered", False, f"known_drives.json: {err}")
    entry = doc.get(name) if isinstance(doc, dict) else None
    if not isinstance(entry, dict) or not entry.get("guid"):
        return Check("registered", False, f"known_drives.json has no drive {name!r}")
    return Check("registered", True, f"{name}, guid {entry['guid']}")


def same_digest(name: str, expected: str, actual: str) -> Check:
    """A file read back is the one written before the recover."""
    return Check(name, bool(expected) and expected == actual, f"sha256 {actual or '-'}")
