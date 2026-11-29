#!/usr/bin/python3
# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Entry point. Without arguments opens the window, otherwise works in the terminal."""
import argparse
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.realpath(__file__))))

from usbclone import engine, guard  # noqa: E402
from usbclone.session import CloneSession, progress_fraction  # noqa: E402


def parse_args(argv):
    parser = argparse.ArgumentParser(
        prog="rescuezilla-usbclone",
        description="Kopia 1:1 pendrive'a na wiele dysków USB z weryfikacją SHA-256.",
    )
    parser.add_argument("--list", action="store_true", help="pokaż dozwolone dyski")
    parser.add_argument("--source", help="dysk źródłowy, np. /dev/sdb")
    parser.add_argument(
        "--target", nargs="+", action="append", help="jeden lub więcej dysków do skasowania"
    )
    args = parser.parse_args(argv)
    args.target = [t for group in (args.target or []) for t in group]
    if bool(args.source) != bool(args.target):
        parser.error("--source i --target podaje się razem")
    return args


def _say(text, end="\n"):
    try:
        print(text, end=end, flush=True)
    except OSError:
        # The terminal is gone. Keep going so that the clean-up finishes.
        pass


def run_terminal(session, ask=input):
    source = session.source
    print("Źródło (tylko odczyt):\n  " + source.describe() + source.mount_note())
    print("Te dyski zostaną SKASOWANE:")
    for disk in session.targets:
        print("  " + disk.describe() + disk.mount_note())
    try:
        answer = ask("Wpisz {} aby rozpocząć: ".format(guard.CONFIRMATION_WORD))
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip() != guard.CONFIRMATION_WORD:
        print("Anulowano. Nic nie zapisano.")
        return 1

    # Closing the terminal or a shutdown must stop the copy cleanly, not kill it.
    previous = {
        number: signal.signal(number, lambda *_: session.job.cancel())
        for number in (signal.SIGTERM, signal.SIGHUP)
    }
    outcome = {}

    def work():
        try:
            outcome["ok"] = session.run()
        except Exception as e:
            outcome["error"] = str(e)

    thread = threading.Thread(target=work)
    thread.start()
    while thread.is_alive():
        try:
            time.sleep(1)
            states = " ".join(
                "{}:{}".format(t.path, t.state) for t in session.job.targets
            )
            _say(
                "\r{:5.1f}%  {}".format(100 * progress_fraction(session.job), states),
                end="",
            )
        except KeyboardInterrupt:
            session.job.cancel()
            _say("\nPrzerywam…")
    for number, handler in previous.items():
        signal.signal(number, handler)
    _say("")
    if "error" in outcome:
        _say("BŁĄD: " + outcome["error"])
        return 1
    _say(session.summary())
    if session.report_path:
        _say("Raport: " + session.report_path)
    return 0 if outcome["ok"] else 1


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if os.geteuid() != 0:
        print("Wymagane uprawnienia administratora (root).")
        return 1
    if args.list:
        disks = guard.list_disks()
        for disk in guard.usb_candidates(disks):
            print(disk.describe())
        if guard.live_medium_unknown(disks):
            print("UWAGA: nie rozpoznano nośnika startowego. Sprawdź dyski uważnie.")
        return 0
    if args.source:
        try:
            session = CloneSession(args.source, args.target)
        except Exception as e:
            print("ODMOWA:\n" + str(e))
            return 1
        return run_terminal(session)
    from usbclone import gui

    return gui.run()


if __name__ == "__main__":
    sys.exit(main())
