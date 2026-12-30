#!/usr/bin/env python3
# Copyright (C) 2026 Intel Corporation
# SPDX-License-Identifier: Apache-2.0
"""Calculate what a TD measures of its boot files, without booting it: MRTD (the firmware's code), RTMR1 (the kernel) and
RTMR2 (the command line and the initrd). For a TD that QEMU boots directly (-kernel).

Usage: calc-measurements.py <firmware> <vmlinuz> <initrd> "<kernel command line, as given to -append>"

Prints the values as JSON lines. They are valid for:
  - Canonical's TDX host stack for Ubuntu 24.04 with QEMU 8.2. It decides how the firmware is loaded into the TD (MRTD).
    QEMU before 10.0 also fills in the kernel's setup header, so the TD measures a changed kernel
  - the q35 machine with 2.75 GB of memory or more: from there on, the initrd's address in that header is always the same
  - Canonical's OVMF.tdx.fd (2024.02-3+tdx1.0) with Secure Boot off, as make-encrypted-image.sh makes it
RTMR0 (the firmware's settings, the TD's virtual hardware) isn't calculated.
tdx-measure (08fc620) gives the same RTMR2 for this setup, but another MRTD (it loads the firmware page by page) and another
RTMR1 (it expects a separator event that this firmware doesn't record).
"""
import hashlib
import struct
import sys
import uuid

CMDLINE_ADDR, REAL_ADDR = 0x20000, 0x10000  # where QEMU puts the command line and the kernel's setup code
LOW_MEMORY = 0x80000000  # q35 keeps 2 GiB of memory below 4 GiB
ACPI_ROOM = 0x28000  # what QEMU keeps free at the end of it


def sha384(data):
    return hashlib.sha384(data).digest()


def rtmr(digests):
    value = bytes(48)
    for digest in digests:
        value = sha384(value + digest)
    return value.hex()


def mrtd(firmware):
    """MRTD: the TDX module records every page that is added to the TD, and the content of the firmware's code.

    The firmware lists its memory sections in its TDX metadata. For each section, all pages are added first
    (TDH.MEM.PAGE.ADD), then the content is recorded in pieces of 256 bytes (TDH.MR.EXTEND)."""
    entry = firmware.rfind(uuid.UUID("e47a6535-984a-4798-865e-4685a7bf8ec2").bytes_le)
    if entry < 6:
        sys.exit("not a TDX firmware file: it has no TDX metadata")
    start = len(firmware) - struct.unpack_from("<I", firmware, entry - 6)[0]
    if firmware[start:start + 4] != b"TDVF":
        sys.exit("the firmware's TDX metadata isn't where it should be")
    h = hashlib.sha384()
    for i in range(struct.unpack_from("<I", firmware, start + 12)[0]):
        offset, _, address, size, _, attributes = struct.unpack_from("<IIQQII", firmware, start + 16 + 32 * i)
        if not attributes & 2:  # PAGE.AUG: added after the measurement
            for page in range(0, size, 4096):
                h.update(b"MEM.PAGE.ADD".ljust(16, b"\0") + struct.pack("<Q", address + page) + bytes(104))
        if attributes & 1:  # MR.EXTEND: the content is measured
            for piece in range(0, size, 256):
                h.update(b"MR.EXTEND".ljust(16, b"\0") + struct.pack("<Q", address + piece) + bytes(104))
                h.update(firmware[offset + piece:offset + piece + 256])
    return h.hexdigest()


def fill_setup_header(kernel, initrd_size):
    """The kernel as QEMU hands it to the firmware (x86_load_linux() in hw/i386/x86.c)."""
    k = bytearray(kernel)
    if k[0x202:0x206] != b"HdrS" or struct.unpack_from("<H", k, 0x206)[0] < 0x20C:
        sys.exit("not a Linux kernel image that this calculation supports (boot protocol 2.12 or later)")
    any_address = struct.unpack_from("<H", k, 0x236)[0] & 2  # XLF_CAN_BE_LOADED_ABOVE_4G
    initrd_max = 0xFFFFFFFF if any_address else struct.unpack_from("<I", k, 0x22C)[0]
    initrd_max = min(initrd_max, LOW_MEMORY - ACPI_ROOM - 1)
    k[0x210] = 0xB0  # type_of_loader: QEMU
    k[0x211] |= 0x80  # loadflags: CAN_USE_HEAP
    struct.pack_into("<II", k, 0x218, (initrd_max - initrd_size) & ~4095, initrd_size)
    struct.pack_into("<H", k, 0x224, CMDLINE_ADDR - REAL_ADDR - 0x200)
    struct.pack_into("<I", k, 0x228, CMDLINE_ADDR)
    return bytes(k)


def authenticode(pe):
    """The hash of a PE file that UEFI firmware measures: everything except the checksum and the signature."""
    head = struct.unpack_from("<I", pe, 0x3C)[0]
    if pe[head:head + 4] != b"PE\0\0":
        sys.exit("the kernel isn't an EFI program")
    sections, optional_size = struct.unpack_from("<H12xH", pe, head + 6)
    optional = head + 24
    headers_size = struct.unpack_from("<I", pe, optional + 60)[0]
    pe32_plus = struct.unpack_from("<H", pe, optional)[0] == 0x20B
    signature = optional + (144 if pe32_plus else 128)
    signature_size = struct.unpack_from("<I", pe, signature + 4)[0]
    h = hashlib.sha384(pe[:optional + 64] + pe[optional + 68:signature] + pe[signature + 8:headers_size])
    hashed = headers_size
    table = [struct.unpack_from("<II", pe, optional + optional_size + 40 * i + 16) for i in range(sections)]
    for size, start in sorted(table, key=lambda section: section[1]):
        h.update(pe[start:start + size])
        hashed += size
    h.update(pe[hashed:len(pe) - signature_size])
    return h.digest()


def main():
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    files = []
    for path in sys.argv[1:4]:
        with open(path, "rb") as f:
            files.append(f.read())
    firmware, kernel, initrd = files
    # QEMU adds " initrd=initrd"; the firmware measures the text as UTF-16 with its closing zero
    cmdline = (sys.argv[4] + " initrd=initrd\0").encode("utf-16-le")
    rtmr1 = [authenticode(fill_setup_header(kernel, len(initrd)))]
    rtmr1 += [sha384(event) for event in (b"Calling EFI Application from Boot Option", b"Exit Boot Services Invocation",
                                          b"Exit Boot Services Returned with Success")]
    print(f'"mr_td": "{mrtd(firmware)}",')
    print(f'"rtmr_1": "{rtmr(rtmr1)}",')
    print(f'"rtmr_2": "{rtmr([sha384(cmdline), sha384(initrd)])}",')


if __name__ == "__main__":
    main()
