"""Checks the archive and boot image tools against a made-up stock image."""
import gzip
import importlib.util
import pathlib
import stat
import sys
import tempfile
import unittest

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

    def test_only_the_ramdisk_and_its_header_fields_change(self):
        image = self.write("out.img", ram.build(self.stock, self.initramfs))
        fields, kernel, ramdisk = ram.read_image(image)
        before = ram.read_image(self.stock)[0]
        self.assertEqual(kernel, KERNEL)
        self.assertEqual(ramdisk, self.initramfs.read_bytes())
        changed = [i for i, pair in enumerate(zip(before, fields)) if pair[0] != pair[1]]
        self.assertEqual(changed, [3, 13])

    def test_adbd_follows_the_archive_on_a_word_boundary(self):
        image = self.write("out.img", ram.build(self.stock, self.initramfs, b"daemon"))
        ramdisk = ram.read_image(image)[2]
        first = len(ram.pad(self.initramfs.read_bytes(), 4))
        self.assertEqual(ram.extract(ramdisk[:first], "init"), b"test")
        self.assertEqual(ram.extract(ramdisk[first:], "sbin/adbd"), b"daemon")

    def test_other_boards_and_damaged_images_are_refused(self):
        other = self.write("other.img", stock_image(b"\x1f\x8b", b"ntx_6sll"))
        damaged = bytearray(self.stock.read_bytes())
        damaged[2048] ^= 1
        for path in (other, self.write("damaged.img", damaged), self.initramfs):
            with self.assertRaises(SystemExit):
                ram.build(path, self.initramfs)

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
