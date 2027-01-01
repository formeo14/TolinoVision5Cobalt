#!/usr/bin/env bash
# Builds every artifact for the Tolino Vision 5 on an x86_64 Ubuntu machine.
#
#   scripts/build-all.sh [--install-deps] [STEP...]
#
# Steps, in order: musl tests epdc mtp shim busybox wifi cobalt initramfs sums
# WORK_DIR and OUT_DIR default to build/ and out/ in this repository.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
WORK=${WORK_DIR:-$ROOT/build}
OUT=${OUT_DIR:-$ROOT/out}
# shellcheck source=../versions.env
source "$ROOT/versions.env"

CROSS=arm-linux-gnueabihf-
MUSL=$WORK/musl
CC=$MUSL/bin/musl-gcc
COBALT=$WORK/cobalt
JOBS=$(nproc)

# INITRAMFS_APPS can customize a RAM test without changing the permanent system.
system_apps=(launcher settings books panels store)
read -ra image_apps <<<"${INITRAMFS_APPS:-${system_apps[*]}}"
apps=(launcher audiobook terminal todo brief chat gutenbird gallery tictactoe
	magnet hn rss settings books panels sidekick store)

say() { printf '\n== %s\n' "$*"; }
die() {
	echo "error: $*" >&2
	exit 1
}

install_deps() {
	local sudo=
	[ "$(id -u)" -eq 0 ] || sudo=sudo
	$sudo apt-get -o Acquire::Retries=3 update
	$sudo apt-get -o Acquire::Retries=3 install --yes --no-install-recommends \
		binutils-arm-linux-gnueabihf bison build-essential bzip2 ca-certificates curl flex \
		gcc-arm-linux-gnueabihf git libc6-dev-armhf-cross \
		linux-libc-dev-armhf-cross python3 qemu-user
}

download() { # file sha256 url...
	local file=$1 sum=$2 url
	shift 2
	if [ ! -f "$file" ]; then
		for url in "$@"; do
			curl -fsSL --retry 3 --connect-timeout 20 -o "$file.part" "$url" && break
			rm -f "$file.part"
		done
		[ -f "$file.part" ] || die "could not download $(basename "$file")"
		mv "$file.part" "$file"
	fi
	echo "$sum  $file" | sha256sum --check --quiet || die "$(basename "$file") has the wrong checksum"
}

# Ubuntu's armhf glibc refuses to start on Linux 3.0 and brings time64 symbols
# with it, so everything but the shim is built against musl.
step_musl() {
	say "musl $MUSL_VERSION for ARMv7"
	[ -x "$CC" ] && return
	local source=$WORK/musl-$MUSL_VERSION name
	download "$source.tar.gz" "$MUSL_SHA256" "${MUSL_URLS[@]}"
	rm -rf "$source"
	tar -xf "$source.tar.gz" -C "$WORK"
	(
		cd "$source"
		CROSS_COMPILE=$CROSS CC=${CROSS}gcc ./configure --target=arm-linux-gnueabihf \
			--prefix="$MUSL" --syslibdir="$MUSL/lib" --disable-shared --enable-wrapper=gcc
		make -j"$JOBS"
		make install
	)
	for name in linux asm asm-generic mtd; do
		ln -sfn "/usr/arm-linux-gnueabihf/include/$name" "$MUSL/include/$name"
	done
}

step_tests() {
	say "host tests"
	gcc -Wall -Wextra -Werror -o "$WORK/test_shim" "$ROOT/tests/test_shim.c"
	"$WORK/test_shim"
	gcc -std=c11 -Wall -Wextra -Werror -o "$WORK/test_mtp" "$ROOT/tests/test_mtp.c"
	"$WORK/test_mtp"
	python3 "$ROOT/tests/test_image.py"
}

require_static() {
	if readelf --program-headers "$1" | grep INTERP >/dev/null; then
		die "$1 is not static"
	fi
	readelf --file-header "$1" | grep 'Machine:.*ARM' >/dev/null || die "$1 is not for ARM"
}

step_epdc() {
	say "epdc_test"
	"$CC" -std=gnu11 -Os -Wall -Wextra -static -fno-pie -no-pie -s \
		-o "$OUT/epdc_test" "$ROOT/src/epdc_test.c"
	require_static "$OUT/epdc_test"
	qemu-arm -r 3.0.35 "$OUT/epdc_test" --selftest
}

step_mtp() {
	say "MTP responder"
	"$CC" -std=c11 -Os -Wall -Wextra -static -fno-pie -no-pie -s \
		-march=armv7-a -mfpu=vfpv3-d16 -mfloat-abi=hard \
		-o "$OUT/mtp_daemon" "$ROOT/src/mtp_daemon.c"
	require_static "$OUT/mtp_daemon"
}

