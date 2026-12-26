#!/usr/bin/env python3
"""Combine the stock kernel with the test initramfs for `fastboot boot`.

Runs on the owner's computer, because the stock boot image and its adbd are
Rakuten's and cannot be published. Everything but the ramdisk is copied from
the stock image unchanged. Nothing here talks to a device.
"""
import argparse
import gzip
import hashlib
import pathlib
import stat
import struct
import sys

import mkcpio

HEADER = struct.Struct("<8s10I16s512s32s1024s")
STOCK_16_2_0 = "980bd508c7c3171d91b3f77d5f8706f0ff86651fa4d04721a57537c78a4eef1f"
# Kernel, ramdisk and tag addresses of the ntx_6sl boot images.
ADDRESSES = (0x80808000, 0x81800000, 0x80800100)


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


def extract(ramdisk, wanted):
    archive, at = gzip.decompress(ramdisk), 0
    while archive[at : at + 6] == b"070701":
        fields = [int(archive[at + 6 + i * 8 : at + 14 + i * 8], 16) for i in range(13)]
        size, length = fields[6], fields[11]
        name = archive[at + 110 : at + 109 + length].decode()
        data = at + 110 + length
        data += -data % 4
        if name == wanted:
            return archive[data : data + size]
        if name == "TRAILER!!!":
            break
        at = data + size
        at += -at % 4
    sys.exit(f"{wanted} is not in that image")


def build(stock, initramfs, adbd=None):
    fields, kernel, _ = read_image(stock)
    page = fields[8]
    ramdisk = pathlib.Path(initramfs).read_bytes()
    if ramdisk[:2] != b"\x1f\x8b":
        sys.exit(f"{initramfs} is not gzip, the only format this kernel unpacks")
    if adbd:
        # The kernel unpacks archives placed one after the other.
        ramdisk = pad(ramdisk, 4) + mkcpio.pack(
            [("sbin/adbd", stat.S_IFREG | 0o750, adbd, (0, 0))]
        )
    fields[3] = len(ramdisk)
    fields[13] = image_id(kernel, ramdisk)
    return pad(HEADER.pack(*fields), page) + pad(kernel, page) + pad(ramdisk, page)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stock", required=True, help="stock 16.2.0 boot image")
    parser.add_argument("--initramfs", required=True, help="vision5-ramtest-initramfs.cpio.gz")
    parser.add_argument("--adbd-from", help="boot image whose adbd keeps root; USB then offers adb")
    parser.add_argument("--output", required=True)
    options = parser.parse_args()

    known = hashlib.sha256(pathlib.Path(options.stock).read_bytes()).hexdigest() == STOCK_16_2_0
    adbd = None
    if options.adbd_from:
        adbd = extract(read_image(options.adbd_from)[2], "sbin/adbd")
    image = build(options.stock, options.initramfs, adbd)
    pathlib.Path(options.output).write_bytes(image)
    print(f"stock image: {'the known 16.2.0 image' if known else 'NOT the known 16.2.0 image'}")
    print(f"rescue access: {'adb' if adbd else 'telnet over USB network (192.168.7.2)'}")
    print(f"{options.output}: {len(image)} bytes, sha256 {hashlib.sha256(image).hexdigest()}")
    print("start it from RAM only: fastboot boot " + options.output)


if __name__ == "__main__":
    main()
