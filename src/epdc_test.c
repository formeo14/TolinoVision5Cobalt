/*
 * Display, touch and key test for the Tolino Vision 5 stock kernel (3.0.35).
 *
 * --selftest   check structures, request numbers and format check, opens no device
 * --info       read-only: framebuffer, input and light facts
 * --display    draw an orientation pattern through both update modes
 * --events N   print touch and key events for N seconds
 *
 * Only --display writes, and only to the framebuffer. No block device is
 * ever opened.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>
#include <linux/fb.h>
#include <linux/input.h>

#define WIDTH 1264
#define HEIGHT 1680
#define STRIDE 2560
#define INPUTS 8

#define WAVEFORM_DU 1
#define WAVEFORM_GC16 2
#define UPDATE_PARTIAL 0
#define UPDATE_FULL 1
#define TEMP_AMBIENT 0x1000

struct rect {
	uint32_t top, left, width, height;
};

struct update {
	struct rect region;
	uint32_t waveform_mode;
	uint32_t update_mode;
	uint32_t update_marker;
	int32_t temp;
	uint32_t flags;
	uint32_t alt_phys_addr, alt_width, alt_height;
	struct rect alt_region;
};

struct marker {
	uint32_t update_marker;
	uint32_t collision_test;
};

/* The kernel's 32-bit layout. musl's struct input_event may use 64-bit time. */
struct event {
	uint32_t seconds, microseconds;
	uint16_t type, code;
	int32_t value;
};

#define SEND_UPDATE _IOW('F', 0x2E, struct update)
#define WAIT_COMPLETE _IOWR('F', 0x2F, struct marker)

static uint32_t next_marker = 0x56350001; /* "V5" */

static int fail(const char *what)
{
	fprintf(stderr, "FAILED %s: %s\n", what, strerror(errno));
	return 1;
}

static double now(void)
{
	struct timespec time;

	clock_gettime(CLOCK_MONOTONIC, &time);
	return (double)time.tv_sec + (double)time.tv_nsec / 1e9;
}

static int is_field(const struct fb_bitfield *field, uint32_t offset, uint32_t length)
{
	return field->offset == offset && field->length == length;
}

/* The caller has checked the geometry, so the size cannot overflow. */
static int is_rgb565(const struct fb_var_screeninfo *var, const struct fb_fix_screeninfo *fix)
{
	return var->bits_per_pixel == 16 && is_field(&var->red, 11, 5) &&
	       is_field(&var->green, 5, 6) && is_field(&var->blue, 0, 5) &&
	       fix->smem_len >= (size_t)fix->line_length * var->yres;
}

static int format_test(void)
{
	const struct fb_var_screeninfo good = {
		.yres = HEIGHT, .bits_per_pixel = 16, .red = {.offset = 11, .length = 5},
		.green = {.offset = 5, .length = 6}, .blue = {.offset = 0, .length = 5},
	};
	const struct fb_fix_screeninfo memory = {.line_length = STRIDE,
						 .smem_len = STRIDE * HEIGHT};
	struct fb_var_screeninfo depth = good, swapped = good, narrow = good;
	struct fb_fix_screeninfo small = memory;
	int bad;

	depth.bits_per_pixel = 32;
	swapped.red = good.blue;
	swapped.blue = good.red;
	narrow.green.length = 5;
	small.smem_len--;
	bad = !is_rgb565(&good, &memory) || is_rgb565(&depth, &memory) ||
	      is_rgb565(&swapped, &memory) || is_rgb565(&narrow, &memory) ||
	      is_rgb565(&good, &small);
	printf("framebuffer format check: %s\n", bad ? "FAILED" : "ok");
	return bad;
}

static int selftest(void)
{
	int bad = sizeof(struct update) != 64 || sizeof(struct marker) != 8 ||
		  sizeof(struct event) != 16 ||
		  (uint32_t)SEND_UPDATE != 0x4040462E ||
		  (uint32_t)WAIT_COMPLETE != 0xC008462F;

	printf("update %zu bytes, request 0x%08x, wait 0x%08x: %s\n",
	       sizeof(struct update), (uint32_t)SEND_UPDATE,
	       (uint32_t)WAIT_COMPLETE, bad ? "FAILED" : "ok");
	return format_test() || bad;
}

static int open_screen(int flags, struct fb_var_screeninfo *var,
		       struct fb_fix_screeninfo *fix)
{
	int fd = open("/dev/fb0", flags | O_CLOEXEC);

