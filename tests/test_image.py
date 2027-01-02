"""Checks the archive and boot image tools against a made-up stock image."""
import contextlib
import gzip
import hashlib
import importlib.util
import io
import os
import pathlib
import re
import shutil
import stat
import struct
import subprocess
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
MODULE = (b"\x7fELF\x01\x01\x01".ljust(16, b"\0") + b"\x01\0\x28\0" +
          b"vermagic=3.0.35-gd4fd989-dirty preempt mod_unload ARMv7 \0")


def regular(path, data, mode=0o755):
    return (path, stat.S_IFREG | mode, data, (0, 0))


def stock_image(ramdisk, name=b"ntx_6sl", kernel=KERNEL):
    fields = [b"ANDROID!", len(kernel), 0x80808000, len(ramdisk), 0x81800000, 0, 0x81700000,
              0x80800100, 2048, 0, 0, name, b"init=/init",
              ram.image_id(kernel, ramdisk), b""]
    return ram.pad(ram.HEADER.pack(*fields), 2048) + ram.pad(kernel, 2048) + ram.pad(ramdisk, 2048)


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

    def build(self, *arguments, **options):
        return ram.build(*arguments, allow_unknown_stock=True, **options)

    def added(self, *arguments, **options):
        """Path to (mode, data) of what `build` puts behind the archive."""
        image = self.build(self.stock, self.initramfs, *arguments, **options)
        ramdisk = ram.read_image(self.write("out.img", image))[2]
        first = len(ram.pad(self.initramfs.read_bytes(), 4))
        self.assertEqual(ram.extract(ramdisk[:first], "init"), b"test")
        return {name: (mode, data) for name, mode, data in ram.unpack(ramdisk[first:], "out.img")}

    def assert_refused(self, reason, *arguments):
        with self.assertRaises(SystemExit) as refusal:
            self.build(*arguments)
        self.assertIn(reason, str(refusal.exception))

    def assert_initramfs_refused(self, reason, data):
        self.assert_refused(reason, self.stock, self.write("bad.cpio.gz", data))

    def test_unknown_kernel_stays_unchanged(self):
        image = self.write("out.img", self.build(self.stock, self.initramfs))
        fields, kernel, ramdisk = ram.read_image(image)
        before = ram.read_image(self.stock)[0]
        self.assertEqual(kernel, KERNEL)
        self.assertEqual(ramdisk, self.initramfs.read_bytes())
        changed = [i for i, pair in enumerate(zip(before, fields)) if pair[0] != pair[1]]
        self.assertEqual(changed, [3, 13])

    def test_adbd_follows_the_archive_with_an_empty_property_area(self):
        added = self.added(b"daemon")
        self.assertEqual(set(added), {"sbin/adbd", "dev/__properties__"})
        self.assertEqual(added["sbin/adbd"], (stat.S_IFREG | 0o750, b"daemon"))
        mode, area = added["dev/__properties__"]
        self.assertEqual(mode, stat.S_IFREG | 0o444)
        self.assertEqual(struct.unpack_from("<4I", area), (0, 0, 0x504F5250, 0xFC6ED0AB))
        self.assertEqual(len(area), 4096)
        self.assertFalse(any(area[16:]))

    def test_the_wifi_module_follows_the_archive_in_its_own_directory(self):
        added = self.added(wifi_module=MODULE)
        self.assertEqual(list(added), ["lib", "lib/modules", "lib/modules/8189fs.ko"])
        self.assertTrue(stat.S_ISDIR(added["lib"][0]) and stat.S_ISDIR(added["lib/modules"][0]))
        self.assertEqual(added["lib/modules/8189fs.ko"], (stat.S_IFREG | 0o644, MODULE))

    def test_a_module_for_another_kernel_is_refused(self):
        for module in (b"", b"junk", MODULE.replace(b"3.0.35-gd4fd989-dirty", b"3.0.35"),
                       MODULE.replace(b"\x28\0", b"\x3e\0", 1)):
            with self.assertRaises(SystemExit) as refusal:
                self.build(self.stock, self.initramfs, wifi_module=module)
            self.assertIn("Wi-Fi module", str(refusal.exception))

    def test_storage_is_only_marked_on_request(self):
        self.assertEqual(list(self.added(storage=True)), ["etc", "etc/mount-onboard"])
        for options in ({}, {"adbd": b"daemon"}, {"wifi_module": MODULE}):
            image = self.build(self.stock, self.initramfs, **options)
            ramdisk = ram.read_image(self.write("plain.img", image))[2]
            names = [name for name, _, _ in ram.unpack(ramdisk, "plain.img")]
            self.assertNotIn("etc/mount-onboard", names)

    def test_an_initramfs_that_already_mounts_storage_is_refused(self):
        etc = ("etc", stat.S_IFDIR | 0o755, b"", (0, 0))
        for marker in (regular("etc/mount-onboard", b""),
                       ("etc/mount-onboard", stat.S_IFDIR | 0o755, b"", (0, 0)),
                       ("etc/mount-onboard", stat.S_IFLNK | 0o777, b"/init", (0, 0)),
                       ("etc/mount-onboard", stat.S_IFIFO | 0o644, b"", (0, 0)),
                       regular("./etc//mount-onboard", b""),
                       regular("etc/../etc/mount-onboard", b"")):
            marked = mkcpio.pack([regular("init", b"test"), etc, marker])
            self.assert_initramfs_refused("--enable-storage", marked)
        linked = [regular("init", b"test"), ("other", stat.S_IFDIR | 0o755, b"", (0, 0)),
                  ("etc", stat.S_IFLNK | 0o777, b"other", (0, 0)),
                  regular("other/mount-onboard", b"")]
        self.assert_initramfs_refused("--enable-storage", mkcpio.pack(linked))
        hidden = mkcpio.pack([regular("init", b"test"), etc, regular("etc/mount-onboard\0x", b"")])
        self.assert_initramfs_refused("null byte", hidden)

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
            managed = self.write("managed.cpio.gz", mkcpio.pack([
                regular("init", b"test"), ("sbin", stat.S_IFDIR | 0o755, b"", (0, 0)),
                regular("sbin/sleep-control", b"helper")]))
            patched = b"patched".ljust(len(KERNEL), b"\0")
            with mock.patch.object(ram, "fix_usb_sleep", return_value=patched) as fix:
                with contextlib.redirect_stdout(io.StringIO()):
                    out = self.write("out.img", ram.build(self.stock, managed))
                fix.assert_called_once_with(KERNEL)
                self.assertEqual(ram.read_image(out)[1], patched)

    def test_usb_fixes_preserve_zimage_layout_and_busy_range(self):
        guard = 0x2D8E14
        stock = bytes.fromhex("010c13e3 74319f15 04309315 f1ffff1a")
        start = 0x2E1DB0
        code = bytes.fromhex("10402de90040a0e10c009fe576f4f6eb0400a0e11040bde8adebffea98ec7ec0")
        image = (bytes(guard-4) + stock).ljust(start, b"\0") + code + b"tail"
        prefix, suffix = bytes(0x4874), b"relocations"
        kernel = prefix + gzip.compress(image, compresslevel=1) + suffix
        with self.assertRaisesRegex(SystemExit, "unexpected decompressed"):
            ram.fix_usb_sleep(kernel)
        with mock.patch.object(ram, "IMAGE_16_2_0", hashlib.sha256(image).hexdigest()):
            fixed = ram.fix_usb_sleep(kernel)
        self.assertEqual(len(fixed), len(kernel))
        self.assertTrue(fixed.startswith(prefix) and fixed.endswith(suffix))
        patched = gzip.decompress(fixed[len(prefix):-len(suffix)])
        # TST ID, TSTNE BSV, LDRNE UDC, BNE to the stock busy check.
        self.assertEqual(patched[:guard], image[:guard])
        self.assertEqual(struct.unpack_from("<4I", patched, guard-4),
                         (0xE3130C01, 0x13130B02, 0x15943004, 0x1AFFFFF1))
        self.assertEqual(patched[guard+8:start], image[guard+8:start])
        self.assertEqual(patched[start+24:], image[start+24:])
        push, timeout, load, call, nop, pop = struct.unpack_from("<6I", patched, start)
        self.assertEqual((push, timeout, load, nop, pop),
                         (0xE92D4001, 0xE3A01032, 0xE59F000C, 0xE1A00000, 0xE8BD4001))
        self.assertEqual(call >> 24, 0xEB)
        self.assertEqual(start + 12 + 8 + 4 * ((call & 0xFFFFFF) - 0x1000000), 0x9EF94)

    def test_fixed_size_gzip_handles_every_padding_remainder(self):
        stream = gzip.compress(KERNEL, compresslevel=9, mtime=0)
        for n in range(30, 35):
            result = ram.fit_gzip(KERNEL, len(stream) + n)
            self.assertEqual(len(result), len(stream) + n)
            self.assertEqual(gzip.decompress(result), KERNEL)
        with self.assertRaisesRegex(SystemExit, "cannot fit"):
            ram.fit_gzip(KERNEL, len(stream) - 1)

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
        self.assertIn("storage: not mounted", printed.getvalue())
        module = self.write("8189fs.ko", MODULE)
        with mock.patch.object(sys, "argv", command + [
                "--allow-unknown-stock", "--wifi-module", str(module), "--enable-storage"]):
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                ram.main()
        self.assertIn("storage: /dev/mmcblk0p4", printed.getvalue())
        self.assertIn("rescue access: NONE", printed.getvalue())
        ramdisk = ram.read_image(output)[2]
        self.assertEqual(ram.extract(ramdisk, "lib/modules/8189fs.ko"), MODULE)
        self.assertEqual(ram.extract(ramdisk, "etc/mount-onboard"), b"")

    def test_permanent_image_has_usb_rescue_and_only_the_permanent_marker(self):
        rooted = self.write("rooted.img", stock_image(mkcpio.pack([regular("sbin/adbd", b"daemon")])))
        output = self.path / "boot.img"
        command = ["make-ram-image.py", "--permanent", "--stock", str(self.stock),
                   "--initramfs", str(self.initramfs), "--output", str(output),
                   "--allow-unknown-stock", "--adbd-from", str(rooted)]
        with mock.patch.object(sys, "argv", command), contextlib.redirect_stdout(io.StringIO()):
            ram.main()
        disk = ram.read_image(output)[2]
        self.assertEqual(ram.extract(disk, "etc/permanent-boot"), b"")
        self.assertEqual(ram.extract(disk, "sbin/adbd"), b"daemon")
        self.assertEqual(ram.extract(disk, "dev/__properties__"), ram.PROPERTIES)
        names = {name for name, _, _ in ram.unpack(disk, output)}
        self.assertNotIn("etc/mount-onboard", names)
        self.assertNotIn("lib/modules/8189fs.ko", names)

    def test_permanent_checks_final_padded_size_and_leaves_ram_limit_alone(self):
        limit = 6_258_688
        self.assertEqual(ram.P1_LIMIT, limit)
        options = dict(permanent=True, adbd=b"daemon")
        size = len(self.build(self.stock, self.initramfs, **options))
        # One more kernel byte will consume a whole extra page in the final image.
        kernel = ram.pad(KERNEL, 2048) + bytes(limit - size)
        exact = self.write("exact.img", stock_image(b"stock", kernel=kernel))
        self.assertEqual(len(self.build(exact, self.initramfs, **options)), limit)
        large = self.write("large.img", stock_image(b"stock", kernel=kernel + b"x"))
        with self.assertRaisesRegex(SystemExit, "mmcblk0p1 holds only 6258688"):
            self.build(large, self.initramfs, **options)
        self.assertGreater(len(self.build(large, self.initramfs, adbd=b"daemon")), limit)

    def test_permanent_requires_adbd_and_external_wifi_module(self):
        with self.assertRaisesRegex(SystemExit, "--adbd-from"):
            self.build(self.stock, self.initramfs, permanent=True)
        with self.assertRaisesRegex(SystemExit, "--wifi-module"):
            self.build(self.stock, self.initramfs, adbd=b"daemon", permanent=True, wifi_module=MODULE)

    def test_permanent_marker_cannot_be_smuggled_into_a_ram_test(self):
        for marker in ("etc/permanent-boot", "./etc//permanent-boot", "other/permanent-boot"):
            self.assert_initramfs_refused("--permanent", self.initramfs.read_bytes() +
                                          mkcpio.pack([regular(marker, b"")]))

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