step_shim() {
	say "mxcfb_shim.so"
	local shim=$OUT/mxcfb_shim.so undefined
	"${CROSS}gcc" -std=gnu11 -Os -Wall -Wextra -marm -march=armv7-a -mfpu=vfpv3-d16 \
		-mfloat-abi=hard -ffreestanding -fPIC -fvisibility=hidden -U_FORTIFY_SOURCE \
		-fno-stack-protector -fno-unwind-tables -fno-asynchronous-unwind-tables \
		-shared -nostdlib -Wl,-soname,mxcfb_shim.so -Wl,--hash-style=both -s \
		-o "$shim" "$ROOT/src/mxcfb_shim.c"
	readelf --file-header "$shim" | grep 'hard-float ABI' >/dev/null || die "the shim is not armhf"
	readelf --wide --dyn-syms "$shim" | grep -E 'FUNC +GLOBAL +DEFAULT +[0-9]+ ioctl$' >/dev/null ||
		die "the shim does not export ioctl"
	if readelf --dynamic "$shim" | grep NEEDED >/dev/null; then
		die "the shim depends on a library"
	fi
	undefined=$("${CROSS}nm" --dynamic --undefined-only "$shim" | awk '{print $NF}')
	[ -z "$(grep -Evx '__errno_location|memcpy|memset' <<<"$undefined")" ] ||
		die "the shim needs unexpected symbols: $undefined"
}

step_busybox() {
	say "BusyBox $BUSYBOX_VERSION"
	local source=$WORK/busybox-$BUSYBOX_VERSION applets applet line sym
	local make=(make -C "$source" ARCH=arm CROSS_COMPILE="$CROSS" CC="$CC")
	download "$source.tar.bz2" "$BUSYBOX_SHA256" "${BUSYBOX_URLS[@]}"
	rm -rf "$source"
	tar -xf "$source.tar.bz2" -C "$WORK"
	"${make[@]}" allnoconfig >/dev/null
	while IFS= read -r line; do
		case "$line" in
		CONFIG_*=y)
			sym=${line%%=*}
			sed -i "s/^# ${sym} is not set$/${line}/" "$source/.config"
			grep -qx "$line" "$source/.config" || echo "$line" >>"$source/.config"
			;;
		esac
	done <"$ROOT/initramfs/busybox.config"
	# Not a pipe: `yes` always dies of SIGPIPE, and only make's status counts.
	"${make[@]}" oldconfig < <(yes "" 2>/dev/null) >/dev/null || die "BusyBox oldconfig failed"
	for sym in LFS STATIC FEATURE_INSTALLER FEATURE_SH_MATH FEATURE_TELNETD_STANDALONE \
		FEATURE_MOUNT_FLAGS FEATURE_SEAMLESS_GZ FEATURE_IP_ADDRESS FEATURE_IP_ROUTE FEATURE_WGET_HTTPS; do
		grep -qx "CONFIG_$sym=y" "$source/.config" || die "BusyBox CONFIG_$sym=y was not enabled"
	done
	"${make[@]}" -j"$JOBS" busybox
	require_static "$source/busybox"
	applets=$(qemu-arm -r 3.0.35 "$source/busybox" --list)
	for applet in sh mount mknod mkdir dirname grep ls sed tee ifconfig udhcpd telnetd timeout \
		sleep chmod sync reboot poweroff nohup cat uname umount killall tr insmod rmmod \
		lsmod usleep pidof rm rmdir udhcpc ip ping wget nslookup ntpd hwclock tar ln dmesg tail; do
		grep -qx "$applet" <<<"$applets" || die "BusyBox was built without $applet"
	done
	cp "$source/busybox" "$OUT/busybox"
}

