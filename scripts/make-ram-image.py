#!/usr/bin/env python3
"""Combine the stock kernel with the test initramfs for `fastboot boot`.

Runs on the owner's computer, because the stock boot image and its adbd are
Rakuten's and cannot be published. Everything but the ramdisk is copied from
the stock image unchanged. Nothing here talks to a device.
"""
import argparse
import hashlib
import pathlib
import posixpath
import stat
import struct
import sys
import zlib

import mkcpio

HEADER = struct.Struct("<8s10I16s512s32s1024s")
STOCK_16_2_0 = "980bd508c7c3171d91b3f77d5f8706f0ff86651fa4d04721a57537c78a4eef1f"
# Kernel, ramdisk and tag addresses of the ntx_6sl boot images.
ADDRESSES = (0x80808000, 0x81800000, 0x80800100)
# U-Boot's own `downloadsize`. It downloads to 0x8a000000 and copies the ramdisk
# to 0x81800000, so 128 MiB is what stays clear of the download.
DOWNLOAD_LIMIT = 0x16000000
RAM_LIMIT = 128 << 20
# The reader has 467 MB, and the unpacked files stay in it.
UNPACKED_LIMIT = 256 << 20


def pad(data, size):
    return data + b"\0" * (-len(data) % size)


def read_image(path):
    image = pathlib.Path(path).read_bytes()
    if len(image) < HEADER.size or image[:8] != b"ANDROID!":
        sys.exit(f"{path} is not an Android boot image")
    fields = list(HEADER.unpack_from(image))
    page = fields[8]
    if page != 2048 or fields[11].rstrip(b"\0") != b"ntx_6sl":
        sys.exit(f"{path} is not a boot image for the ntx_6sl board")
    if (fields[2], fields[4], fields[7]) != ADDRESSES or fields[5]:
        sys.exit(f"{path} loads somewhere unexpected; not touching it")
    kernel = image[page : page + fields[1]]
    start = page + len(pad(kernel, page))
    ramdisk = image[start : start + fields[3]]
    if len(kernel) != fields[1] or len(ramdisk) != fields[3]:
        sys.exit(f"{path} is cut short")
    if fields[13] != image_id(kernel, ramdisk):
        sys.exit(f"{path} does not match its own checksum")
    return fields, kernel, ramdisk


def image_id(kernel, ramdisk):
    digest = hashlib.sha1()
    for part in (kernel, ramdisk, b""):
        digest.update(part + struct.pack("<I", len(part)))
    return digest.digest().ljust(32, b"\0")


def records(archive):
    """Yields (name, mode, data) as strictly as the kernel's own unpacker."""
    at, closed = 0, False
    while at < len(archive):
        if closed and not archive[at]:
            at += 1
            continue
        if at % 4 or archive[at : at + 6] != b"070701":
            raise ValueError(f"no newc header at offset {at}")
        fields = struct.unpack(">13I", bytes.fromhex(archive[at + 6 : at + 110].decode("ascii")))
        mode, size, length = fields[1], fields[6], fields[11]
        data = at + 110 + length
        name = archive[at + 110 : data]
        data += -data % 4
        end = data + size
        if not length or len(name) != length or name[-1] or end > len(archive):
            raise ValueError(f"the entry at offset {at} is cut short")
        name = name[:-1].decode()
        closed = name == "TRAILER!!!"
        if not closed:
            yield name, mode, archive[data:end]
        at = end + -end % 4
    if not closed:
        raise ValueError("the end marker is missing")


def unpack(ramdisk, source):
    """The kernel takes several gzip archives in a row, so all are read."""
    entries, left = [], UNPACKED_LIMIT
    try:
        while True:
            member = zlib.decompressobj(31)
            archive = member.decompress(ramdisk, left + 1)
            left -= len(archive)
            if left < 0:
                sys.exit(f"{source} unpacks to more than {UNPACKED_LIMIT} bytes")
            if not member.eof:
                raise ValueError("the gzip data is cut short")
            entries += records(archive)
            ramdisk = member.unused_data.lstrip(b"\0")
            if not ramdisk:
                return entries
    except (ValueError, struct.error, zlib.error) as error:
        sys.exit(f"{source} is not a complete gzip newc archive: {error}")