@unittest.skipUnless(shutil.which("dash"), "requires dash")
class DhcpEventTest(unittest.TestCase):
    def test_only_one_clock_sync_and_only_success_writes_the_rtc(self):
        helper = (SCRIPTS.parent / "initramfs/dhcp-event").read_text()
        helper = helper.replace("/tmp/ntp-sync", "./ntp-sync").replace("/etc/resolv.conf", "./dns")
        stubs = """
PATH=./no-commands
mkdir() { command -p mkdir "$@"; }
rmdir() { command -p rmdir "$@"; }
interface=wlan0 ip=192.0.2.1 router= dns=192.0.2.2
ifconfig() { :; }
timeout() { echo "$*" >>calls; [ ! -e failed ]; }
hwclock() { echo "hwclock $*" >>calls; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            (root / "helper").write_bytes((stubs + helper + "\nwait\n").encode())

            def run(action):
                subprocess.run(["dash", "helper", action], cwd=root, timeout=10, check=True)

            lock = root / "ntp-sync"
            lock.mkdir()
            run("renew")
            self.assertFalse((root / "calls").exists())
            lock.rmdir()
            (root / "failed").touch()
            run("bound")
            self.assertFalse(lock.exists())
            (root / "failed").unlink()
            run("renew")
            self.assertFalse(lock.exists())
            attempt = "15 ntpd -q -n -p pool.ntp.org"
            self.assertEqual((root / "calls").read_text().splitlines(), [attempt, attempt, "hwclock -w"])


@unittest.skipUnless(shutil.which("dash"), "requires dash")
class SleepControlTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = pathlib.Path(directory.name)
        for name in ("tmp", "etc", "lib/modules", "sys/class/net/wlan0", "sys/class/net/wlan1",
                     "sys/module", "sys/power", "mnt/onboard/.adds/cobalt"):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        self.touch = self.root / "sys/bus/i2c/devices/1-0024/power/wakeup"
        self.touch.parent.mkdir(parents=True)
        self.touch.write_bytes(b"enabled\n")
        self.power = self.root / "sys/power"
        self.extended = self.power / "state-extended"
        self.extended.write_bytes(b"0\n")
        self.enable = self.root / "sys/class/android_usb/android0/enable"
        self.enable.parent.mkdir(parents=True)
        rtc = self.root / "sys/class/rtc/rtc0"
        rtc.mkdir(parents=True)
        self.epoch = rtc / "since_epoch"
        self.alarm = rtc / "wakealarm"
        # Run the real state machine against a private tree. No system
        # commands on PATH, only the file utilities and stubs below.
        helper = (SCRIPTS.parent / "initramfs/sleep-control").read_text()
        init = (SCRIPTS.parent / "initramfs/init").read_text()
        power = init[init.index("reading_power() {"):init.index("start_cobalt() {")]
        helper = power + helper.replace("case $1 in", "case $1 in\nreading) reading_power ;;")
        helper = helper.replace("export PATH=/sbin:/bin", "PATH=./no-commands")
        helper = re.sub(r"(?<![a-z])/(sys|etc|mnt|tmp|lib|sbin|proc)/", r"./\1/", helper)
        stubs = """
