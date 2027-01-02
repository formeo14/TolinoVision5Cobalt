#!/usr/bin/env python3
"""Combine the stock kernel with a RAM test or permanent boot initramfs.

Runs on the owner's computer, because the stock boot image, its adbd and the
Wi-Fi module are Rakuten's and cannot be published. Apply the USB sleep fixes
only on the verified 16.2.0 kernel. Nothing here talks to a device.
"""
import argparse
import gzip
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
IMAGE_16_2_0 = "810f4ba29bd2b7fa133f6a1c933ce54244d4d778d48f1d2565c3c912767d5191"
# Kernel, ramdisk and tag addresses of the ntx_6sl boot images.
ADDRESSES = (0x80808000, 0x81800000, 0x80800100)
# U-Boot's own `downloadsize`. It downloads to 0x8a000000 and copies the ramdisk
# to 0x81800000, so 128 MiB is what stays clear of the download.
DOWNLOAD_LIMIT = 0x16000000
RAM_LIMIT = 128 << 20
# Exact capacity of the Vision 5 boot partition, including all page padding.
P1_LIMIT = 12224 * 512
# The reader has 467 MB, and the unpacked files stay in it.
UNPACKED_LIMIT = 256 << 20
# What the stock 16.2.0 kernel reports, and so all a module may be built for.
VERMAGIC = b"vermagic=3.0.35-gd4fd989-dirty "
# Only these locally added markers authorize mounting the book partition.
STORAGE_MARKER = "etc/mount-onboard"
PERMANENT_MARKER = "etc/permanent-boot"
# Android's empty property area: bytes used, serial, magic and version. adbd
# reads its properties from here and crashes on the first one without it.
PROPERTIES = struct.pack("<4I", 0, 0, 0x504F5250, 0xFC6ED0AB).ljust(4096, b"\0")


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
        # The kernel would end the name there.
        if "\0" in name:
            raise ValueError(f"the name at offset {at} has a null byte in it")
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
    """Require a working /init and report whether this image manages sleep."""
    files = {}
    dirs = {"/"}
    for name, mode, data in unpack(ramdisk, source):
        if stat.S_ISBLK(mode):
            sys.exit(f"{source} contains the block device {name}")
        raw_parts = [p for p in name.split("/") if p and p != "."]
        # Of any type and in any folder, because /etc could be a link to it.
        if raw_parts and raw_parts[-1] in (posixpath.basename(STORAGE_MARKER),
                                           posixpath.basename(PERMANENT_MARKER)):
            sys.exit(f"{source} already mounts storage; use --enable-storage or --permanent instead")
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
    return bool(executable("/sbin/sleep-control"))


def check_stock(path, allow_unknown):
    known = hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest() == STOCK_16_2_0
    if not known and not allow_unknown:
        sys.exit(f"{path} is not the known 16.2.0 image; --allow-unknown-stock uses it anyway")
    return known


def fit_gzip(data, size):
    """Keep the zImage inflater, its pointers and the final ISIZE in place."""
    stream = gzip.compress(data, compresslevel=9, mtime=0)
    # Insert empty non-final DEFLATE blocks after the fixed gzip header.
    # A stored block takes five bytes. A fixed-Huffman end marker followed
    # by a stored block takes six, including alignment to the next byte.
    blocks, longer = divmod(size - len(stream), 5)
    if blocks < longer or stream[3]:
        sys.exit("cannot fit the USB sleep fix into the stock zImage")
    padding = b"\x02\0\0\0\xff\xff" * longer + b"\0\0\0\xff\xff" * (blocks - longer)
    result = stream[:10] + padding + stream[10:]
    if len(result) != size or gzip.decompress(result) != data:
        sys.exit("USB sleep fix failed verification")
    return result


def fix_usb_sleep(kernel):
    start = 0x4874
    member = zlib.decompressobj(31)
    image = bytearray(member.decompress(kernel[start:]))
    if not member.eof or hashlib.sha256(image).hexdigest() != IMAGE_16_2_0:
        sys.exit("unexpected decompressed 16.2.0 kernel")
    # fsl_udc_probe requires OTG. Disconnect can leave usb_state at
    # ADDRESS, so test OTGSC.BSV after ID before trusting that state.
    # Reuse r4 (still 0xc07ee930) instead of loading the same base into
    # r3. The stock bne now requires both ID and a valid session.
    struct.pack_into("<2I", image, 0x2D8E14,
                     0x13130B02,  # tstne r3, #0x800
                     0x15943004)  # ldrne r3, [r4, #4]  (UDC)
    # android_disconnect never releases android_resume's permanent lock.
    # Use android_suspend's 50-jiffy timeout on resume too. While awake,
    # /init already holds ramtest for the entire session.
    # ARM android_resume. Preserve the gadget argument on the stack in
    # place of r4. Keep the literal and tail branch to composite_resume.
    struct.pack_into("<6I", image, 0x2E1DB0,
                     0xE92D4001,  # push {r0, lr}
                     0xE3A01032,  # mov r1, #50
                     0xE59F000C,  # ldr r0, [pc, #12]  (gadget lock)
                     0xEBF6F474,  # bl wake_lock_timeout at 0x9ef94
                     0xE1A00000,  # nop
                     0xE8BD4001)  # pop {r0, lr}
    size = len(kernel) - start - len(member.unused_data)
    return kernel[:start] + fit_gzip(image, size) + member.unused_data


