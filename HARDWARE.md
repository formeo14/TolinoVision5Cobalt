# Tolino Vision 5 hardware numbers

Read from a rooted reader (E70K00) on stock software 16.2.0 on 2026-12-26.
Serial numbers are left out. Anything not read directly from the reader is
marked **inferred** or **not measured**.

## Board

| Item | Value |
| --- | --- |
| Kernel | `3.0.35-gd4fd989-dirty` PREEMPT, gcc 4.7, 2024-01-22 |
| Machine | `Freescale i.MX 6SoloLite NTX Board`, silicon 1.3, one Cortex-A9 |
| Memory | 499 MB given to the kernel, 467 MB usable |
| Board name | `androidboot.hardware=E70K00`, added by the bootloader |
| Panel argument | `video=mxcepdcfb:E060SCM,bpp=16`, `fbmem=6M` |
| Device tree | none, so no `/proc/device-tree` |
| Missing kernel features | devtmpfs, namespaces, seccomp, FunctionFS, `getrandom` |
| Initramfs | gzip only |
| Watchdog | imx2-wdt, 60 s, cannot be stopped once `/dev/watchdog` is opened |

## Framebuffer (`/dev/fb0`)

| Item | Value |
| --- | --- |
| Driver | `mxc_epdc_fb`, EPDC version 21, device 29:0 |
| Visible size | 1264 x 1680 |
| Virtual size | 1280 x 5376 |
| Stride | 2560 bytes |
| Depth | 16 bits per pixel |
| Pan, rotate | 0,0 and 0, mode `U:1264x1680p-0` |
| Panel | `320_R345_AJ6101_ED070KH1U4_VB3300-GOA_TC`, VCOM -1800 mV |
| Waveforms (constant:panel) | DU 1:1, GC16 2:2, A2 4:6, GL16 5:3, REAGL 6:4, REAGLD 7:5 |

**Not measured:** memory length, colour bitfields and visual. RGB565 (red
11/5, green 5/6, blue 0/5, no alpha) is expected. `epdc_test --info` prints
all three. The virtual size needs 13,762,560 bytes, and Cobalt refuses the
panel if the driver reports less or another bitfield layout.

| Request | Number | Stock kernel |
| --- | --- | --- |
| `MXCFB_SEND_UPDATE`, 64 bytes | `0x4040462E` | handled |
| `MXCFB_SEND_UPDATE`, 68 bytes (Nickel, older i.MX) | `0x4044462E` | not handled |
| `MXCFB_SEND_UPDATE`, 72 bytes (Mark 7) | `0x4048462E` | not handled |
| Wait for update, 8-byte marker | `0xC008462F`, `0xC0084635` | handled |
| Wait for update, 32-bit marker | `0x4004462F` | not handled |

These come from disassembling the kernel. It also runs a partial GC16 as GL16,
so only a full GC16 clears ghosting.

## Touch (`/dev/input/event1`)

`cyttsp5_mt`, I²C 1-0024, `INPUT_PROP_DIRECT`, protocol A (no slot axis).

| Axis | Code | Range |
| --- | --- | --- |
| `ABS_MT_POSITION_X` | 0x35 | 0..1263 |
| `ABS_MT_POSITION_Y` | 0x36 | 0..1679 |
| `ABS_MT_PRESSURE` | 0x3a | 0..255 |
| `ABS_MT_TRACKING_ID` | 0x39 | 0..15 |
| `ABS_MT_TOUCH_MAJOR`, `MINOR` | 0x30, 0x31 | 0..255 |
| `ABS_MT_ORIENTATION` | 0x34 | -127..127 |
| `ABS_MT_TOOL_TYPE` | 0x37 | 0..1 |
| `ABS_MT_DISTANCE` | 0x3b | 0..255 |

Keys: 0x140, 0x145, 0x14a (`BTN_TOUCH`). The ranges match the portrait screen,
so axes that map straight to it are **inferred**. Cobalt checks that with its
two-dot calibration on the first start.

## Buttons (`/dev/input/event0`)

`gpio-keys`

| Code | Use |
| --- | --- |
| 191 (0xbf), 192 (0xc0) | page buttons |
| 116 (0x74) | power |
| 35 (0x23), 59 (0x3b) | cover sensor in Cobalt's numbering |
| 387 (0x183) | unknown |

Also `MSC_RAW` (3) and switches 0 and 2. **Not measured:** which page button
sends 191. The patch reads 191 as back and 192 as forward.

## Suspend and wake

Static checks against the decompressed stock 16.2.0 kernel, with offsets
from the start of the ARM Image. The config enables CONFIG_WAKELOCK,
CONFIG_USER_WAKELOCK, CONFIG_EARLYSUSPEND and CONFIG_FB_EARLYSUSPEND.

- At 0x09d580, state_store maps `mem` to 3 and `on` to 0. It calls
  request_suspend_state (0x09fb90) and returns the write length.
  The sleep request queues early_suspend, which runs the handlers, syncs
  and releases the main lock. The suspend worker (0x09f08c) checks for
  outstanding locks before pm_suspend. The wake request takes the main
  lock and queues late_resume. Other locks can still defer sleep.
