# Copyright (C) 2026 Rescuezilla fork contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Checks and confirmation for the classic command-line clone."""
from usbclone import guard


def approve(
    disks,
    source,
    destination,
    overwrite_partition_table,
    last_partition_final_byte,
    assume_yes=False,
    ask=input,
    mapping=None,
):
    problems = guard.validate_partition_clone(
        disks,
        source,
        destination,
        overwrite_partition_table,
        last_partition_final_byte,
        mapping,
    )
    if problems:
        print("ODMOWA:\n" + "\n".join(problems))
        return False
    disk = guard.find_disk(disks, destination)[0]
    print("Ten dysk zostanie nadpisany: " + disk.describe())
    for source_partition, destination_partition in (mapping or {}).items():
        print("  {} -> {}".format(source_partition, destination_partition))
    if assume_yes:
        return True
    try:
        answer = ask("Wpisz {} aby rozpocząć: ".format(guard.CONFIRMATION_WORD))
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip() != guard.CONFIRMATION_WORD:
        print("Anulowano. Nic nie zapisano.")
        return False
    return True
