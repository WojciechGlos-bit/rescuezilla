# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""1:N sector-by-sector copy engine.

The source is read once and written to every target in parallel. Afterwards each target is
read back and its SHA-256 compared with the source.

A target only gets its first megabyte (partition table and boot code) after the rest of the
data has been read back and verified. The first and last megabyte (where a backup GPT lives)
are wiped on any failure. An interrupted or bad copy therefore does not look like a finished
one.

This module does NOT decide whether a device may be overwritten: see guard.py.
"""
import fcntl
import hashlib
import os
import queue
import stat
import threading
import time

MIB = 1024 * 1024
CHUNK_SIZE = 4 * MIB
HEAD_SIZE = MIB
SYNC_EVERY = 64 * MIB
QUEUE_DEPTH = 4
BLKFLSBUF = 0x1261

WAITING = "waiting"
WRITING = "writing"
VERIFYING = "verifying"
OK = "ok"
FAILED = "failed"
CANCELLED = "cancelled"


class CloneError(Exception):
    """The operation could not run at all (no target was successfully written)."""


class _Cancelled(Exception):
    pass


def _open_device(path, writable):
    """Open a block device or (for tests) a regular file.

    On Linux O_EXCL on a block device fails if it is mounted, and while the descriptor is
    open nobody else can mount it or one of its partitions.
    """
    flags = os.O_RDWR if writable else os.O_RDONLY
    if stat.S_ISBLK(os.stat(path).st_mode):
        flags |= os.O_EXCL
    return os.open(path, flags)


def _size_of(fd):
    return os.lseek(fd, 0, os.SEEK_END)


def _read_exact(fd, length, offset):
    parts = []
    while length > 0:
        data = os.pread(fd, length, offset)
        if not data:
            raise OSError("unexpected end of device at byte {}".format(offset))
        parts.append(data)
        length -= len(data)
        offset += len(data)
    return b"".join(parts)


def _write_all(fd, data, offset):
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        if written <= 0:
            raise OSError("write failed at byte {}".format(offset))
        view = view[written:]
        offset += written


def _drop_cache(fd):
    """Make the following reads come from the device, not from the kernel page cache."""
    os.fsync(fd)
    if stat.S_ISBLK(os.fstat(fd).st_mode):
        fcntl.ioctl(fd, BLKFLSBUF, 0)
    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


class Target:
    def __init__(self, path):
        self.path = path
        self.state = WAITING
        self.error = ""
        self.written = 0
        self.verified = 0
        self.fd = None
        self.size = 0

    @property
    def alive(self):
        return self.state not in (FAILED, CANCELLED)


class CloneJob:
    def __init__(self, source_path, target_paths, chunk_size=CHUNK_SIZE):
        self.source_path = source_path
        self.targets = [Target(p) for p in target_paths]
        self.chunk_size = chunk_size
        self.size = 0
        self.source_sha256 = None
        self.error = ""
        self.started = None
        self.finished = None
        self._cancel = threading.Event()

    def cancel(self):
        self._cancel.set()

    @property
    def cancel_requested(self):
        return self._cancel.is_set()

    @property
    def succeeded(self):
        return bool(self.targets) and all(t.state == OK for t in self.targets)

    def run(self, before_write=None):
        """Run the whole job. Returns True only if every target was verified.

        before_write is called after all devices are opened and locked, but before the first
        write. If it raises, nothing is written.
        """
        self.started = time.time()
        source_fd = None
        wrote_anything = False
        try:
            if not self.targets:
                raise CloneError("no targets")
            source_fd = _open_device(self.source_path, writable=False)
            self.size = _size_of(source_fd)
            if self.size <= 0:
                raise CloneError("source is empty")
            self._open_targets(source_fd)
            if before_write is not None:
                before_write()
            self._check_cancel()
            wrote_anything = True
            self._invalidate_targets()
            head = self._copy(source_fd)
            self._verify_all(head)
        except _Cancelled:
            self._stop_remaining(CANCELLED, "cancelled")
        except Exception as e:
            self.error = str(e)
            self._stop_remaining(FAILED, str(e))
            if not wrote_anything:
                raise CloneError(str(e)) from e
        finally:
            if wrote_anything:
                for t in self.targets:
                    if t.state != OK:
                        self._wipe(t)
            for t in self.targets:
                if t.fd is not None:
                    self._close_target(t)
            if source_fd is not None:
                os.close(source_fd)
            self.finished = time.time()
        return self.succeeded

    # --- steps -----------------------------------------------------------------------

    def _check_cancel(self):
        if self._cancel.is_set():
            raise _Cancelled()

    def _open_targets(self, source_fd):
        source_stat = os.fstat(source_fd)
        seen = {self._identity(source_stat): self.source_path}
        for t in self.targets:
            key = self._identity(os.stat(t.path))
            if key in seen:
                raise CloneError(
                    "{} is the same device as {}".format(t.path, seen[key])
                )
            seen[key] = t.path
            t.fd = _open_device(t.path, writable=True)
            t.size = _size_of(t.fd)
            if t.size < self.size:
                raise CloneError(
                    "{} is smaller than the source ({} < {} bytes)".format(
                        t.path, t.size, self.size
                    )
                )

    @staticmethod
    def _identity(st):
        if stat.S_ISBLK(st.st_mode):
            return ("blk", st.st_rdev)
        return ("file", st.st_dev, st.st_ino)

    def _fail(self, target, message):
        target.state = FAILED
        target.error = message

    def _stop_remaining(self, state, message):
        for t in self.targets:
            if t.state not in (OK, FAILED):
                t.state = state
                t.error = message

    def _invalidate_targets(self):
        """Erase old boot code and a stale backup partition table before copying."""
        for t in self.targets:
            try:
                _write_all(t.fd, bytes(min(HEAD_SIZE, self.size)), 0)
                tail_start = max(0, t.size - MIB)
                _write_all(t.fd, bytes(t.size - tail_start), tail_start)
                os.fsync(t.fd)
                t.state = WRITING
            except OSError as e:
                self._fail(t, "write error: {}".format(e))

    def _copy(self, source_fd):
        head_length = min(HEAD_SIZE, self.size)
        head = _read_exact(source_fd, head_length, 0)
        digest = hashlib.sha256(head)

        queues = [queue.Queue(maxsize=QUEUE_DEPTH) for _ in self.targets]
        threads = [
            threading.Thread(target=self._writer, args=(t, q), daemon=True)
            for t, q in zip(self.targets, queues)
        ]
        for thread in threads:
            thread.start()
        try:
            offset = head_length
            while offset < self.size:
                self._check_cancel()
                if not any(t.alive for t in self.targets):
                    raise CloneError("all targets failed")
                length = min(self.chunk_size, self.size - offset)
                try:
                    data = _read_exact(source_fd, length, offset)
                except OSError as e:
                    raise CloneError("source read error: {}".format(e)) from e
                digest.update(data)
                for q in queues:
                    self._put(q, (offset, data))
                offset += length
        finally:
            # Writers always keep draining their queue, so the end marker gets through.
            for q in queues:
                q.put(None)
            for thread in threads:
                thread.join()
        self._check_cancel()
        self.source_sha256 = digest.hexdigest()
        return head

    def _put(self, q, item):
        while True:
            self._check_cancel()
            try:
                q.put(item, timeout=0.2)
                return
            except queue.Full:
                pass

    def _writer(self, target, q):
        unsynced = 0
        while True:
            item = q.get()
            if item is None:
                break
            if not target.alive or self._cancel.is_set():
                continue
            offset, data = item
            try:
                _write_all(target.fd, data, offset)
                unsynced += len(data)
                # Sync regularly so that progress reflects the real device speed.
                if unsynced >= SYNC_EVERY:
                    os.fdatasync(target.fd)
                    unsynced = 0
                target.written += len(data)
            except Exception as e:
                self._fail(target, "write error: {}".format(e))
        if target.alive and not self._cancel.is_set():
            try:
                os.fsync(target.fd)
            except OSError as e:
                self._fail(target, "write error: {}".format(e))

    def _verify_all(self, head):
        threads = []
        for t in self.targets:
            if t.alive:
                t.state = VERIFYING
                threads.append(
                    threading.Thread(target=self._verify, args=(t, head), daemon=True)
                )
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self._check_cancel()

    def _verify(self, target, head):
        """Verify everything after the head, then write the head and verify it too."""
        try:
            _drop_cache(target.fd)
            digest = hashlib.sha256(head)
            offset = len(head)
            while offset < self.size:
                if self._cancel.is_set():
                    return
                length = min(self.chunk_size, self.size - offset)
                digest.update(_read_exact(target.fd, length, offset))
                offset += length
                target.verified = offset - len(head)
            if digest.hexdigest() != self.source_sha256:
                self._fail(target, "verification failed: SHA-256 differs from source")
                return
            if self._cancel.is_set():
                return
            _write_all(target.fd, head, 0)
            target.written += len(head)
            _drop_cache(target.fd)
            if _read_exact(target.fd, len(head), 0) != head:
                self._fail(target, "verification failed: SHA-256 differs from source")
                return
            target.verified = self.size
            target.state = OK
        except Exception as e:
            self._fail(target, "verification error: {}".format(e))

    def _wipe(self, target):
        if target.fd is None:
            return
        tail_start = max(0, target.size - MIB)
        for offset, length in (
            (0, min(HEAD_SIZE, self.size)),
            (tail_start, target.size - tail_start),
        ):
            try:
                _write_all(target.fd, bytes(length), offset)
                os.fsync(target.fd)
            except OSError:
                # Typically the drive was unplugged. It is already reported as not OK.
                pass

    def _close_target(self, target):
        try:
            os.close(target.fd)
        except OSError as e:
            self._fail(target, "close error: {}".format(e))
        target.fd = None