- stop_drawing_early_suspend (0x09fff4) waits up to 100 ticks, one second.
  Reading wait_for_fb_wake (0x09feb0) acknowledges the stop and blocks
  until start_drawing_late_resume (0x09fe40) permits drawing. It cannot
  replace the Power and cover listeners that request `on`.
- mxc_epdc_fb_suspend (0x23c55c) flushes updates and can refuse suspend
  while the panel is powered. mxc_epdc_fb_resume (0x239f68) restores the
  panel hardware during device resume. cyttsp5_core_suspend (0x319344)
  tests wake eligibility before arming gesture wake. The ineligible path
  in cyttsp5_core_resume (0x319158) still reaches cyttsp5_core_wake.
- state_extended_store (0x09d174) sets gSleep_Mode_Suspend at 0xc07b67e8
  for a leading ASCII `1`. Every other first byte clears it. Stock
  libpowerex.so writes `1` and `0` in setPowerStateEx. The flag persists
  across device resume. Set it before releasing `ramtest` and clear it
  after reacquiring the lock, before requesting `on`. The CYTTSP5 sleep
  and wake paths (0x314d70 and 0x318fa8) use it to power down the device
  and restore its IRQ. SY7636 and the board GPIO code manage panel power.
- gpio_keys_suspend (0x2f8490) still arms KEY_POWER and can free page
  button IRQs. The separate TLE4913 Hall driver registers GPIO 119 for
  both edges with wake enabled on this board (0x2f9938, 0x2f9508).
  gpiofn_suspend (0x2f9778) leaves it armed. kx122_suspend (0x3252cc)
  normally arms IRQ 347 regardless of the wakeup or streaming settings.
  Extended suspend frees it and kx122_resume (0x3251f0) requests it again.
- ricoh_suspend_state_sync (0x05b3a4) copies the flag into slp_state.
  PCB 0x57 selects 3800 and 700 microamps (0x05b728). The hibernation
  branch of calc_soc_by_currentMethod (0x580214) uses the latter to
  estimate charge loss. Neither value measures standby current. The
  battery driver stops timers during suspend and queues work on resume.
  The Ricoh PMIC/RTC wake source stays enabled.

The Android composite gadget initializes the `gadget` lock at 0x01bd20.
`android_resume` calls `wake_lock` at 0x2e1dbc. Only `android_suspend`
(0x2e1dd0) turns that into a timeout of 50 ticks at 100 Hz. There is no
matching `wake_unlock`. On loss of VBUS, `try_wake_up_udc` dispatches
disconnect at 0x2db938 and can return before `fsl_udc_irq` handles bus
suspend at 0x2dbb3c. Neither `android_disconnect` (0x2ddcbc) nor the
enable attribute (0x2e8a04) releases the lock. The user wake lock table
is separate. This explains how unplugging can leave a permanent lock.
The observed 14,006 seconds of blocked sleep do not identify the IRQ order.

The local image builder checks the stock and decompressed image hashes,
then changes `android_resume` to use the same 500 ms timeout. The awake
`ramtest` lock covers longer transfers. Before requesting sleep the helper
stops MTP first because `adb_release` can remove the whole configuration.
`mtp_read` waits interruptibly at 0x2df864 while offline. The daemon uses
the supported 16 KiB request size and waits a second after failed sessions.

The same disconnect can leave the controller's saved USB state stale.
`try_wake_up_udc` tests OTGSC.BSV (0x800) at 0x2db890. On loss of VBUS
it clears the software VBUS flag, drops the pull-up, queues disconnect
work and returns zero. The IRQ handler exits at 0x2dba4c before it can
save state 8 (SUSPENDED) at 0x2dbb24. The worker sets the stopped bit
at 0x2db14c and enters PHY low power without resetting usb_state.
Neither disabling the Android configuration nor closing ADB unregisters
the driver. Enabling the configuration can call `fsl_vbus_session(1)`
at 0x2e8bf4 even with no cable, so the software flag alone is unreliable.

`fsl_udc_suspend` reads usb_state at UDC + 0x1a0 (0x2d8de8) and returns
-EBUSY for states 3 through 7 in device mode, before checking the suspend
counter at UDC + 0x170. This kernel requires an OTG transceiver and sets
the is_otg bit at 0x573304. The builder replaces two instructions at
0x2d8e14 to test BSV after the OTG role test and load the UDC through
the existing base in r4. A live session keeps the stock busy check.
With VBUS absent the driver continues through normal PM at 0x2d8e20.

The suspend notifier at 0x282938 reports an attempt number and elapsed
time. The suspend worker separately logs the return value from `pm_suspend`.

These paths establish driver behavior in the binary. Actual wake events,
panel quality, touch recovery and standby drain require hardware tests.

## Reading power