# The driver only speaks nl80211, so wpa_supplicant needs libnl. Its own crypto
# is enough for WPA2 with a password; WPA3 would take OpenSSL.
step_wifi() {
	say "wpa_supplicant $WPA_VERSION with libnl $LIBNL_VERSION"
	local libnl=$WORK/libnl-$LIBNL_VERSION wpa=$WORK/wpa_supplicant-$WPA_VERSION name
	download "$libnl.tar.gz" "$LIBNL_SHA256" "${LIBNL_URLS[@]}"
	download "$wpa.tar.gz" "$WPA_SHA256" "${WPA_URLS[@]}"
	rm -rf "$libnl" "$wpa"
	tar -xf "$libnl.tar.gz" -C "$WORK"
	tar -xf "$wpa.tar.gz" -C "$WORK"
	(
		cd "$libnl"
		./configure --host=arm-linux-gnueabihf --disable-shared --enable-static --disable-cli \
			CC="$CC" AR="${CROSS}ar" RANLIB="${CROSS}ranlib" CFLAGS="-Os -fno-pie"
		make -j"$JOBS" lib/libnl-3.la lib/libnl-genl-3.la
	)
	cp "$ROOT/initramfs/wpa_supplicant.config" "$wpa/wpa_supplicant/.config"
	# From the environment, so that its Makefile can still add to them.
	CFLAGS="-MMD -Os -fno-pie" LDFLAGS="-static -no-pie" LIBNL_INC=$libnl/include \
		LIBS="-L$libnl/lib/.libs -lnl-genl-3 -lnl-3 -lm" \
		make -C "$wpa/wpa_supplicant" -j"$JOBS" CC="$CC" wpa_supplicant wpa_cli
	for name in wpa_supplicant wpa_cli; do
		"${CROSS}strip" -o "$OUT/$name" "$wpa/wpa_supplicant/$name"
		require_static "$OUT/$name"
	done
	qemu-arm -r 3.0.35 "$OUT/wpa_cli" -v >/dev/null || die "wpa_cli does not run under qemu-arm"
	qemu-arm -r 3.0.35 "$OUT/wpa_supplicant" -h | grep 'nl80211' >/dev/null ||
		die "wpa_supplicant was built without nl80211"
}

fetch_cobalt() {
	if [ ! -d "$COBALT/.git" ]; then
		git init --quiet "$COBALT"
		git -C "$COBALT" remote add origin "$COBALT_REPOSITORY"
	fi
	git -C "$COBALT" cat-file -e "$COBALT_COMMIT^{commit}" 2>/dev/null ||
		git -C "$COBALT" fetch --quiet --depth 1 origin "$COBALT_COMMIT"
	git -C "$COBALT" checkout --quiet --force --detach "$COBALT_COMMIT"
	git -C "$COBALT" clean --quiet -d --force --exclude=target
	git -C "$COBALT" apply --check "$ROOT/patches/cobalt-vision5.patch"
	git -C "$COBALT" apply "$ROOT/patches/cobalt-vision5.patch"
}

rust_environment() {
	export PATH=${CARGO_HOME:-$HOME/.cargo}/bin:$PATH
	command -v rustup >/dev/null ||
		curl -fsSL --retry 3 https://sh.rustup.rs |
		sh -s -- -y --profile minimal --default-toolchain none
	rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal \
		--component clippy,rustfmt --target "$RUST_TARGET"
	export RUSTUP_TOOLCHAIN=$RUST_TOOLCHAIN
	export CC_armv7_unknown_linux_musleabihf=$CC
	export AR_armv7_unknown_linux_musleabihf=${CROSS}ar
	export CFLAGS_armv7_unknown_linux_musleabihf="-U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=0"
}

step_cobalt() {
	say "Cobalt ${COBALT_COMMIT:0:7} with the Vision 5 patch"
	local app packages=() binaries=$COBALT/target/$RUST_TARGET/release status=0
	fetch_cobalt
	rust_environment
	for app in "${apps[@]}"; do packages+=(--package "kobo-$app"); done
	(
		cd "$COBALT"
		export CARGO_TARGET_ARMV7_UNKNOWN_LINUX_MUSLEABIHF_RUSTFLAGS="-C target-cpu=cortex-a9 -C target-feature=+vfp3,+d32,+neon"
		cargo build --release --locked --target "$RUST_TARGET" --package kobod --features device-write
		cargo build --release --locked --target "$RUST_TARGET" --package kobo-doctor "${packages[@]}"
	)
	"${CROSS}strip" -o "$OUT/kobo-doctor" "$binaries/kobo-doctor"
	require_static "$OUT/kobo-doctor"
	mkdir -p "$OUT/cobalt/bin"
	for app in kobod "${apps[@]/#/kobo-}"; do
		require_static "$binaries/$app"
		install -m 0755 "$binaries/$app" "$OUT/cobalt/bin/$app"
	done
	# A usage error is a pass, only a binary that cannot run at all is not.
	qemu-arm -cpu cortex-a9 -r 3.0.35 "$OUT/cobalt/bin/kobod" --help >/dev/null 2>&1 || status=$?
	[ "$status" -lt 126 ] || die "kobod does not run under qemu-arm (exit $status)"
	cp "$COBALT/LICENSE" "$COBALT/THIRD-PARTY.md" "$OUT/cobalt/"
	tar -C "$OUT" --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 -cf - cobalt |
		gzip -9n >"$OUT/cobalt-vision5-armv7.tar.gz"
}

