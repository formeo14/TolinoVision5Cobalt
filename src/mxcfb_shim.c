/*
 * LD_PRELOAD shim for a Kobo Nickel on the Tolino Vision 5 stock kernel.
 *
 * Nickel for the i.MX6 SoloLite sends the 68-byte NTX update and waits with a
 * bare 32-bit marker. The Vision 5 kernel (3.0.35) knows neither: it takes the
 * 64-byte update and an 8-byte marker. Everything else passes through.
 *
 * Built without libc so it carries no glibc symbol version. The reader's glibc
 * is far older than the one on the build machine.
 */
#include <stdarg.h>
#include <stdint.h>

#define SEND_UPDATE_NTX 0x4044462EUL
#define SEND_UPDATE_V1 0x4040462EUL
#define WAIT_MARKER_U32 0x4004462FUL
#define WAIT_MARKER_DATA 0xC008462FUL
#define USE_ALT_BUFFER 0x100U

struct rect {
	uint32_t top, left, width, height;
};

struct update_head {
	struct rect region;
	uint32_t waveform_mode;
	uint32_t update_mode;
	uint32_t update_marker;
	int32_t temp;
	uint32_t flags;
};

struct alt_buffer {
	uint32_t phys_addr, width, height;
	struct rect region;
};

struct update_v1 {
	struct update_head head;
	struct alt_buffer alt;
};

struct update_ntx {
	struct update_head head;
	uint32_t alt_virt_addr;
	struct alt_buffer alt;
};

struct marker_data {
	uint32_t update_marker;
	uint32_t collision_test;
};

_Static_assert(sizeof(struct update_v1) == 64, "64-byte update");
_Static_assert(sizeof(struct update_ntx) == 68, "68-byte update");

#ifdef SHIM_TEST
long kernel_ioctl(int fd, unsigned long request, void *argument);
int *__errno_location(void);
#define EXPORT
#else
#define EXPORT __attribute__((visibility("default")))

extern int *__errno_location(void);

static long kernel_ioctl(int fd, unsigned long request, void *argument)
{
	register long r0 __asm__("r0") = fd;
	register long r1 __asm__("r1") = (long)request;
	register long r2 __asm__("r2") = (long)argument;
	register long r7 __asm__("r7") = 54; /* __NR_ioctl */

	__asm__ volatile("svc 0"
			 : "+r"(r0)
			 : "r"(r1), "r"(r2), "r"(r7)
			 : "memory", "cc");
	return r0;
}
#endif

static long send_ntx_update(int fd, struct update_ntx *update)
{
	struct update_v1 v1 = {.head = update->head};
	long result;

	if (update->head.flags & USE_ALT_BUFFER)
		v1.alt = update->alt;
	result = kernel_ioctl(fd, SEND_UPDATE_V1, &v1);
	/* The driver writes the waveform it chose back. */
	if (result == 0)
		update->head.waveform_mode = v1.head.waveform_mode;
	return result;
}

static long wait_u32_marker(int fd, const uint32_t *marker)
{
	struct marker_data data;

	data.update_marker = *marker;
	data.collision_test = 0;
	return kernel_ioctl(fd, WAIT_MARKER_DATA, &data);
}

static int dispatch_ioctl(int fd, unsigned long request, void *argument)
{
	long result;

	if (request == SEND_UPDATE_NTX && argument)
		result = send_ntx_update(fd, argument);
	else if (request == WAIT_MARKER_U32 && argument)
		result = wait_u32_marker(fd, argument);
	else
		result = kernel_ioctl(fd, request, argument);

	if (result < 0 && result >= -4095) {
		*__errno_location() = (int)-result;
		return -1;
	}
	return (int)result;
}

#ifdef SHIM_TEST
/*
 * Host test entry point: only requests that carry an argument pull va_arg, so
 * argumentless ones such as FIOCLEX or RTC_AIE_ON never read a missing one.
 * Requests older than the size and direction bits have to be told by number.
 */
static int takes_argument(unsigned long request)
{
	if (request >> 16)
		return 1;
	switch (request) {
	case 0x540C: /* TIOCEXCL */
	case 0x540D: /* TIOCNXCL */
	case 0x541D: /* TIOCCONS */
	case 0x5422: /* TIOCNOTTY */
	case 0x5427: /* TIOCSBRK */
	case 0x5428: /* TIOCCBRK */
	case 0x5450: /* FIONCLEX */
	case 0x5451: /* FIOCLEX */
		return 0;
	case 0x1234: /* the test's own */
		return 1;
	}
	/* The framebuffer's and the terminal's. */
	return request >> 8 == 0x46 || (request >= 0x5400 && request <= 0x545F);
}

EXPORT int ioctl(int fd, unsigned long request, ...)
{
	va_list arguments;
	void *argument = 0;

	if (takes_argument(request)) {
		va_start(arguments, request);
		argument = va_arg(arguments, void *);
		va_end(arguments);
	}
	return dispatch_ioctl(fd, request, argument);
}
#else
/*
 * On ARM EABI, r0/r1/r2 carry (fd, request, optional arg) identically for
 * variadic and fixed-arg callers, avoiding va_arg UB on argumentless ioctls.
 */
EXPORT int ioctl(int fd, unsigned long request, void *argument)
{
	return dispatch_ioctl(fd, request, argument);
}
#endif
