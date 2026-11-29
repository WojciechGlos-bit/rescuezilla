# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
import argparse
import contextlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

from cli.args import parse_arguments
from usbclone import classic, engine, guard, session

MIB = 1024 * 1024


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.data = os.urandom(5 * MIB + 512)
        self.source = self._file("source", self.data)

    def _file(self, name, content):
        path = os.path.join(self.dir.name, name)
        with open(path, "wb") as handle:
            handle.write(content)
        return path

    def _read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def _targets(self, count, size=None):
        size = len(self.data) if size is None else size
        return [self._file("t{}".format(i), b"\xaa" * size) for i in range(count)]

    def _job(self, targets):
        return engine.CloneJob(self.source, targets, chunk_size=256 * 1024)

    def test_one_to_many_is_identical(self):
        targets = self._targets(4)
        job = self._job(targets)
        self.assertTrue(job.run())
        for path in targets:
            self.assertEqual(self._read(path), self.data)
        self.assertEqual(self._read(self.source), self.data)

    def test_larger_target_keeps_middle_and_wipes_tail(self):
        (target,) = self._targets(1, len(self.data) + 3 * MIB)
        self.assertTrue(self._job([target]).run())
        result = self._read(target)
        self.assertEqual(result[: len(self.data)], self.data)
        self.assertEqual(result[len(self.data) : -MIB], b"\xaa" * (2 * MIB))
        self.assertEqual(result[-MIB:], bytes(MIB))

    def test_refusals_write_nothing(self):
        good = self._targets(1)[0]
        small = self._file("small", b"\xaa" * MIB)
        for targets in ([good, small], [good, self.source], [good, good], []):
            with self.assertRaises(engine.CloneError):
                self._job(targets).run()
            self.assertEqual(self._read(good), b"\xaa" * len(self.data))
            self.assertEqual(self._read(self.source), self.data)

    def test_head_is_written_only_after_the_rest_is_verified(self):
        (target,) = self._targets(1)
        seen = []
        real = engine._drop_cache

        def observe(fd):
            seen.append(os.pread(fd, MIB, 0))
            real(fd)

        with mock.patch.object(engine, "_drop_cache", observe):
            self.assertTrue(self._job([target]).run())
        self.assertEqual(seen, [bytes(MIB), self.data[:MIB]])

    def test_corrupted_head_is_detected(self):
        (target,) = self._targets(1)
        job = self._job([target])
        calls = []
        real = engine._drop_cache

        def corrupt(fd):
            calls.append(fd)
            if len(calls) == 2:
                os.pwrite(fd, bytes([self.data[100] ^ 1]), 100)
            real(fd)

        with mock.patch.object(engine, "_drop_cache", corrupt):
            self.assertFalse(job.run())
        self.assertEqual(self._read(target)[:MIB], bytes(MIB))

    def test_cancel_during_verification_wipes_both_ends(self):
        targets = self._targets(2)
        job = self._job(targets)
        real = engine._drop_cache

        def cancel(fd):
            job.cancel()
            real(fd)

        with mock.patch.object(engine, "_drop_cache", cancel):
            self.assertFalse(job.run())
        for path in targets:
            self.assertEqual(self._read(path)[:MIB], bytes(MIB))
            self.assertEqual(self._read(path)[-MIB:], bytes(MIB))

    def test_before_write_can_veto(self):
        (target,) = self._targets(1)

        def veto():
            raise RuntimeError("changed")

        with self.assertRaises(engine.CloneError):
            self._job([target]).run(before_write=veto)
        self.assertEqual(self._read(target), b"\xaa" * len(self.data))

    def test_one_failing_target_does_not_stop_others(self):
        targets = self._targets(3)
        job = self._job(targets)
        real = engine._write_all

        def flaky(fd, data, offset):
            if fd == job.targets[1].fd and offset >= 2 * MIB:
                raise OSError("unplugged")
            real(fd, data, offset)

        with mock.patch.object(engine, "_write_all", flaky):
            self.assertFalse(job.run())
        self.assertEqual(
            [t.state for t in job.targets], [engine.OK, engine.FAILED, engine.OK]
        )
        self.assertEqual(self._read(targets[0]), self.data)
        self.assertEqual(self._read(targets[2]), self.data)
        self.assertEqual(self._read(targets[1])[:MIB], bytes(MIB))

    def test_corruption_is_detected_and_head_wiped(self):
        targets = self._targets(2)
        job = self._job(targets)
        real = engine._drop_cache

        def corrupt(fd):
            if fd == job.targets[0].fd:
                os.pwrite(fd, bytes([self.data[3 * MIB] ^ 1]), 3 * MIB)
            real(fd)

        with mock.patch.object(engine, "_drop_cache", corrupt):
            self.assertFalse(job.run())
        self.assertEqual([t.state for t in job.targets], [engine.FAILED, engine.OK])
        self.assertIn("SHA-256", job.targets[0].error)
        self.assertEqual(self._read(targets[0])[:MIB], bytes(MIB))

    def test_source_read_error_fails_all(self):
        targets = self._targets(2)
        job = self._job(targets)
        real = engine._read_exact

        def broken(fd, length, offset):
            if offset >= 2 * MIB:
                raise OSError("bad sector")
            return real(fd, length, offset)

        with mock.patch.object(engine, "_read_exact", broken):
            self.assertFalse(job.run())
        for path, target in zip(targets, job.targets):
            self.assertEqual(target.state, engine.FAILED)
            self.assertEqual(self._read(path)[:MIB], bytes(MIB))

    def test_cancel_during_copy(self):
        targets = self._targets(2)
        job = self._job(targets)
        real = engine._read_exact

        def cancelling(fd, length, offset):
            if offset >= 2 * MIB:
                job.cancel()
            return real(fd, length, offset)

        with mock.patch.object(engine, "_read_exact", cancelling):
            self.assertFalse(job.run())
        for path, target in zip(targets, job.targets):
            self.assertEqual(target.state, engine.CANCELLED)
            self.assertEqual(self._read(path)[:MIB], bytes(MIB))