mkdir() { command -p mkdir "$@"; }
rmdir() { command -p rmdir "$@"; }
rm() { command -p rm "$@"; }
cat() {
    # Simulate the kernel thawing the sleep helper after the alarm.
    if [ "$1" = ./sys/class/rtc/rtc0/since_epoch ] && [ -f resume-time ] &&
        [ -f sys/power/state ] && [ "$(command -p cat sys/power/state)" = mem ]; then
        command -p cat resume-time >"$1"
    fi
    command -p cat "$@"
}
grep() { command -p grep "$@"; }
tail() { command -p tail "$@"; }
dmesg() { cat dmesg; }
usleep() { :; }
record() { echo "$*" >>calls; }
timeout() { shift 3; if [ "$1" = cat ]; then record "$@"; fi; "$@"; }
pidof() { [ -e "busy-$1" ]; }
killall() { record killall "$@"; }
sync() { record sync; }
insmod() { record insmod "$@"; mkdir sys/module/8189fs; }
rmmod() { record rmmod "$@"; rmdir sys/module/8189fs; }
ifconfig() { record ifconfig "$@"; }
ip() { record ip "$@"; }
wpa_cli() { record wpa_cli "$@"; }
wpa_supplicant() { record wpa_supplicant "$@"; }
"""
        (self.root / "helper").write_bytes((stubs + helper + '\nstatus=$?\nwait\nexit "$status"\n').encode())

    def control(self, action, expected=0, delay=None):
        env = os.environ.copy()
        env.pop("VISION5_SLEEP_POWEROFF_SECS", None)
        if delay is not None:
            env["VISION5_SLEEP_POWEROFF_SECS"] = str(delay)
        proc = subprocess.run(["dash", "helper", action], cwd=self.root, timeout=10, env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, expected, proc.stderr)

    def prepare_rtc(self):
        self.enable.write_bytes(b"1\n")
        (self.root / "lib/modules/8189fs.ko").write_bytes(b"driver")
        self.epoch.write_bytes(b"1800000000\n")
        self.alarm.write_bytes(b"123\n")

    def test_early_wake_cancels_the_two_day_alarm(self):
        self.prepare_rtc()
        self.control("sleep")
        self.assertEqual(self.alarm.read_text(), "1800172800\n")
        self.epoch.write_bytes(b"1800172794\n")
        self.control("wake")
        self.assertEqual(self.alarm.read_text(), "0\n")
        self.assertEqual(self.enable.read_text(), "1\n")
        self.assertIn("insmod", (self.root / "calls").read_text())
        self.assertFalse((self.root / "tmp/sleeping").exists())

    def assert_rtc_shutdown(self):
        self.assertEqual(self.alarm.read_text(), "0\n")
        self.assertEqual(self.extended.read_text(), "0\n")
        self.assertEqual((self.power / "wake_lock").read_text(), "ramtest\n")
        self.assertEqual((self.power / "state").read_text(), "on\n")
        self.assertEqual(self.enable.read_text(), "0\n")
        self.assertNotIn("insmod", (self.root / "calls").read_text())
        self.assertTrue((self.root / "tmp/sleeping").exists())
        self.assertIn("RTC auto-power-off", (self.root / "tmp/ramtest.log").read_text())

    def test_alarm_wake_keeps_usb_services_and_wifi_stopped(self):
        self.prepare_rtc()
        self.control("sleep")
        self.epoch.write_bytes(b"1800172795\n")
        self.control("wake", expected=42)
        self.assert_rtc_shutdown()

    def test_alarm_fires_before_sleep_helper_returns(self):
        self.prepare_rtc()
        (self.root / "resume-time").write_bytes(b"1800000060\n")
        self.control("sleep", expected=42, delay=60)
        self.assert_rtc_shutdown()

    def test_disabled_timer_leaves_the_rtc_alone(self):
        self.prepare_rtc()
        self.control("sleep", delay=0)
        self.assertEqual(self.alarm.read_text(), "123\n")
        self.epoch.write_bytes(b"1800172800\n")
        self.control("wake", delay=0)
        self.assertEqual(self.alarm.read_text(), "123\n")
        self.assertEqual(self.enable.read_text(), "1\n")

    def test_rtc_read_failure_cancels_poweroff_but_clears_the_alarm(self):
        self.prepare_rtc()
        self.control("sleep")
        self.epoch.write_bytes(b"unavailable\n")
        self.control("wake")
        self.assertEqual(self.alarm.read_text(), "0\n")
        self.assertEqual(self.enable.read_text(), "1\n")

    def test_failed_alarm_write_never_claims_a_wake(self):
        self.prepare_rtc()
        self.alarm.unlink()
        self.alarm.mkdir()
        self.control("sleep")
        self.epoch.write_bytes(b"1800172800\n")
        self.control("wake")
        self.assertEqual(self.enable.read_text(), "1\n")

    def test_sleep_wake_and_repeated_wake(self):
        for module in ("lib/modules/8189fs.ko", "mnt/onboard/.adds/cobalt/8189fs.ko"):
            with self.subTest(module=module):
                if module.startswith("mnt/"):
                    (self.root / "etc/permanent-boot").touch()
                (self.root / module).write_bytes(b"driver")
                (self.root / "sys/module/8189fs").mkdir(exist_ok=True)
                calls = self.root / "calls"
                calls.write_bytes(b"")
                self.control("sleep")
                self.assertEqual(self.extended.read_text(), "1\n")
                self.assertEqual((self.power / "state").read_text(), "mem\n")
                self.assertEqual((self.power / "wake_unlock").read_text(), "ramtest\n")
                self.assertEqual(self.touch.read_text(), "disabled\n")
                self.assertEqual(calls.read_text().splitlines(), [
                    "wpa_cli -i wlan0 disconnect", "killall wpa_cli wpa_supplicant udhcpc",
                    "ifconfig wlan0 down", "rmmod 8189fs", "sync"])
                self.control("wake")
                self.assertEqual(self.extended.read_text(), "0\n")
                self.control("wake")
                self.assertEqual((self.power / "wake_lock").read_text(), "ramtest\n")
                self.assertEqual((self.power / "state").read_text(), "on\n")
                self.assertEqual(self.touch.read_text(), "enabled\n")
                log = calls.read_text()
                self.assertIn(f"insmod ./{module} ifname=wlan0 if2name=p2p0 "
                              "rtw_power_mgnt=1 rtw_ips_mode=1 rtw_smart_ps=2", log)
                self.assertIn("ip link set wlan1 name p2p0", log)
                self.assertEqual(log.count("wpa_supplicant -B"), 1)
                self.assertIn("wpa_cli -B -i wlan0 -a ./sbin/wifi-event", log)
                self.assertFalse((self.root / "tmp/wifi-starting").exists())

    def test_kx122_wake_is_restored_only_if_enabled(self):
        wake = self.root / "sys/bus/i2c/devices/0-001e/power/wakeup"
        wake.parent.mkdir(parents=True)
        for initial in ("enabled", "disabled"):
            wake.write_bytes(f"{initial}\n".encode())
            self.control("sleep")
            self.assertEqual(wake.read_text(), "disabled\n")
            self.control("wake")
            self.assertEqual(wake.read_text(), f"{initial}\n")
            self.assertFalse((self.root / "tmp/restore-kx122-wake").exists())

    def test_reading_power_checks_governor_and_sensor_identity(self):
        cpu = self.root / "sys/devices/system/cpu"
        policy = cpu / "cpu0/cpufreq"
        tuning = cpu / "cpufreq/ondemand"
        sensor = self.root / "sys/class/input/event2/device"
        for directory in (policy, tuning, sensor):
            directory.mkdir(parents=True)
        governor = policy / "scaling_governor"
        available = policy / "scaling_available_governors"
        governor.write_bytes(b"interactive\n")
        available.write_bytes(b"interactive performance\n")
        (sensor / "name").write_bytes(b"other\n")
        (sensor / "enable").write_bytes(b"1\n")
        self.control("reading")
        self.assertEqual(governor.read_text(), "interactive\n")
        self.assertEqual((sensor / "enable").read_text(), "1\n")
        available.write_bytes(b"conservative ondemand interactive\n")
        (sensor / "name").write_bytes(b"kionix_accel\n")
        self.control("reading")
        self.assertEqual(governor.read_text(), "ondemand\n")
        self.assertEqual((tuning / "sampling_rate").read_text(), "30000\n")
        self.assertEqual((tuning / "up_threshold").read_text(), "80\n")
        self.assertEqual((sensor / "enable").read_text(), "0\n")

    def test_usb_stops_before_sync_and_restores_on_wake(self):
        self.enable.write_bytes(b"1\n")
        self.control("sleep")
        self.assertEqual(self.enable.read_text(), "0\n")
        self.assertEqual((self.root / "calls").read_text().splitlines(),
                         ["killall mtp_daemon", "killall adbd", "sync"])
        self.control("wake")
        self.assertEqual(self.enable.read_text(), "1\n")
        self.assertFalse((self.root / "tmp/restore-usb").exists())
        self.enable.write_bytes(b"0\n")
        self.control("sleep")
        self.control("wake")
        self.assertEqual(self.enable.read_text(), "0\n")

    def test_busy_mtp_cancels_sleep_before_adb_unbind(self):
        self.enable.write_bytes(b"1\n")
        (self.root / "busy-mtp_daemon").touch()
        self.control("sleep", expected=1)
        self.assertEqual((self.root / "calls").read_text().splitlines(), ["killall mtp_daemon"])
        self.assertEqual(self.enable.read_text(), "1\n")
        self.assertFalse((self.power / "wake_unlock").exists())
        self.assertFalse((self.root / "tmp/sleeping").exists())
        # kobod also runs wake after a failed or timed-out sleep. An
        # already rolled-back request must be safe to wake and try again.
        self.control("wake")
        (self.root / "busy-mtp_daemon").unlink()
        self.control("sleep")
        self.assertEqual((self.power / "state").read_text(), "mem\n")
        self.control("wake")
        self.assertEqual(self.enable.read_text(), "1\n")

    def test_wake_log_distinguishes_attempts_and_active_locks(self):
        (self.root / "proc").mkdir()
        (self.root / "proc/wakelocks").write_bytes(
            b'name count expire_count wake_count active_since total_time\n'
            b'"gadget" 3 2 0 14000000000000 14000000000001\n"other" 1 1 0 0 2\n')
        dmesg = self.root / "dmesg"
        dmesg.write_bytes(b"suspend: finish 4 suspend after:0.020 seconds...\n")
        self.control("sleep")
        dmesg.write_bytes(b"PMU: ricoh61x_battery_suspend : fl_current(0), slp_state(1), "
                          b"sus_current(3800), hiber_current(700)\n"
                          b"PMU: calc_soc_by_currentMethod Hibernate(S/W) hiber_current(700), cc_delta(-1)\n"
                          b"PMU : calc_soc_by_currentMethod : slp_state is 1, soc is 9300\n"
                          b"suspend: finish 5 suspend after:3600.123 seconds...\n"
                          b"suspend: exit suspend, ret = 0 (UTC)\n")
        self.control("wake")
        log = (self.root / "tmp/ramtest.log").read_text()
        self.assertIn("finish 4 suspend", log)
        self.assertIn("slp_state(1), sus_current(3800), hiber_current(700)", log)
        self.assertIn("Hibernate(S/W) hiber_current(700)", log)
        self.assertIn("finish 5 suspend after:3600.123", log)
        self.assertIn("ret = 0", log)
        self.assertIn('wake: "gadget" active for 14000000000000 ns', log)
        self.assertNotIn('"other"', log)

    def test_sleep_preserves_disabled_touch_and_uses_fb_handshake(self):
        self.touch.write_bytes(b"disabled")
        for name in ("wait_for_fb_sleep", "wait_for_fb_wake"):
            (self.power / name).touch()
        self.control("sleep")
        self.control("wake")
        self.assertEqual(self.touch.read_bytes(), b"disabled")
        self.assertEqual((self.root / "calls").read_text().splitlines(), [
            "sync", "cat ./sys/power/wait_for_fb_sleep ./sys/power/wait_for_fb_wake",
            "cat ./sys/power/wait_for_fb_wake"])

    def test_failed_extended_mode_keeps_lock_and_restores_devices(self):
        self.extended.unlink()
        self.extended.mkdir()
        self.control("sleep", expected=1)
        self.assertFalse((self.power / "wake_unlock").exists())
        self.assertEqual((self.power / "state").read_text(), "on\n")
        self.assertEqual(self.touch.read_text(), "enabled\n")
        self.assertFalse((self.root / "tmp/sleeping").exists())
        self.assertIn("could not set state-extended", (self.root / "tmp/ramtest.log").read_text())

    def test_failed_unlock_rolls_back_without_a_radio(self):
        self.enable.write_bytes(b"1\n")
        self.epoch.write_bytes(b"1800000000\n")
        self.alarm.write_bytes(b"123\n")
        (self.power / "wake_unlock").mkdir()
        self.control("sleep", expected=1)
        self.assertEqual(self.alarm.read_text(), "0\n")
        self.assertEqual(self.extended.read_text(), "0\n")
        self.assertEqual((self.power / "state").read_text(), "on\n")
        self.assertEqual((self.power / "wake_lock").read_text(), "ramtest\n")
        self.assertEqual(self.touch.read_text(), "enabled\n")
        self.assertFalse((self.root / "tmp/sleeping").exists())
        self.assertEqual(self.enable.read_text(), "1\n")


class ScriptTest(unittest.TestCase):
    def test_standalone_failed_sleep_leaves_rest_after_rollback(self):
        patch = (SCRIPTS.parent / "patches/cobalt-vision5.patch").read_text(encoding="utf-8")
        rest = patch.split('match sleep_control("sleep") {', 1)[1].split("} else if !picture_up", 1)[0]
        failed = rest.split("SleepControl::Failed => {", 1)[1]
        self.assertIn('if sleep_control("wake") == SleepControl::PowerOff {', failed)
        self.assertLess(failed.index("return Rested::PowerOff;"),
                        failed.index("return Rested::Woke(Duration::ZERO);"))

    def test_only_the_book_partition_ever_gets_a_block_device(self):
        nodes = []
        for path in (SCRIPTS.parent / "initramfs").iterdir():
            script = path.read_text()
            nodes += re.findall(r"mknod .* b [^;\n]*", script)
            self.assertFalse(set(re.findall(r"mmcblk\w*", script)) - {"mmcblk0p4"}, path)
        self.assertEqual(nodes, ["mknod -m 600 /dev/mmcblk0p4 b 179 4"])
        init = (SCRIPTS.parent / "initramfs" / "init").read_text()
        self.assertIn("storage() {\n\tif ! $permanent; then\n\t\t[ -f /etc/mount-onboard ] && "
                      "[ ! -L /etc/mount-onboard ] || return 0\n", init)

    def test_nothing_is_switched_off_before_the_book_partition_is_offline(self):
        initramfs = SCRIPTS.parent / "initramfs"
        power = (initramfs / "power").read_text()
        steps = [power.index(step) for step in (
            "\n: >/tmp/stopping\n", "\nstop_writers\n", "\tumount $ONBOARD/.adds/cobalt/bin ",
            "\tumount $ONBOARD ", "\t\texit 1\n", "\nexec /bin/busybox ")]
        self.assertEqual(steps, sorted(steps))
        init = (initramfs / "init").read_text()
        self.assertLess(init.index("while writable; do"), init.index("echo b >/proc/sysrq-trigger"))

    def test_telnet_never_starts_in_an_image_with_wifi(self):
        rescue = (SCRIPTS.parent / "initramfs" / "init").read_text().split("\nrescue() {\n")[1]
        guard = rescue.index("if $permanent || [ -e /lib/modules/8189fs.ko ]; then")
        self.assertLess(guard, rescue.index("telnetd -l"))
        self.assertIn("\t\treturn\n", rescue[guard:rescue.index("telnetd -l")])

    def test_everything_released_is_uploaded_and_has_a_checksum(self):
        root = SCRIPTS.parent
        workflow = (root / ".github" / "workflows" / "build.yml").read_text()
        artifact, release = workflow.split("- name: Publish the rolling release\n")
        guard = "if: github.event_name == 'push' && github.ref == 'refs/heads/main'\n"
        self.assertTrue(release.lstrip().startswith(guard))
        files = re.findall(r"^ +out/(\S+)$", release, re.MULTILINE)
        self.assertEqual(set(files), {
            "SHA256SUMS", "epdc_test", "kobo-doctor", "make-ram-image.py", "mkcpio.py", "mtp_daemon",
            "mxcfb_shim.so", "vision5-boot-initramfs.cpio.gz",
            "vision5-ramtest-initramfs.cpio.gz", "vision5-system-payload.tar.gz"})
        sums = (root / "scripts" / "build-all.sh").read_text().split("\nstep_sums() {\n")[1]
        for file in files:
            self.assertIn(f" out/{file}\n", artifact)
            self.assertIn(file, sums)

    def test_the_patch_brings_every_module_it_declares(self):
        patch = (SCRIPTS.parent / "patches" / "cobalt-vision5.patch").read_text(encoding="utf-8")
        for part in patch.split("diff --git ")[1:]:
            source = pathlib.PurePosixPath(re.match(r"a/(\S+)", part)[1])
            # Rust resolves children of device.rs inside device/, while
            # crate roots and mod.rs look beside the declaring file.
            root = source.name in {"lib.rs", "main.rs", "mod.rs"}
            folder = source.parent if root else source.with_suffix("")
            for module in re.findall(r"^\+(?:pub )?mod (\w+);", part, re.MULTILINE):
                self.assertIn(f"\n+++ b/{folder}/{module}.rs\n", patch)


if __name__ == "__main__":
    unittest.main()
