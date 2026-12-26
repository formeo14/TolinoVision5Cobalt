# Cobalt on the Tolino Vision 5

Builds [Cobalt](https://github.com/BandarLabs/Cobalt) (commit `0f54a59`) for
the Tolino Vision 5 (E70K00) with its stock 3.0.35 kernel, and packs it into a
RAM image that runs without changing the reader.

**Nothing here has run on a reader yet.** The hardware numbers are in
[HARDWARE.md](HARDWARE.md), with everything unmeasured marked.

## What the build produces

| Artifact | What it is |
| --- | --- |
| `vision5-ramtest-initramfs.cpio.gz` | BusyBox, `epdc_test`, Cobalt and a USB rescue shell |
| `cobalt-vision5-armv7.tar.gz` | `kobod`, the launcher and all built-in apps, static ARMv7 |
| `epdc_test` | static display, touch and key test |
| `mxcfb_shim.so` | `LD_PRELOAD` library that translates Nickel's display requests |
| `busybox`, `make-ram-image.py`, `mkcpio.py`, `SHA256SUMS` | for the steps below |

GitHub Actions and GitLab CI both run `scripts/build-all.sh --install-deps`,
which also works on any x86_64 Ubuntu 24.04. All sources are pinned in
[versions.env](versions.env). A second CI job runs the patched crates' tests
and does not hold back the artifacts.

## Trying it from RAM

You need a backup, a charged battery and the stock 16.2.0 boot image. The
kernel and `adbd` belong to Rakuten, so they are added on your own computer:

```sh
python3 make-ram-image.py --stock stock-boot.img \
    --initramfs vision5-ramtest-initramfs.cpio.gz \
    --adbd-from rooted-boot.img --output vision5-ramtest.img
fastboot boot vision5-ramtest.img
```

- Use `fastboot boot` only, never `fastboot flash`. If the bootloader rejects
  the image, stop there.
- `make-ram-image.py` refuses any stock image but the known 16.2.0 one unless
  you pass `--allow-unknown-stock`. It also refuses a damaged initramfs, one
  with a block device in it and images over 128 MiB.
- `--adbd-from` takes a boot image whose `adbd` keeps root. Without it the
  reader appears as a USB network adapter and offers `telnet 192.168.7.2`.
  That shell has no password, but it only listens on the USB cable.
  With `adbd`, Windows may ask for the ADB driver again, because the empty
  storage drive of the stock system is gone.
- The image creates no device node for the internal storage or raw memory and
  mounts no storage. The rescue shell is root, so it could still do both.
- It restarts into the stock system after 60 minutes. `touch /tmp/stay` in the
  shell cancels that. A frozen kernel cannot restart itself, and whether
  holding the power button then helps is **not measured**.

It first runs `epdc_test --display`: a black frame, a large square top left, a
small one top right, a bar at the bottom and 16 greys. If that works, Cobalt
starts, asks for two calibration taps and then for consent. Logs are in `/tmp`.

Please note down these results, because the port still guesses at them:

```sh
cat /tmp/info.txt        # memory length, bitfields, visual
epdc_test --events 30    # press each page button, tap each corner
```

## The patch

[patches/cobalt-vision5.patch](patches/cobalt-vision5.patch) adds to Cobalt:

- detection through `/proc/cmdline` and `/proc/cpuinfo` when there is no device
  tree. `COBALT_DEVICE=vision5` replaces the command line check, but the
  processor still has to match.
- the 64-byte display update and RGB565 drawing.
- a sandbox that works on Linux 3.0.35: no `no_new_privs`, no
  `PTRACE_O_EXITKILL` and no `getrandom`.
- page buttons 191 and 192, and warmth through the `lm3630a_led` control.
- `COBALT_STANDALONE=1` for running without Nickel. Without it, Cobalt takes
  over from Nickel and hands back exactly as before.

The profile stays "provisional" in Cobalt's terms, so it asks before it runs.
Wi-Fi and standby are not set up in the RAM image.

## The shim

For a Kobo userspace on the stock kernel:

```sh
LD_PRELOAD=/path/to/mxcfb_shim.so nickel
```

It turns the 68-byte update into the 64-byte one and the 32-bit wait into the
8-byte one. It does not depend on a particular glibc version.

## Licence

The patch is a change to Cobalt, so everything here is under Cobalt's licence,
the [GNU AGPL v3](LICENSE). BusyBox (GPL v2) and musl (MIT) are built from the
unmodified sources in `versions.env`.