def node(name, size=1000, tran="usb", mount=None, children=(), **extra):
    result = {"name": name, "size": size, "type": "disk", "tran": tran}
    result.update({"log-sec": 512, "ro": False, "mountpoint": mount})
    result["children"] = list(children)
    result.update(extra)
    return result


def partition(name, size, mount=None):
    return {"name": name, "size": size, "type": "part", "mountpoint": mount}


def sample_disks():
    return guard.parse_lsblk(
        {
            "blockdevices": [
                node("/dev/sda", 5000, "sata"),
                node(
                    "/dev/sdb",
                    children=[node("/dev/sdb1", mount="/cdrom", tran=None)],
                ),
                node("/dev/sdc", 1000, children=[partition("/dev/sdc1", 500)]),
                node("/dev/sdd", 2000),
                node("/dev/sde", 900),
                node("/dev/sdf", 1000, ro="1"),
                node("/dev/sdg", 1000, **{"log-sec": 4096}),
                node("/dev/sdh", 0),
                node("/dev/sdi", children=[partition("/dev/sdi1", 500, "/home")]),
                node("/dev/sdj", children=[partition("/dev/sdj1", 500, "[SWAP]")]),
                node("/dev/sdk", children=[partition("/dev/sdk1", 500, "/mnt/x")]),
                node("/dev/sdl", children=[partition("/dev/sdl1", 500)]),
                node("/dev/sdm", children=[partition("/dev/sdm1", 400)]),
            ]
        },
        instance_of=lambda path: path + "#1",
    )


