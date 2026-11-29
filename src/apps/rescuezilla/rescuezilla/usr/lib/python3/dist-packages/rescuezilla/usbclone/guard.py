# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Decides which drives may take part in a clone. When in doubt, refuse."""
import json
import os
import subprocess

# A drive holding one of these is the running system or the live boot medium.
LIVE_MEDIUM_MOUNTS = ("/cdrom", "/run/live/medium", "/isodevice", "/run/initramfs/live")
SYSTEM_MOUNTS = (
    "/",
    "/boot",
    "/boot/efi",
    "/usr",
    "/var",
    "/home",
) + LIVE_MEDIUM_MOUNTS
SWAP = "[SWAP]"
CONFIRMATION_WORD = "KASUJ"


class Disk:
    def __init__(
        self,
        path,
        size,
        kind="disk",
        tran="",
        model="",
        serial="",
        sector_size=512,
        read_only=False,
        mountpoints=(),
        children=(),
        partitions=None,
        instance="",
    ):
        self.path = path
        self.size = size
        self.kind = kind
        self.tran = tran
        self.model = model
        self.serial = serial
        self.sector_size = sector_size
        self.read_only = read_only
        # list of (device path, mount point) for the disk and everything stacked on it
        self.mountpoints = list(mountpoints)
        self.children = list(children)
        # {partition path: size} of the partitions directly on this disk
        self.partitions = dict(partitions or {})
        # Changes whenever a drive is plugged in again, even into the same device name.
        # Needed because identical pendrives may have identical or empty serial numbers.
        self.instance = instance

    @property
    def is_system(self):
        return any(m in SYSTEM_MOUNTS or m == SWAP for _, m in self.mountpoints)

    @property
    def is_live_usb(self):
        return self.tran == "usb" and any(
            m in LIVE_MEDIUM_MOUNTS for _, m in self.mountpoints
        )

    @property
    def identity(self):
        return (
            self.path,
            self.size,
            self.model,
            self.serial,
            self.tran,
            self.sector_size,
            self.instance,
        )

    def mount_note(self):
        points = sorted({point for _, point in self.mountpoints})
        if not points:
            return ""
        return " (zamontowany: {} — zostanie odmontowany)".format(", ".join(points))

    def describe(self):
        text = "{} — {} — {:.1f} GB".format(
            self.path, self.model or "nieznany model", self.size / 1e9
        )
        if self.serial:
            text += " — nr {}".format(self.serial)
        return text


def _flag(value):
    return value in (True, 1, "1")


def _read_proc_mounts(path="/proc/self/mounts"):
    mounts = {}
    try:
        with open(path) as handle:
            for line in handle:
                fields = line.split()
                if len(fields) < 2 or not fields[0].startswith("/dev/"):
                    continue
                point = fields[1].replace("\\040", " ").replace("\\011", "\t")
                mounts.setdefault(os.path.realpath(fields[0]), []).append(point)
    except OSError:
        pass
    return mounts


def _connection_instance(path, sys_root="/sys/class/block"):
    """Identifier of this particular connection of a drive, or "" if unknown."""
    node = os.path.join(sys_root, os.path.basename(os.path.realpath(path)))
    if not os.path.exists(node):
        return ""
    try:
        with open(os.path.join(node, "diskseq")) as handle:
            sequence = handle.read().strip()
    except OSError:
        # Kernels older than 5.15. The sysfs path still contains the SCSI host number.
        sequence = ""
    return "{}#{}".format(os.path.realpath(node), sequence)


def parse_lsblk(lsblk_json, proc_mounts=None, instance_of=None):
    proc_mounts = proc_mounts or {}

    def walk(node, mountpoints, children):
        path = node["name"]
        # /proc/self/mounts is keyed by real path (/dev/dm-0), lsblk may give an alias.
        points = set(proc_mounts.get(path, []))
        points.update(proc_mounts.get(os.path.realpath(path), []))
        if node.get("mountpoint"):
            points.add(node["mountpoint"])
        mountpoints.extend((path, p) for p in sorted(points))
        for child in node.get("children", []):
            children.append(child["name"])
            walk(child, mountpoints, children)

    disks = []
    for node in lsblk_json.get("blockdevices", []):
        mountpoints, children = [], []
        walk(node, mountpoints, children)
        disks.append(
            Disk(
                path=node["name"],
                size=int(node.get("size") or 0),
                kind=node.get("type") or "",
                tran=node.get("tran") or "",
                model=(node.get("model") or "").strip(),
                serial=(node.get("serial") or "").strip(),
                sector_size=int(node.get("log-sec") or 512),
                read_only=_flag(node.get("ro")),
                mountpoints=mountpoints,
                children=children,
                partitions={
                    c["name"]: int(c.get("size") or 0)
                    for c in node.get("children", [])
                    if c.get("type") == "part"
                },
                instance=instance_of(node["name"]) if instance_of else "",
            )
        )
    return disks


def list_disks():
    output = subprocess.run(
        [
            "lsblk",
            "--json",
            "--bytes",
            "--paths",
            "--output",
            "NAME,SIZE,TYPE,TRAN,MODEL,SERIAL,LOG-SEC,RO,MOUNTPOINT",
        ],
        check=True,
        stdout=subprocess.PIPE,
        universal_newlines=True,
    ).stdout
    return parse_lsblk(
        json.loads(output), _read_proc_mounts(), instance_of=_connection_instance
    )


def find_disk(disks, path):
    """Return (disk, is_whole_disk) for a disk or partition path, or (None, False)."""
    real = os.path.realpath(path)
    for disk in disks:
        if disk.path == real:
            return disk, True
        if real in disk.children:
            return disk, False
    return None, False