# The patched crates' own tests, on the build machine.
step_cobalt-tests() {
	say "Cobalt host tests"
	fetch_cobalt
	rust_environment
	(
		cd "$COBALT"
		cargo test --locked --package kobo-profile --package kobo-abi --package kobo-hal --all-features
		cargo test --locked --package kobod --features kobod/device-write --package kobo-books \
			--package kobo-launcher --package kobo-settings --package kobo-panels --bins vision5_
		cargo test --locked --package kobo-policy --lib vision5_
	)
}

step_initramfs() {
	say "Boot and RAM test initramfs"
	local list=$WORK/initramfs.list home=/mnt/onboard/.adds/cobalt app
	local certificates=/etc/ssl/certs/ca-certificates.crt
	local payload=(wpa_supplicant wpa_cli mtp_daemon cobalt/bin/kobod)
	[ -s "$certificates" ] || die "$certificates is missing"
	{
		for app in /bin /sbin /dev /proc /sys /tmp /root /etc /etc/ssl /etc/ssl/certs \
			/lib /lib/modules /system /var /var/run \
			/mnt /mnt/onboard /mnt/onboard/.adds $home $home/bin; do
			echo "dir $app 0755"
		done
		echo "nod /dev/console 0600 5 1"
		echo "nod /dev/null 0666 1 3"
		echo "file /init 0755 $ROOT/initramfs/init"
		echo "file /sbin/poweroff 0755 $ROOT/initramfs/power"
		echo "file /sbin/reboot 0755 $ROOT/initramfs/power"
		echo "file /sbin/sleep-control 0755 $ROOT/initramfs/sleep-control"
		echo "file /sbin/wifi-event 0755 $ROOT/initramfs/wifi-event"
		echo "file /sbin/dhcp-event 0755 $ROOT/initramfs/dhcp-event"
		echo "file /etc/passwd 0644 $ROOT/initramfs/passwd"
		echo "file /bin/busybox 0755 $OUT/busybox"
		echo "slink /bin/sh busybox"
		echo "slink /system/bin /bin"
	} >"$list"
	python3 "$ROOT/scripts/mkcpio.py" "$list" "$OUT/vision5-boot-initramfs.cpio.gz"

	{
		echo "file $certificates 0644 $certificates"
		echo "file /bin/epdc_test 0755 $OUT/epdc_test"
		echo "file /bin/mtp_daemon 0755 $OUT/mtp_daemon"
		echo "file /bin/wpa_supplicant 0755 $OUT/wpa_supplicant"
		echo "file /bin/wpa_cli 0755 $OUT/wpa_cli"
		for app in kobod "${image_apps[@]/#/kobo-}"; do
			echo "file $home/bin/$app 0755 $OUT/cobalt/bin/$app"
		done
	} >>"$list"
	python3 "$ROOT/scripts/mkcpio.py" "$list" "$OUT/vision5-ramtest-initramfs.cpio.gz"
	# List files explicitly so a previous build cannot leave extra applications.
	for app in "${system_apps[@]}"; do payload+=("cobalt/bin/kobo-$app"); done
	tar --sort=name --owner=0 --group=0 --numeric-owner --mtime=@0 \
		--transform='s|^wpa_|bin/wpa_|;s|^mtp_daemon$|bin/mtp_daemon|' \
		-cf - -C "$OUT" "${payload[@]}" -C / "${certificates#/}" |
		gzip -9n >"$OUT/vision5-system-payload.tar.gz"
	# Check the actual target tar applet and its gzip support before publishing.
	qemu-arm -r 3.0.35 "$OUT/busybox" tar -tzf "$OUT/vision5-system-payload.tar.gz"
	cp "$ROOT/scripts/make-ram-image.py" "$ROOT/scripts/mkcpio.py" "$OUT/"
	ls -l "$OUT"/vision5-{boot-initramfs.cpio.gz,ramtest-initramfs.cpio.gz,system-payload.tar.gz}
}

step_sums() {
	say "checksums"
	(
		cd "$OUT"
		sha256sum epdc_test kobo-doctor mtp_daemon mxcfb_shim.so busybox wpa_supplicant wpa_cli cobalt-vision5-armv7.tar.gz \
			vision5-boot-initramfs.cpio.gz vision5-ramtest-initramfs.cpio.gz \
			vision5-system-payload.tar.gz make-ram-image.py mkcpio.py | tee SHA256SUMS
	)
}

if [ "${1:-}" = --install-deps ]; then
	install_deps
	shift
fi
[ $# -gt 0 ] || set -- musl tests epdc mtp shim busybox wifi cobalt initramfs sums
mkdir -p "$WORK" "$OUT"
for step in "$@"; do
	declare -F "step_$step" >/dev/null || die "unknown step $step"
	"step_$step"
done