def check_size(size):
    for limit, reason in (
        (DOWNLOAD_LIMIT, "the bootloader accepts"),
        (RAM_LIMIT, "fits below its download buffer"),
    ):
        if size > limit:
            sys.exit(f"the image has {size} bytes, more than the {limit} {reason}")


def check_module(module):
    # An ELF file for a 32-bit little endian ARM.
    if module[:6] != b"\x7fELF\x01\x01" or module[18:20] != b"\x28\0" or VERMAGIC not in module:
        sys.exit("the Wi-Fi module was not built for the stock 16.2.0 kernel")


def additions(adbd, wifi_module, storage, permanent=False):
    """What stays out of the published initramfs, as mkcpio entries."""
    def directory(path):
        return path, stat.S_IFDIR | 0o755, b"", (0, 0)

    def file(path, mode, data):
        return path, stat.S_IFREG | mode, data, (0, 0)

    entries = []
    if adbd:
        entries += [file("sbin/adbd", 0o750, adbd), file("dev/__properties__", 0o444, PROPERTIES)]
    if wifi_module is not None:
        check_module(wifi_module)
        entries += [directory("lib"), directory("lib/modules"),
                    file("lib/modules/8189fs.ko", 0o644, wifi_module)]
    if permanent or storage:
        marker = PERMANENT_MARKER if permanent else STORAGE_MARKER
        entries += [directory("etc"), file(marker, 0o644, b"")]
    return entries


def build(stock, initramfs, adbd=None, allow_unknown_stock=False, wifi_module=None,
          storage=False, permanent=False):
    if permanent and not adbd:
        sys.exit("--permanent requires --adbd-from for USB rescue")
    if permanent and wifi_module is not None:
        sys.exit("with --permanent put 8189fs.ko beside the payload instead of using --wifi-module")
    known = check_stock(stock, allow_unknown_stock)
    fields, kernel, _ = read_image(stock)
    page = fields[8]
    ramdisk = pathlib.Path(initramfs).read_bytes()
    manages_sleep = check_initramfs(ramdisk, initramfs)
    if known and manages_sleep:
        kernel = fix_usb_sleep(kernel)
        print("USB resume lock: limited to 500 ms")
        print("USB suspend: require a valid VBUS session for the UDC busy check")
    added = additions(adbd, wifi_module, storage, permanent)
    if added:
        # The kernel unpacks archives placed one after the other.
        ramdisk = pad(ramdisk, 4) + mkcpio.pack(added)
    fields[3] = len(ramdisk)
    fields[13] = image_id(kernel, ramdisk)
    image = pad(HEADER.pack(*fields), page) + pad(kernel, page) + pad(ramdisk, page)
    if permanent and len(image) > P1_LIMIT:
        sys.exit(f"image has {len(image)} bytes, mmcblk0p1 holds only {P1_LIMIT}")
    check_size(len(image))
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--stock", required=True, help="stock 16.2.0 boot image")
    parser.add_argument("--initramfs", required=True,
                        help="vision5-ramtest-initramfs.cpio.gz or vision5-boot-initramfs.cpio.gz")
    parser.add_argument("--permanent", action="store_true",
                        help="require USB adb, load from the book partition and enforce the boot size limit")
    parser.add_argument("--adbd-from", help="boot image whose adbd keeps root; USB then offers adb")
    parser.add_argument("--wifi-module", help="8189fs.ko of the stock 16.2.0 system")
    parser.add_argument("--enable-storage", action="store_true",
                        help="mount the book partition and keep Cobalt's settings on it")
    parser.add_argument("--allow-unknown-stock", action="store_true",
                        help="accept a stock image other than the known 16.2.0 one")
    parser.add_argument("--output", required=True)
    options = parser.parse_args()

    known = check_stock(options.stock, options.allow_unknown_stock)
    adbd = None
    if options.adbd_from:
        adbd = extract(read_image(options.adbd_from)[2], "sbin/adbd")
    module = pathlib.Path(options.wifi_module).read_bytes() if options.wifi_module else None
    image = build(options.stock, options.initramfs, adbd, options.allow_unknown_stock,
                  module, options.enable_storage, options.permanent)
    pathlib.Path(options.output).write_bytes(image)
    print(f"stock image: {'the known 16.2.0 image' if known else 'NOT the known 16.2.0 image'}")
    rescue = "telnet over USB network (192.168.7.2)"
    if adbd:
        rescue = "adb"
    elif module:
        # telnet has no password, so /init keeps it off an image with Wi-Fi.
        rescue = "NONE, an image with Wi-Fi needs --adbd-from for it"
    print(f"rescue access: {rescue}")
    if options.permanent:
        print("storage: /dev/mmcblk0p4, read and write")
        print("system and Wi-Fi: .adds/cobalt/vision5-system-payload.tar.gz and .adds/cobalt/8189fs.ko")
        print(f"mmcblk0p1: {P1_LIMIT - len(image)} bytes spare")
    else:
        print(f"Wi-Fi: {'8189fs.ko' if module else 'no module, so off'}")
        print(f"storage: {'/dev/mmcblk0p4, read and write' if options.enable_storage else 'not mounted'}")
    print(f"{options.output}: {len(image)} bytes, sha256 {hashlib.sha256(image).hexdigest()}")
    if not options.permanent:
        print("start it from RAM only: fastboot boot " + options.output)


if __name__ == "__main__":
    main()
