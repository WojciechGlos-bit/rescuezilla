# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepares the drives, runs the copy engine and writes the report."""
import datetime
import fcntl
import os
import shutil
import subprocess
import tempfile

from usbclone import engine, guard

LOCK_PATH = "/run/lock/rescuezilla-usbclone.lock"


class SessionError(Exception):
    """Refused or impossible. Nothing was written to any target."""


def _run(command):
    return subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
    )


class CloneSession:
    def __init__(
        self, source_path, target_paths, list_disks=guard.list_disks, expected=None
    ):
        """expected: {path: Disk.identity} of the drives as the user saw them."""
        self.list_disks = list_disks
        disks = list_disks()
        problems = guard.validate_raw_clone(disks, source_path, target_paths)
        if problems:
            raise SessionError("\n".join(problems))
        self.source = guard.find_disk(disks, source_path)[0]
        self.targets = [guard.find_disk(disks, p)[0] for p in target_paths]
        if expected is not None:
            for disk in self.drives:
                if expected.get(disk.path) != disk.identity:
                    raise SessionError(
                        "Dysk {} zmienił się od wyświetlenia listy. Odśwież "
                        "listę.".format(disk.path)
                    )
        self.job = engine.CloneJob(self.source.path, [t.path for t in self.targets])
        self.report_path = None
        self.warnings = []

    @property
    def drives(self):
        return [self.source] + self.targets

    def run(self):
        """Call only after the user confirmed. Returns True if all copies are verified."""
        with open(LOCK_PATH, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise SessionError("Inne klonowanie już trwa.")
            return self._run_locked()

    def _run_locked(self):
        self._check_unchanged()
        for disk in self.drives:
            self._unmount(disk)
        restore_writable = False
        inhibitor = None
        try:
            if not self.source.read_only:
                if _run(["blockdev", "--setro", self.source.path]).returncode != 0:
                    raise SessionError("Nie można zablokować zapisu na źródle.")
                restore_writable = True
            inhibitor = self._inhibit_sleep()
            try:
                success = self.job.run(before_write=self._check_unchanged)
            except engine.CloneError as e:
                raise SessionError(str(e)) from e
        finally:
            if restore_writable:
                if _run(["blockdev", "--setrw", self.source.path]).returncode != 0:
                    self.warnings.append("Źródło pozostało tylko do odczytu.")
            if inhibitor is not None:
                inhibitor.terminate()
                inhibitor.wait()
        self.report_path = self._write_report()
        return success

    def _check_unchanged(self):
        """The same physical drives must still be behind the same device names."""
        current = {d.path: d for d in guard.usb_candidates(self.list_disks())}
        for disk in self.drives:
            now = current.get(disk.path)
            # The source may already have been switched to read-only: not part of identity.
            if now is None or now.identity != disk.identity:
                raise SessionError(
                    "Dysk {} zmienił się lub został odłączony. Odśwież listę.".format(
                        disk.path
                    )
                )

    def _unmount(self, disk):
        current = guard.find_disk(self.list_disks(), disk.path)[0]
        if current is None:
            raise SessionError("Dysk {} zniknął.".format(disk.path))
        # Deepest mount points first.
        for device, point in sorted(
            current.mountpoints, key=lambda item: len(item[1]), reverse=True
        ):
            if point == guard.SWAP:
                raise SessionError(
                    "{} jest używany jako swap. Wyłącz go (swapoff) i spróbuj "
                    "ponownie.".format(device)
                )
            result = _run(["umount", point])
            if result.returncode != 0:
                raise SessionError(
                    "Nie można odmontować {} z {}: {}".format(
                        device, point, result.stdout.strip()
                    )
                )
        if guard.find_disk(self.list_disks(), disk.path)[0].mountpoints:
            raise SessionError("Dysk {} nadal jest zamontowany.".format(disk.path))

    def _inhibit_sleep(self):
        if shutil.which("systemd-inhibit") is None:
            self.warnings.append("Nie można zablokować usypiania komputera.")
            return None
        return subprocess.Popen(
            [
                "systemd-inhibit",
                "--what=sleep:idle:handle-lid-switch",
                "--why=Klonowanie pendrive",
                "sleep",
                "infinity",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def summary(self):
        """Report text. Deliberately contains no file names or file contents."""
        job = self.job
        lines = [
            "Raport klonowania pendrive",
            "Data: {}".format(datetime.datetime.now().isoformat(timespec="seconds")),
            "Źródło: {}".format(self.source.describe()),
            "Skopiowany obszar: {} B".format(job.size),
            "SHA-256 źródła: {}".format(job.source_sha256 or "nie obliczono"),
            "Czas: {:.0f} s".format((job.finished or 0) - (job.started or 0)),
            "",
        ]
        for disk, target in zip(self.targets, job.targets):
            if target.state == engine.OK:
                status = "OK, zweryfikowano"
            else:
                status = "NIEWAŻNA KOPIA ({}) {}".format(target.state, target.error)
            lines.append("Cel: {}\n  {}".format(disk.describe(), status))
        ok = sum(t.state == engine.OK for t in job.targets)
        lines += ["", "Poprawne kopie: {} z {}".format(ok, len(job.targets))]
        lines += self.warnings
        return "\n".join(lines) + "\n"

    def _write_report(self):
        try:
            handle, path = tempfile.mkstemp(
                prefix="usbclone-{:%Y%m%d-%H%M%S}-".format(datetime.datetime.now()),
                suffix=".txt",
            )
            with os.fdopen(handle, "w") as report:
                report.write(self.summary())
            os.chmod(path, 0o644)
            return path
        except OSError as e:
            self.warnings.append("Nie zapisano raportu: {}".format(e))
            return None


def progress_fraction(job):
    """0..1 over writing and verification of all targets that are still in play."""
    active = [t for t in job.targets if t.state not in (engine.FAILED, engine.CANCELLED)]
    if not active or not job.size:
        return 0.0
    done = sum(t.written + t.verified for t in active)
    return min(1.0, done / (2.0 * job.size * len(active)))