def usb_candidates(disks):
    """USB drives that may be offered to the user: never internal or system drives."""
    return [
        d
        for d in disks
        if d.kind == "disk" and d.tran == "usb" and d.size > 0 and not d.is_system
    ]


def live_medium_unknown(disks):
    return not any(
        m in LIVE_MEDIUM_MOUNTS for d in disks for _, m in d.mountpoints
    )


def has_gpt(path, sector_size):
    with open(path, "rb") as handle:
        handle.seek(sector_size)
        return handle.read(8) == b"EFI PART"


def target_problem(source, target, source_is_gpt):
    """Why this target cannot receive a 1:1 copy of the source, or None."""
    if target.path == source.path:
        return "to jest dysk źródłowy"
    if target.read_only:
        return "dysk jest tylko do odczytu"
    if target.size < source.size:
        return "za mały ({} B, potrzeba {} B)".format(target.size, source.size)
    if target.sector_size != source.sector_size:
        return "inny rozmiar sektora ({} zamiast {})".format(
            target.sector_size, source.sector_size
        )
    if source_is_gpt and target.size != source.size:
        return "źródło ma GPT, a cel ma inny rozmiar (jeszcze nieobsługiwane)"
    return None


def validate_raw_clone(disks, source_path, target_paths, gpt_check=has_gpt):
    """Return a list of problems. An empty list means the clone may proceed."""
    candidates = {d.path: d for d in usb_candidates(disks)}
    source = candidates.get(os.path.realpath(source_path))
    if source is None:
        return [
            "Źródło {} nie jest dozwolonym dyskiem USB (musi być całym dyskiem USB, "
            "innym niż systemowy).".format(source_path)
        ]
    if not target_paths:
        return ["Nie wybrano żadnego dysku docelowego."]
    unknown = [
        d.path
        for p, d in candidates.items()
        if not d.instance
        and p in [os.path.realpath(x) for x in [source_path] + list(target_paths)]
    ]
    if unknown:
        return ["Nie można jednoznacznie rozpoznać: " + ", ".join(unknown)]
    problems = []
    source_is_gpt = gpt_check(source.path, source.sector_size)
    seen = set()
    for path in target_paths:
        real = os.path.realpath(path)
        if real in seen:
            problems.append("Dysk {} wybrano dwa razy.".format(path))
            continue
        seen.add(real)
        target = candidates.get(real)
        if target is None:
            problems.append(
                "Cel {} nie jest dozwolonym dyskiem USB (musi być całym dyskiem USB, "
                "innym niż systemowy).".format(path)
            )
            continue
        reason = target_problem(source, target, source_is_gpt)
        if reason:
            problems.append("Cel {}: {}.".format(path, reason))
    return problems


def validate_partition_clone(
    disks,
    source_path,
    destination_path,
    overwrite_partition_table,
    last_partition_final_byte,
    mapping=None,
):
    """Guard for Rescuezilla's classic (partclone based) clone. Internal disks are allowed.

    last_partition_final_byte assumes 512 byte sectors (as Rescuezilla's sfdisk parser does).
    mapping is {source partition: destination partition}, required when the partition table
    is kept.
    """
    source, _ = find_disk(disks, source_path)
    destination, whole = find_disk(disks, destination_path)
    if source is None:
        return ["Nie znaleziono dysku źródłowego {}.".format(source_path)]
    if destination is None:
        return ["Nie znaleziono dysku docelowego {}.".format(destination_path)]
    problems = []
    if source.path == destination.path:
        problems.append("Źródło i cel to ten sam dysk.")
    if not whole:
        problems.append("Cel musi być całym dyskiem, a nie partycją.")
    if destination.is_system:
        problems.append("Cel zawiera działający system, swap lub nośnik startowy.")
    if destination.mountpoints:
        problems.append(
            "Cel ma zamontowane partycje lub aktywny swap ({}). Najpierw je "
            "odłącz.".format(", ".join(sorted({p for _, p in destination.mountpoints})))
        )
    if destination.read_only:
        problems.append("Cel jest tylko do odczytu.")
    if overwrite_partition_table:
        final_byte = last_partition_final_byte * source.sector_size // 512
        if source.sector_size != destination.sector_size:
            problems.append("Źródło i cel mają różne rozmiary sektora.")
        if final_byte > destination.size:
            problems.append(
                "Cel jest za mały: ostatnia partycja kończy się na bajcie {}, a dysk ma "
                "{} B.".format(final_byte, destination.size)
            )
    else:
        problems.extend(_mapping_problems(source, destination, mapping))
    return problems


def _mapping_problems(source, destination, mapping):
    """Without a new partition table every destination partition must already fit."""
    if not mapping:
        return ["Brak partycji do skopiowania."]
    problems = []
    for source_partition, destination_partition in mapping.items():
        needed = source.partitions.get(os.path.realpath(source_partition))
        available = destination.partitions.get(os.path.realpath(destination_partition))
        if needed is None:
            problems.append(
                "{} nie jest zwykłą partycją źródła (LVM lub system plików na całym "
                "dysku). Bez nadpisywania tablicy partycji jest to "
                "nieobsługiwane.".format(source_partition)
            )
        elif available is None:
            problems.append(
                "Na dysku docelowym nie ma partycji {}.".format(destination_partition)
            )
        elif available < needed:
            problems.append(
                "Partycja {} jest za mała ({} B, potrzeba {} B).".format(
                    destination_partition, available, needed
                )
            )
    return problems