def extract(ramdisk, wanted):
    for name, mode, data in unpack(ramdisk, "the ramdisk"):
        if name == wanted and stat.S_ISREG(mode):
            return data
    sys.exit(f"{wanted} is not in that image")


def check_initramfs(ramdisk, source):
    """Without a working /init the kernel would go on to mount the eMMC."""
    files = {}
    dirs = {"/"}
    for name, mode, data in unpack(ramdisk, source):
        if stat.S_ISBLK(mode):
            sys.exit(f"{source} contains the block device {name}")
        raw_parts = [p for p in name.split("/") if p and p != "."]
        if any(p == ".." for p in raw_parts):
            continue
        path = "/" + "/".join(raw_parts)
        if path == "/":
            continue
        parent = posixpath.dirname(path)
        if parent not in dirs:
            continue
        # A later entry replaces an earlier one of the same name.
        if stat.S_ISDIR(mode):
            files.pop(path, None)
            dirs.add(path)
        else:
            dirs.discard(path)
            files[path] = (mode, data)

    def executable(path):
        mode, data = files.get(path, (0, b""))
        return stat.S_ISREG(mode) and mode & 0o111 and data

    if not executable("/init"):
        sys.exit(f"{source} has no executable /init")
    first = files["/init"][1].split(b"\n", 1)[0]
    if first.startswith(b"#!"):
        interpreter = (first[2:].split() or [b""])[0].decode(errors="replace")
        if not interpreter.startswith("/") or ".." in interpreter.split("/") or not executable(interpreter):
            sys.exit(f"{source} has no executable {interpreter} to run /init")


def check_stock(path, allow_unknown):
    known = hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == STOCK_16_2_0
    if not known and not allow_unknown:
        sys.exit(f"{path} is not the known 16.2.0 image; --allow-unknown-stock uses it anyway")
    return known


def check_size(size):
    for limit, reason in (
        (DOWNLOAD_LIMIT, "the bootloader accepts"),
        (RAM_LIMIT, "fits below its download buffer"),
    ):
        if size > limit:
            sys.exit(f"the image has {size} bytes, more than the {limit} {reason}")


def build(stock, initramfs, adbd=None, allow_unknown_stock=False):
    check_stock(stock, allow_unknown_stock)
    fields, kernel, _ = read_image(stock)
    page = fields[8]
    ramdisk = pathlib.Path(initramfs).read_bytes()
    check_initramfs(ramdisk, initramfs)
    if adbd:
        # The kernel unpacks archives placed one after the other.
        ramdisk = pad(ramdisk, 4) + mkcpio.pack(
            [("sbin/adbd", stat.S_IFREG | 0o750, adbd, (0, 0))]
        )
    fields[3] = len(ramdisk)
    fields[13] = image_id(kernel, ramdisk)
    image = pad(HEADER.pack(*fields), page) + pad(kernel, page) + pad(ramdisk, page)
    check_size(len(image))
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stock", required=True, help="stock 16.2.0 boot image")
    parser.add_argument("--initramfs", required=True, help="vision5-ramtest-initramfs.cpio.gz")
    parser.add_argument("--adbd-from", help="boot image whose adbd keeps root; USB then offers adb")
    parser.add_argument("--allow-unknown-stock", action="store_true",
                        help="accept a stock image other than the known 16.2.0 one")
    parser.add_argument("--output", required=True)
    options = parser.parse_args()

    known = check_stock(options.stock, options.allow_unknown_stock)
    adbd = None
    if options.adbd_from:
        adbd = extract(read_image(options.adbd_from)[2], "sbin/adbd")
    image = build(options.stock, options.initramfs, adbd, options.allow_unknown_stock)
    pathlib.Path(options.output).write_bytes(image)
    print(f"stock image: {'the known 16.2.0 image' if known else 'NOT the known 16.2.0 image'}")
    print(f"rescue access: {'adb' if adbd else 'telnet over USB network (192.168.7.2)'}")
    print(f"{options.output}: {len(image)} bytes, sha256 {hashlib.sha256(image).hexdigest()}")
    print("start it from RAM only: fastboot boot " + options.output)


if __name__ == "__main__":
    main()
