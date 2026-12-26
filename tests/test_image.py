"""Checks the archive and boot image tools against a made-up stock image."""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import pathlib
import stat
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import mkcpio  # noqa: E402

spec = importlib.util.spec_from_file_location("ram_image", SCRIPTS / "make-ram-image.py")
ram = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ram)

KERNEL = b"kernel" * 1000


def regular(path, data, mode=0o755):
    return (path, stat.S_IFREG | mode, data, (0, 0))


def stock_image(ramdisk, name=b"ntx_6sl"):
    fields = [b"ANDROID!", len(KERNEL), 0x80808000, len(ramdisk), 0x81800000, 0, 0x81700000,
              0x80800100, 2048, 0, 0, name, b"init=/init",
              ram.image_id(KERNEL, ramdisk), b""]
    return ram.pad(ram.HEADER.pack(*fields), 2048) + ram.pad(KERNEL, 2048) + ram.pad(ramdisk, 2048)


class ImageTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = pathlib.Path(self.directory.name)
        self.stock = self.write("stock.img", stock_image(mkcpio.pack([regular("init", b"stock")])))
        self.initramfs = self.write("test.cpio.gz", mkcpio.pack([regular("init", b"test")]))

    def write(self, name, data):
        path = self.path / name
        path.write_bytes(data)
        return path

    def build(self, *arguments):
        return ram.build(*arguments, allow_unknown_stock=True)

    def assert_refused(self, reason, *arguments):
        with self.assertRaises(SystemExit) as refusal:
            self.build(*arguments)
        self.assertIn(reason, str(refusal.exception))

    def assert_initramfs_refused(self, reason, data):
        self.assert_refused(reason, self.stock, self.write("bad.cpio.gz", data))

    def test_only_the_ramdisk_and_its_header_fields_change(self):
        image = self.write("out.img", self.build(self.stock, self.initramfs))
        fields, kernel, ramdisk = ram.read_image(image)
        before = ram.read_image(self.stock)[0]
        self.assertEqual(kernel, KERNEL)
        self.assertEqual(ramdisk, self.initramfs.read_bytes())
        changed = [i for i, pair in enumerate(zip(before, fields)) if pair[0] != pair[1]]
        self.assertEqual(changed, [3, 13])

    def test_adbd_follows_the_archive_on_a_word_boundary(self):
        image = self.write("out.img", self.build(self.stock, self.initramfs, b"daemon"))
        ramdisk = ram.read_image(image)[2]
        first = len(ram.pad(self.initramfs.read_bytes(), 4))
        self.assertEqual(ram.extract(ramdisk[:first], "init"), b"test")
        self.assertEqual(ram.extract(ramdisk[first:], "sbin/adbd"), b"daemon")

    def test_other_boards_and_damaged_images_are_refused(self):
        other = self.write("other.img", stock_image(b"\x1f\x8b", b"ntx_6sll"))
        damaged = bytearray(self.stock.read_bytes())
        damaged[2048] ^= 1
        for path, reason in ((other, "ntx_6sl board"),
                             (self.write("damaged.img", damaged), "its own checksum"),
                             (self.initramfs, "not an Android boot image")):
            self.assert_refused(reason, path, self.initramfs)

    def test_an_unknown_stock_image_is_refused(self):
        with self.assertRaises(SystemExit) as refusal:
            ram.build(self.stock, self.initramfs)
        self.assertIn("--allow-unknown-stock", str(refusal.exception))
        digest = hashlib.sha256(self.stock.read_bytes()).hexdigest()
        with mock.patch.object(ram, "STOCK_16_2_0", digest):
            self.assertTrue(ram.build(self.stock, self.initramfs))

    def test_the_command_writes_nothing_when_it_refuses(self):
        output = self.path / "out.img"
        command = ["make-ram-image.py", "--stock", str(self.stock),
                   "--initramfs", str(self.initramfs), "--output", str(output)]
        with mock.patch.object(sys, "argv", command):
            with self.assertRaises(SystemExit) as refusal:
                ram.main()
        self.assertNotIn(refusal.exception.code, (None, 0))
        self.assertFalse(output.exists())
        with mock.patch.object(sys, "argv", command + ["--allow-unknown-stock"]):
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                ram.main()
        self.assertTrue(output.exists())
        self.assertIn("NOT the known 16.2.0 image", printed.getvalue())

    def test_a_broken_initramfs_is_refused(self):
        good = self.initramfs.read_bytes()
        archive = gzip.decompress(good)
        damaged = bytearray(good)
        damaged[-8] ^= 1
        for data in (b"", b"\x1f\x8b", good[:-9], bytes(damaged), good + b"junk", archive,
                     gzip.compress(b""), gzip.compress(b"junk"), gzip.compress(archive[:120]),
                     gzip.compress(archive[: archive.index(b"070701", 1)]),
                     gzip.compress(archive.replace(b"070701", b"070702", 1)),
                     gzip.compress(archive + b"junk")):
            self.assert_initramfs_refused("not a complete gzip newc archive", data)

    def test_init_must_be_an_executable_file(self):
        script = regular("init", b"#!/bin/busybox sh\n")
        link = ("init", stat.S_IFLNK | 0o777, b"bin/busybox", (0, 0))
        bindir = ("bin", stat.S_IFDIR | 0o755, b"", (0, 0))
        for entries in ([regular("sbin/init", b"test")], [regular("init", b"test", 0o644)],
                        [regular("init", b"")], [link],
                        [regular("missing/../init", b"test")],
                        [regular("init", b"test"), regular("init", b"test", 0o644)]):
            self.assert_initramfs_refused("no executable /init", mkcpio.pack(entries))
        for entries in ([script], [script, regular("bin/busybox", b"test")]):
            self.assert_initramfs_refused("/bin/busybox", mkcpio.pack(entries))
        initramfs = self.write("script.cpio.gz",
                               mkcpio.pack([script, bindir, regular("bin/busybox", b"test")]))
        self.assertTrue(self.build(self.stock, initramfs))

    def test_block_devices_are_refused_in_every_archive(self):
        block = ("dev/mmcblk0", stat.S_IFBLK | 0o600, b"", (179, 0))
        character = ("dev/null", stat.S_IFCHR | 0o666, b"", (1, 3))
        init = regular("init", b"test")
        hidden = mkcpio.pack([init]) + mkcpio.pack([block])
        joined = gzip.compress(gzip.decompress(mkcpio.pack([init])) +
                               gzip.decompress(mkcpio.pack([block])))
        for data in (mkcpio.pack([init, block]), hidden, joined):
            self.assert_initramfs_refused("block device dev/mmcblk0", data)
        initramfs = self.write("null.cpio.gz", mkcpio.pack([init, character]))
        self.assertTrue(self.build(self.stock, initramfs))

    def test_oversized_images_are_refused(self):
        size = len(self.build(self.stock, self.initramfs))
        for limit, reason in (("DOWNLOAD_LIMIT", "bootloader"), ("RAM_LIMIT", "download buffer")):
            with mock.patch.object(ram, limit, size):
                self.assertEqual(len(self.build(self.stock, self.initramfs)), size)
            with mock.patch.object(ram, limit, size - 1):
                self.assert_refused(reason, self.stock, self.initramfs)
        with mock.patch.object(ram, "UNPACKED_LIMIT", 100):
            self.assert_refused("unpacks to more than", self.stock, self.initramfs)

    def test_archives_hold_device_nodes_and_links(self):
        listing = ["dir /dev 0755", "nod /dev/null 0666 1 3", "slink /bin/sh busybox"]
        archive = gzip.decompress(mkcpio.pack([mkcpio.parse(line) for line in listing]))
        self.assertEqual(len(archive) % 512, 0)
        self.assertIn(b"%08X" % (stat.S_IFCHR | 0o666), archive)
        self.assertIn(b"%08X%08X" % (1, 3), archive)
        self.assertIn(b"bin/sh\0", archive)
        self.assertIn(b"busybox", archive)
        self.assertEqual(mkcpio.pack([]), mkcpio.pack([]))


if __name__ == "__main__":
    unittest.main()