class GuardTest(unittest.TestCase):
    def check(self, source, targets, gpt=False):
        return guard.validate_raw_clone(
            sample_disks(), source, targets, gpt_check=lambda *_: gpt
        )

    def test_only_foreign_usb_drives_are_offered(self):
        paths = [d.path for d in guard.usb_candidates(sample_disks())]
        self.assertNotIn("/dev/sda", paths)
        self.assertNotIn("/dev/sdb", paths)
        self.assertNotIn("/dev/sdh", paths)
        self.assertIn("/dev/sdc", paths)
        self.assertNotIn("/dev/sdi", paths)
        self.assertNotIn("/dev/sdj", paths)

    def test_valid(self):
        self.assertEqual(self.check("/dev/sdc", ["/dev/sdd"]), [])

    def test_refused(self):
        for target in ("sda", "sdb", "sdc", "sdc1", "sde", "sdf", "sdg", "sdz"):
            self.assertTrue(self.check("/dev/sdc", ["/dev/" + target]), target)
        for source in ("/dev/sda", "/dev/sdb", "/dev/sdc1"):
            self.assertTrue(self.check(source, ["/dev/sdd"]), source)
        self.assertTrue(self.check("/dev/sdc", []))
        self.assertTrue(self.check("/dev/sdc", ["/dev/sdd", "/dev/sdd"]))

    def test_gpt_needs_equal_size(self):
        self.assertTrue(self.check("/dev/sdc", ["/dev/sdd"], gpt=True))

    def test_classic_clone(self):
        def check(source, destination, overwrite=True, last=900):
            return guard.validate_partition_clone(
                sample_disks(), source, destination, overwrite, last
            )

        self.assertEqual(check("/dev/sdc", "/dev/sda"), [])
        self.assertTrue(check("/dev/sdc", "/dev/sdc"))
        self.assertTrue(check("/dev/sdc", "/dev/sdc1"))
        self.assertTrue(check("/dev/sdc", "/dev/sdb"))
        self.assertTrue(check("/dev/sdc", "/dev/sdd", last=2001))
        self.assertTrue(check("/dev/sdc", "/dev/sdd", False, 2001))  # no mapping

    def test_classic_refuses_mounted_destination(self):
        for name in ("sdi", "sdj", "sdk"):
            problems = guard.validate_partition_clone(
                sample_disks(), "/dev/sdc", "/dev/" + name, True, 900
            )
            self.assertTrue(problems, name)

    def test_classic_keeping_partition_table(self):
        def check(destination, mapping):
            return guard.validate_partition_clone(
                sample_disks(), "/dev/sdl", destination, False, 0, mapping
            )

        self.assertEqual(check("/dev/sdc", {"/dev/sdl1": "/dev/sdc1"}), [])
        # no mapping, missing partition, partition of another disk, too small, not a partition
        self.assertTrue(check("/dev/sdc", {}))
        self.assertTrue(check("/dev/sdd", {"/dev/sdl1": "/dev/sdd1"}))
        self.assertTrue(check("/dev/sdd", {"/dev/sdl1": "/dev/sdc1"}))
        self.assertTrue(check("/dev/sdm", {"/dev/sdl1": "/dev/sdm1"}))
        self.assertTrue(check("/dev/sdc", {"/dev/vg/root": "/dev/vg/root"}))

    def test_classic_4k_sectors(self):
        disks = sample_disks()
        guard.find_disk(disks, "/dev/sdg")[0].size = 8000
        args = (disks, "/dev/sdg", "/dev/sdd", True, 900)
        self.assertTrue(guard.validate_partition_clone(*args))

    def test_replugged_identical_drives_are_noticed(self):
        before = sample_disks()
        after = sample_disks()
        guard.find_disk(after, "/dev/sdd")[0].instance = "/dev/sdd#2"
        seen = {d.path: d.identity for d in before}
        with mock.patch.object(guard, "has_gpt", lambda *_: False):
            with mock.patch.object(
                guard, "validate_raw_clone", lambda *_args: []
            ):
                session.CloneSession(
                    "/dev/sdc", ["/dev/sdd"], list_disks=lambda: before, expected=seen
                )
                with self.assertRaises(session.SessionError):
                    session.CloneSession(
                        "/dev/sdc",
                        ["/dev/sdd"],
                        list_disks=lambda: after,
                        expected=seen,
                    )

    def test_unrecognised_connection_is_refused(self):
        disks = sample_disks()
        guard.find_disk(disks, "/dev/sdd")[0].instance = ""
        self.assertTrue(
            guard.validate_raw_clone(
                disks, "/dev/sdc", ["/dev/sdd"], gpt_check=lambda *_: False
            )
        )

    def test_mounts_found_through_device_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            real = os.path.join(os.path.realpath(directory), "dm-0")
            alias = os.path.join(os.path.realpath(directory), "mapper")
            open(real, "w").close()
            os.symlink(real, alias)
            (disk,) = guard.parse_lsblk(
                {"blockdevices": [node(alias)]}, proc_mounts={real: ["/"]}
            )
            self.assertTrue(disk.is_system)

    def test_classic_confirmation(self):
        def approve(answer, destination="/dev/sdd", yes=False):
            with contextlib.redirect_stdout(io.StringIO()):
                return classic.approve(
                    sample_disks(),
                    "/dev/sdc",
                    destination,
                    True,
                    900,
                    assume_yes=yes,
                    ask=lambda _: answer,
                )

        self.assertTrue(approve("KASUJ"))
        self.assertFalse(approve("tak"))
        self.assertTrue(approve("", yes=True))
        self.assertFalse(approve("KASUJ", destination="/dev/sdc", yes=True))


class ArgumentTest(unittest.TestCase):
    def parse(self, *argv):
        with mock.patch.object(sys, "argv", ["x"] + list(argv)):
            return parse_arguments(argparse.ArgumentParser())

    def test_partition_table_option_can_be_disabled(self):
        base = ["clone", "--source", "a", "--destination", "b"]
        self.assertTrue(self.parse(*base).overwrite_partition_table)
        args = self.parse(*base, "--no-overwrite-partition-table")
        self.assertFalse(args.overwrite_partition_table)

    def test_yes_is_off_by_default(self):
        self.assertFalse(self.parse("clone", "a", "b").yes)


if __name__ == "__main__":
    unittest.main()