The interactive governor initializes a 20 ms timer, 85% high-speed threshold
and 80 ms minimum sample time at 0x01d730. Its high speed defaults to the
policy maximum. One 996 MHz reading during USB activity cannot establish
idle residency. Init selects ondemand with a 30 ms sample request and an
80% threshold, keeping both 396 and 996 MHz. Compare deltas in
`/sys/devices/system/cpu/cpu0/cpufreq/stats/time_in_state` over a reading
session to measure the split. The KX122 probe leaves the XYZ stream flag
clear and enables orientation interrupts. Init checks the input name and
only disables streaming if the flag is set.

## Boot status LED

The stock 16.2.0 kernel exposes `/sys/devices/platform/pmic_light.1/lit`.
Offsets here are bytes into the decompressed ARM kernel. The `lit_ctl`
handler at `0x284e80` takes one command per write. Its table at `0x5ad3a8`
maps `ch` to channel selection, `dc` to duty and `bp` to blink period.

The boot thread at `0x59e04` toggles the GPIO through `0x59c24`. The duty
handler at `0x5a090` clears the thread's run flag and sets its stop flag.
Channel 4 calls that same GPIO routine. Init writes `ch 4`, `dc 0` and
`bp 0` separately to stop blinking, release the LED and cancel the timer.
This sequence comes from offline inspection and awaits a hardware test.

## Front light

lm3630a at I²C 0-0036, all under `/sys/class/backlight/`.

| Control | `max_brightness` | Read as | Role |
| --- | --- | --- | --- |
| `lm3630a_led` | 100 | 15 | warmth in `color`, 0..`max_color` 10, read as 0; `brightness` cannot be written |
| `lm3630a_leda` | 255 | 140 | bank A |
| `lm3630a_ledb` | 255 | 0 | bank B |
| `mxc_msp430_fl.0` | 100 | 15 | brightness of both banks |

The kernel registers `lm3630a_led` without any backlight operations, so writing
its `brightness` or `bl_power` fails with `ENXIO` and `actual_brightness` is
empty. `mxc_msp430_fl.0` leads to the driver's own percentage function, which
sets both banks for the current `color`. Writing `color` applies the current
level again. The driver does not check it: a value over 10 makes it ignore later
brightness changes. This comes from disassembling the kernel.

**Inferred:** bank A is the warm one, which makes `color` 0 the warmest. The
mainline device tree puts the warm lamps on bank A, and only bank A was lit
while `color` was 0.

## Wi-Fi

RTL8189FS on SDIO. The probe's own list of module files came back **empty**.
The path below comes from the stock 16.2.0 update file, and a separate
`/proc/modules` listing shows `8189fs` loaded with interface `wlan0`.

| Item | Value |
| --- | --- |
| Module | `/system/wifi/8189fs.ko`, 1,717,777 bytes |
| Version | v4.3.24.10_24994.20171103 |
| Built for | `3.0.35-gd4fd989-dirty preempt mod_unload modversions ARMv7 p2v8`, the running kernel |
| SHA-256 | `706ff82f99e6fbe9799a10486cacaa81ecef9487f18a8acaa1a0fbd57589f416` |

The module makes two interfaces, `wlan0` and `p2p0`, and only speaks nl80211.
Its cleanup unregisters the SDIO and Android platform drivers. The platform
remove callback calls wifi_set_power(0, 0). The stock board callback routes
this to ntx_wifi_power_ctrl, which clears the Wi-Fi bit and calls
wifi_card_disable when the shared power mask reaches zero. This drives
set_wifi_3v3(0) and disables the SDIO pins. Extended suspend also bypasses
the SDHCI host's skip path. It does not force the shared rail off.

The stock module's integer defaults for `rtw_power_mgnt`, `rtw_ips_mode`,
`rtw_smart_ps` and `rtw_low_power` are 2, 1, 2 and 0. The firmware command
builder at .text+0x959c0 accepts both power modes 1 and 2. The helper uses
mode 1 with IPS 1 and smart PS 2. Mode 1 is a different beacon policy.
An improvement over mode 2 has not been measured.

## USB gadget and storage

`/sys/class/android_usb/android0`, vendor 1f85: product 6052 is
`mass_storage,adb`, product 6054 is `rndis` with device class 224.

eMMC `8GTF4R`, 7.28 GiB: p1 boot, p2 recovery, p4 user storage (VFAT),
p5 `/system`, p6 `/cache`, p7 `/data`, p8 `/device`, p9 `/misc`, p10 `/share`.
p4 is 179:4, starts at sector 3286966 and has 11950150 sectors of 512 bytes.

The stock `adbd` needs Android's property area. Without `/dev/__properties__` it
crashes on the first property it reads, while the kernel still shows the USB
device, so a computer lists it as `offline`. This comes from disassembling it.

## Boot image

Android header version 0, page 2048, name `ntx_6sl`, kernel 0x80808000,
ramdisk 0x81800000, tags 0x80800100. The stock 16.2.0 image has SHA-256
`980bd508c7c3171d91b3f77d5f8706f0ff86651fa4d04721a57537c78a4eef1f`.
