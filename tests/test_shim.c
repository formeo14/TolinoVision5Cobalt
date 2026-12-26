/* Host test for the shim's translation. The kernel is a recorder here. */
#include <stdio.h>
#include <string.h>

#define SHIM_TEST
#define ioctl shim_ioctl
#define __errno_location shim_errno
#include "../src/mxcfb_shim.c"

static unsigned long seen_request;
static unsigned char seen[72];
static size_t seen_size;
static void *seen_argument;
static long answer;
static int error_number;
static int failures;

int *shim_errno(void)
{
	return &error_number;
}

long kernel_ioctl(int fd, unsigned long request, void *argument)
{
	(void)fd;
	seen_request = request;
	seen_argument = argument;
	memset(seen, 0, sizeof(seen));
	if (argument && seen_size)
		memcpy(seen, argument, seen_size);
	if (request == SEND_UPDATE_V1)
		((struct update_v1 *)argument)->head.waveform_mode = 9;
	return answer;
}

static void check(int passed, const char *name)
{
	printf("%s: %s\n", passed ? "ok" : "FAILED", name);
	failures += !passed;
}

static uint32_t word(int index)
{
	uint32_t value;

	memcpy(&value, seen + index * 4, 4);
	return value;
}

int main(void)
{
	uint32_t nickel[17], marker = 77, other = 5;
	int index, moved = 1;

	for (index = 0; index < 17; index++)
		nickel[index] = 100 + (uint32_t)index;
	seen_size = 64;
	check(shim_ioctl(3, 0x4044462EUL, nickel) == 0, "update returns 0");
	check(seen_request == 0x4040462EUL, "update becomes the 64-byte request");
	for (index = 0; index < 9; index++)
		moved &= word(index) == 100 + (uint32_t)index;
	check(moved, "region to flags keep their place");
	for (index = 9, moved = 1; index < 16; index++)
		moved &= word(index) == 0;
	check(moved, "an unused alt buffer is zeroed");
	check(nickel[4] == 9, "chosen waveform is handed back");
	for (index = 0, moved = 1; index < 17; index++)
		moved &= index == 4 || nickel[index] == 100 + (uint32_t)index;
	check(moved, "nothing else of the caller's update changes");

	nickel[4] = 104;
	nickel[8] = 0x100;
	check(shim_ioctl(3, 0x4044462EUL, nickel) == 0, "alt buffer update returns 0");
	for (index = 9, moved = 1; index < 16; index++)
		moved &= word(index) == 101 + (uint32_t)index;
	check(moved, "alt buffer loses only its virtual address");
	check(nickel[9] == 109 && nickel[16] == 116, "caller's alt buffer is untouched");

	nickel[4] = 104;
	answer = -22;
	check(shim_ioctl(3, 0x4044462EUL, nickel) == -1, "a refused update is -1");
	check(nickel[4] == 104, "a refused update leaves the waveform alone");
	answer = 0;

	seen_size = 8;
	answer = 12;
	check(shim_ioctl(3, 0x4004462FUL, &marker) == 12, "wait returns the kernel's answer");
	check(seen_request == 0xC008462FUL, "wait becomes the 8-byte request");
	check(word(0) == 77 && word(1) == 0, "wait carries the marker");

	seen_size = 4;
	answer = -25;
	check(shim_ioctl(3, 0x1234, &other) == -1, "a kernel error is -1");
	check(error_number == 25, "errno is set");
	check(seen_request == 0x1234 && word(0) == 5, "other requests pass through");

	answer = 0;
	check(shim_ioctl(3, 0x5451) == 0 && seen_request == 0x5451 && !seen_argument,
	      "a request without argument sends none");
	check(shim_ioctl(3, 0x7001) == 0 && seen_request == 0x7001 && !seen_argument,
	      "RTC_AIE_ON without argument sends none");
	seen_size = 0;
	check(shim_ioctl(3, 0x4600, &other) == 0 && seen_argument == &other,
	      "an old style request keeps its argument");
	check(shim_ioctl(3, 0x5401, &other) == 0 && seen_argument == &other,
	      "TCGETS keeps its argument");
	check(shim_ioctl(3, 0x5422) == 0 && seen_request == 0x5422 && !seen_argument,
	      "TIOCNOTTY without argument sends none");
	return failures != 0;
}