	if (fd < 0)
		return -1;
	if (ioctl(fd, FBIOGET_VSCREENINFO, var) < 0 ||
	    ioctl(fd, FBIOGET_FSCREENINFO, fix) < 0) {
		close(fd);
		return -1;
	}
	return fd;
}

static void print_field(const char *name, const struct fb_bitfield *field)
{
	printf(" %s %u/%u", name, field->offset, field->length);
}

static void print_file(const char *path)
{
	char text[64];
	FILE *file = fopen(path, "r");

	if (!file)
		return;
	if (fgets(text, sizeof(text), file))
		printf("%s: %s", path, text);
	fclose(file);
}

static void print_input(int index)
{
	static const int axes[] = {ABS_X, ABS_Y, ABS_MT_POSITION_X, ABS_MT_POSITION_Y,
				   ABS_MT_PRESSURE, ABS_MT_TRACKING_ID};
	char path[32], name[80] = "?";
	struct input_absinfo range;
	size_t axis;
	int fd;

	snprintf(path, sizeof(path), "/dev/input/event%d", index);
	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return;
	ioctl(fd, EVIOCGNAME(sizeof(name) - 1), name);
	printf("%s: %s", path, name);
	for (axis = 0; axis < sizeof(axes) / sizeof(axes[0]); axis++)
		if (!ioctl(fd, EVIOCGABS(axes[axis]), &range) && range.maximum > range.minimum)
			printf(" abs%02x=%d..%d", axes[axis], range.minimum, range.maximum);
	printf("\n");
	close(fd);
}

static int info(void)
{
	static const char *const lights[] = {"lm3630a_led", "lm3630a_leda", "lm3630a_ledb",
					     "mxc_msp430_fl.0"};
	static const char *const values[] = {"brightness", "max_brightness", "color", "max_color"};
	struct fb_var_screeninfo var;
	struct fb_fix_screeninfo fix;
	size_t light, value;
	char path[96];
	int index, fd = open_screen(O_RDONLY, &var, &fix);

	if (fd < 0)
		return fail("open /dev/fb0");
	close(fd);
	printf("fb0: %.16s %ux%u virtual %ux%u pan %u,%u rotate %u\n", fix.id, var.xres,
	       var.yres, var.xres_virtual, var.yres_virtual, var.xoffset, var.yoffset,
	       var.rotate);
	printf("fb0: %u bpp grayscale %u stride %u memory %u type %u visual %u\n",
	       var.bits_per_pixel, var.grayscale, fix.line_length, fix.smem_len, fix.type,
	       fix.visual);
	printf("fb0: offset/length");
	print_field("red", &var.red);
	print_field("green", &var.green);
	print_field("blue", &var.blue);
	print_field("alpha", &var.transp);
	printf("\n");
	for (index = 0; index < INPUTS; index++)
		print_input(index);
	for (light = 0; light < sizeof(lights) / sizeof(lights[0]); light++)
		for (value = 0; value < sizeof(values) / sizeof(values[0]); value++) {
			snprintf(path, sizeof(path), "/sys/class/backlight/%s/%s",
				 lights[light], values[value]);
			print_file(path);
		}
	return 0;
}

static uint16_t gray(unsigned int level)
{
	return (uint16_t)((level >> 3) << 11 | (level >> 2) << 5 | level >> 3);
}

/*
 * One pixel of the pattern: a black frame, a big square top left, a small one
 * top right, a bar along the bottom and sixteen greys across the middle.
 */
static uint16_t pattern(unsigned int x, unsigned int y)
{
	if (x < 8 || y < 8 || x >= WIDTH - 8 || y >= HEIGHT - 8)
		return gray(0);
	if (x >= 60 && x < 360 && y >= 60 && y < 360)
		return gray(0);
	if (x >= WIDTH - 160 && x < WIDTH - 60 && y >= 60 && y < 160)
		return gray(0);
	if (y >= HEIGHT - 120 && y < HEIGHT - 60 && x >= 60 && x < WIDTH - 60)
		return gray(0);
	if (y >= 700 && y < 980)
		return gray(x * 16 / WIDTH * 17);
	return gray(255);
}

static int draw(int fd, const struct rect *area, int invert)
{
	uint16_t row[WIDTH];
	uint32_t x, y;
	size_t bytes = area->width * sizeof(row[0]);

	for (y = area->top; y < area->top + area->height; y++) {
		for (x = 0; x < area->width; x++) {
			row[x] = pattern(area->left + x, y);
			if (invert)
				row[x] = (uint16_t)~row[x];
		}
		if (pwrite(fd, row, bytes, (off_t)y * STRIDE + (off_t)area->left * 2) !=
		    (ssize_t)bytes)
			return -1;
	}
	return 0;
}

