# Cobalt on the Tolino Vision 5

Builds [Cobalt](https://github.com/BandarLabs/Cobalt) 0.3.92 (commit `bfc6adc`) for
the Tolino Vision 5 (E70K00) with the 3.0.35 kernel from stock firmware. Choose a temporary
RAM test or a small permanent boot image with a separate system archive.
Both default to Launcher, Settings, Books, Panels and App Store.

The first image started from RAM on a reader: display, touch, battery, Settings,
Terminal, Tic-Tac-Toe and Books worked. The front light, `adb`, Wi-Fi and
storage parts were written after that and **have not run on a reader yet**. The
hardware numbers are in [HARDWARE.md](HARDWARE.md), with everything unmeasured
marked.

## What the build produces

| Artifact | What it is |
| --- | --- |
| `vision5-ramtest-initramfs.cpio.gz` | BusyBox, `epdc_test`, Cobalt, MTP, Wi-Fi tools and a USB rescue shell |
| `vision5-boot-initramfs.cpio.gz` | BusyBox and startup files for permanent boot |
| `vision5-system-payload.tar.gz` | Cobalt, the five default apps, MTP, Wi-Fi tools and CA certificates |
| `cobalt-vision5-armv7.tar.gz` | `kobod`, the launcher and all built-in apps, static ARMv7 |
| `epdc_test` | static display, touch and key test |
| `kobo-doctor` | standalone Cobalt diagnostics for ARMv7 |
| `mtp_daemon` | static MTP responder, also in the payload and the RAM test image |
| `mxcfb_shim.so` | `LD_PRELOAD` library that translates Nickel's display requests |
| `wpa_supplicant`, `wpa_cli` | static, for WPA2 with a password and open networks |
| `busybox`, `make-ram-image.py`, `mkcpio.py`, `SHA256SUMS` | for the steps below |

GitHub Actions and GitLab CI both run `scripts/build-all.sh --install-deps`,
which also works on any x86_64 Ubuntu 24.04. All sources are pinned in
[versions.env](versions.env). A second CI job runs the patched crates' tests
and does not hold back the artifacts.

Every push to `main` also replaces the files of the
[`latest` prerelease](https://github.com/formeo14/TolinoVision5Cobalt/releases/tag/latest),
so each has a fixed address:
`https://github.com/formeo14/TolinoVision5Cobalt/releases/download/latest/<file>`.
It leaves out some files that `SHA256SUMS` lists, so check a download with
`sha256sum --check --ignore-missing SHA256SUMS`.

## Trying it from RAM

You need a backup, a charged battery and the stock 16.2.0 boot image. The
kernel, `adbd` and the Wi-Fi module belong to Rakuten, so they are added on your
own computer:

```sh
python3 make-ram-image.py --stock stock-boot.img \
    --initramfs vision5-ramtest-initramfs.cpio.gz \
    --adbd-from rooted-boot.img --wifi-module 8189fs.ko \
    --output vision5-ramtest.img
fastboot boot vision5-ramtest.img
```

- Use `fastboot boot` only, never `fastboot flash`. If the bootloader rejects
  the image, stop there.
- `make-ram-image.py` refuses any stock image but the known 16.2.0 one unless
  you pass `--allow-unknown-stock`. It also refuses a damaged initramfs, one
  with a block device in it and images over 128 MiB.
- **Use the updated image builder for either boot mode.** It limits the
  16.2.0 kernel's USB resume wake lock to 500 ms and prevents stale USB
  state from blocking suspend after unplugging. Replacing the system archive
  alone leaves the kernel unchanged. The stock input file and any unknown
  kernel stay unchanged.
- `--wifi-module` takes `/system/wifi/8189fs.ko` from the stock 16.2.0 system.
  Without it there is no Wi-Fi. Never publish an image that contains it.
- `--adbd-from` takes a boot image whose `adbd` keeps root. Without it the
  reader appears as a USB network adapter and offers `telnet 192.168.7.2`.
  That shell has no password, so an image with `--wifi-module` never starts it
  and has a rescue shell only with `--adbd-from`.
  With `adbd`, Windows may ask for the ADB driver again, because the empty
  storage drive of the stock system is gone.
- By default the image creates no device node for the internal storage or raw
  memory and mounts no storage, so settings and Wi-Fi passwords are gone after a
  restart. The rescue shell is root, so it could still do both.
- It restarts into the stock system after 60 awake minutes. `touch /tmp/stay` in the
  shell cancels that. A frozen kernel cannot restart itself, and whether
  holding the power button then helps is **not measured**.

### Keeping settings and books

`--enable-storage` is off unless you pass it. The image then mounts the book
partition `/dev/mmcblk0p4` at `/mnt/onboard`, read and write. That is the drive
a computer shows over USB, so back up your books first.

With `adbd` and the stock MTP driver, USB reconnects as `mtp,adb` once storage
is ready. Windows Explorer can then browse **Tolino Vision 5** and copy, rename
or delete files while Cobalt keeps the partition mounted. Only connect trusted
computers. MTP hides `.adds`, but the root rescue shell can still access it.
Reconnect to pick up changes made locally since the MTP session opened.
USB transfers still need verification on the reader.

- It is the only partition that gets a device node. The boot, recovery, system
  and data partitions stay out of reach of everything the image starts.
- It is only mounted when its number, start and size are the ones in
  [HARDWARE.md](HARDWARE.md). Otherwise Cobalt runs from RAM as before.
- Cobalt saves in `.adds/cobalt` on it. The programs still come from the image.
  To go back, delete that folder.
- Wi-Fi passwords are saved there as **plain text** in `wpa_supplicant.conf`.
- `poweroff` and `reboot` first stop everything that uses the partition and
  unmount it or make it read-only. If neither works they give up and say so in
  `/tmp/ramtest.log`, because a forced restart could lose files.

### Wi-Fi

Networks are chosen in Cobalt's settings. WPA3 is not supported, because it
needs OpenSSL. BusyBox `wget` does not check certificates; Cobalt itself does.
Logs are in `/tmp/wifi.log`.

### What to look at

It first runs `epdc_test --display`: a black frame, a large square top left, a
small one top right, a bar at the bottom and 16 greys. If that works, Cobalt
starts, asks for two calibration taps and then for consent. Logs are in `/tmp`.

Please note down these results, because the port still guesses at them:

```sh
cat /tmp/info.txt        # memory length, bitfields, visual
epdc_test --events 30    # press each page button, tap each corner
```

## Permanent boot

This mode is untested on hardware. Keep a verified backup of the original
boot partition and your books off the reader. Confirm that you can reach the
bootloader independently of Cobalt before replacing the boot image.

Use the small initramfs and the matching payload from the same build. The
image builder requires a root-capable `adbd` for USB rescue and refuses a
padded image larger than the 6,258,688 bytes available on `mmcblk0p1`.

```sh
python3 make-ram-image.py --permanent --stock stock-boot.img \
    --initramfs vision5-boot-initramfs.cpio.gz \
    --adbd-from rooted-boot.img --output vision5-boot.img
```

Place `vision5-system-payload.tar.gz` and the stock 16.2.0 `8189fs.ko` in
`.adds/cobalt/` on the book partition. Verify the archive against
`SHA256SUMS`. Anyone who can replace these files can run code as root on
the next boot. The USB rescue shell also grants root access.

Test the image from RAM first with `fastboot boot vision5-boot.img`. It starts
USB rescue, checks the book partition geometry and unpacks the archive into
`/tmp/sys` on a 192 MiB tmpfs. The programs run from there. Settings, books
and plain-text Wi-Fi credentials persist on the book partition. There is no
display test, ten-second delay or timed restart. If mounting or unpacking
fails, check `/tmp/ramtest.log` over USB, repair the files and reboot.

For permanent use, only the boot partition needs replacing with
`vision5-boot.img`. To restore the stock boot partition, use
`fastboot flash boot original-boot-backup.img` with your verified backup.
Restoring boot leaves the files on the book partition in place. Preserve
any existing data in `.adds/cobalt/` before removing the added files.

## The patch

[patches/cobalt-vision5.patch](patches/cobalt-vision5.patch) adds to Cobalt:

- detection through `/proc/cmdline` and `/proc/cpuinfo` when there is no device
  tree. `COBALT_DEVICE=vision5` replaces the command line check, but the
  processor still has to match.
- the 64-byte display update and RGB565 drawing.
- a sandbox that works on Linux 3.0.35: no `no_new_privs`, no
  `PTRACE_O_EXITKILL` and no `getrandom`.
- page buttons 191 and 192, brightness through `mxc_msp430_fl.0` and warmth
  through `lm3630a_led/color`.
- a single radio where the Wi-Fi driver shows two interfaces.
- `COBALT_STANDALONE=1` for running without Nickel. Without it, Cobalt takes
  over from Nickel and hands back exactly as before. Cobalt does not update
  itself in this mode, because its releases are built for the Kobo software.

The profile stays "provisional" in Cobalt's terms, so it asks before it runs.
The standalone launcher omits the exit to Nickel and the Audio tile. Books
also hides Audio on its Reading and Library screens.

### Quick light and Power

Tap the right third of the status bar, by the battery. On a book or comic
page that hides the bar, tap the same strip along the top edge. A button the
app shows there keeps its tap. Tap or drag a slider to set brightness or
warmth, use minus and plus for fine steps, or the switch to turn the light
off and back on at its last level. Tap the **Back** arrow or anywhere outside
the panel to resume. Settings also accepts rapid taps and sends the latest
requested level once the previous write finishes.

A short Power press turns off the light and shows the sleep screen at once;
apps save behind it. A second press restores the previous brightness and app.
Hold Power for 1.5 seconds to open **Sleep**, **Restart** and **Power off**.
Tap outside the menu to return to the app. Restart and Power off save app
state, switch the light off and refresh the whole screen to blank white
before unmounting the book partition. Holding for 8 to 10 seconds still
triggers the hardware reset, which saves nothing.

Brightness and warmth are kept in `.adds/cobalt/state/vision5-light.txt` and
set again at the next start.

Both boot images request suspend-to-RAM after the apps save and the panel
finishes refreshing. Closing a sleep cover also requests sleep. A missed
save deadline cancels sleep. Finish USB transfers first. The helper closes
MTP and ADB, disables USB, stops Wi-Fi, syncs storage, disables touch wake
where supported and selects Netronix extended suspend before releasing
the RAM test wake lock. Press Power or open the cover to resume. USB
services restart and Wi-Fi reconnects in the background. If the sleep helper
fails or times out, the reader requests wake and repaints the application.

With a working RTC alarm, the reader powers off after 48 hours asleep.
Power or cover wake before the deadline cancels the alarm. To change the
delay, set `VISION5_SLEEP_POWEROFF_SECS` in the environment of `kobod`.
The default is `172800` seconds and `0` disables the alarm.

The RAM test restart timer pauses in suspend. After an unplugged sleep, check
`/tmp/ramtest.log` for a new `suspend: finish` number, a duration close to
the sleep interval and `exit suspend, ret = 0`. An unchanged number can mean
a blocked request. Look for `slp_state(1)` in the new attempt. The fuel
gauge may also log `Hibernate(S/W) hiber_current(700)` when it estimates
charge loss. The 700 microamp figure is a software estimate.

The log lists active locks just before the request and on wake. The reader
deliberately holds `ramtest` at both sampling points. See `/tmp/wifi.log`
for radio startup.
Suspend, wake and battery life still need verification on the reader.

### Comics in Panels

Put CBZ files directly on the book partition, for example in
`Books/Manga/Series`. Open Panels or return to it to refresh the list.
Panels reads the original archives through the read-only library service.
Hidden folders including `.adds` are skipped. Imported and Komga titles stay
on the same shelf. Reading positions live in Panels' state and follow the
file path, so moving a comic starts a new position. The reader supports
archives up to 32 MiB.

## The shim

For a Kobo userspace on the stock kernel:

```sh
LD_PRELOAD=/path/to/mxcfb_shim.so nickel
```

It turns the 68-byte update into the 64-byte one and the 32-bit wait into the
8-byte one. It does not depend on a particular glibc version.

## Licence

The patch is a change to Cobalt, so everything here is under Cobalt's licence,
the [GNU AGPL v3](LICENSE). BusyBox (GPL v2), musl (MIT), wpa_supplicant (BSD)
and libnl (LGPL v2.1) are built from the unmodified sources in `versions.env`.