static int refresh(int fd, const char *name, struct rect area, uint32_t waveform, uint32_t mode)
{
	struct update update = {
		.region = area,
		.waveform_mode = waveform,
		.update_mode = mode,
		.update_marker = next_marker++,
		.temp = TEMP_AMBIENT,
	};
	struct marker marker = {.update_marker = update.update_marker};
	double sent, start = now();

	if (ioctl(fd, SEND_UPDATE, &update) < 0)
		return fail(name);
	sent = now();
	if (ioctl(fd, WAIT_COMPLETE, &marker) < 0)
		return fail("wait for update");
	printf("%s: sent in %.0f ms, done after %.0f ms, driver waveform %u, collision %u\n",
	       name, (sent - start) * 1e3, (now() - start) * 1e3, update.waveform_mode,
	       marker.collision_test);
	return 0;
}

static int display(void)
{
	const struct rect screen = {0, 0, WIDTH, HEIGHT}, square = {60, 60, 300, 300};
	struct fb_var_screeninfo var;
	struct fb_fix_screeninfo fix;
	int fd, result = 1;

	if (selftest())
		return 1;
	fd = open_screen(O_RDWR, &var, &fix);
	if (fd < 0)
		return fail("open /dev/fb0");
	if (strncmp(fix.id, "mxc_epdc_fb", sizeof(fix.id)) || var.xres != WIDTH ||
	    var.yres != HEIGHT || fix.line_length != STRIDE ||
	    var.xoffset || var.yoffset) {
		fprintf(stderr, "FAILED: this is not the Vision 5 framebuffer, nothing drawn\n");
		close(fd);
		return 1;
	}
	if (!is_rgb565(&var, &fix)) {
		fprintf(stderr, "FAILED: not RGB565 or too little memory, see --info, nothing drawn\n");
		close(fd);
		return 1;
	}
	if (draw(fd, &screen, 0))
		fail("draw the pattern");
	else if (!refresh(fd, "full GC16", screen, WAVEFORM_GC16, UPDATE_FULL) &&
		 !draw(fd, &square, 1) &&
		 !refresh(fd, "partial DU, white", square, WAVEFORM_DU, UPDATE_PARTIAL) &&
		 !draw(fd, &square, 0) &&
		 !refresh(fd, "partial DU, black", square, WAVEFORM_DU, UPDATE_PARTIAL))
		result = 0;
	close(fd);
	return result;
}

static void print_events(int index, const struct event *events, size_t count)
{
	size_t at;

	for (at = 0; at < count; at++)
		if (events[at].type != EV_SYN)
			printf("event%d type %u code %u (0x%x) value %d\n", index, events[at].type,
			       events[at].code, events[at].code, events[at].value);
	fflush(stdout);
}

static int events(int seconds)
{
	struct pollfd inputs[INPUTS];
	struct event buffer[64];
	char path[32];
	double end = now() + seconds, left;
	int index, found = 0;

	for (index = 0; index < INPUTS; index++) {
		snprintf(path, sizeof(path), "/dev/input/event%d", index);
		inputs[index].fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
		inputs[index].events = POLLIN;
		found += inputs[index].fd >= 0;
	}
	if (!found)
		return fail("open /dev/input/event*");
	printf("printing events of %d devices for %d s\n", found, seconds);
	fflush(stdout);
	while ((left = end - now()) > 0) {
		if (poll(inputs, INPUTS, (int)(left * 1e3) + 1) <= 0)
			continue;
		for (index = 0; index < INPUTS; index++) {
			ssize_t got;

			if (inputs[index].fd < 0 || !inputs[index].revents)
				continue;
			got = read(inputs[index].fd, buffer, sizeof(buffer));
			if (got > 0) {
				print_events(index, buffer, (size_t)got / sizeof(buffer[0]));
			} else if (got == 0 || errno != EAGAIN) {
				close(inputs[index].fd);
				inputs[index].fd = -1;
			}
		}
	}
	return 0;
}

int main(int argc, char **argv)
{
	if (argc == 2 && !strcmp(argv[1], "--selftest"))
		return selftest();
	if (argc == 2 && !strcmp(argv[1], "--info"))
		return info();
	if (argc == 2 && !strcmp(argv[1], "--display"))
		return display();
	if (argc == 3 && !strcmp(argv[1], "--events") && atoi(argv[2]) > 0)
		return events(atoi(argv[2]));
	fprintf(stderr, "usage: %s --selftest | --info | --display | --events SECONDS\n", argv[0]);
	return 2;
}
