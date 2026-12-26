// Exercise the wire protocol against real files, without a USB gadget.
#define MTP_TEST
#include "../src/mtp_daemon.c"
#include <assert.h>
#include <sys/socket.h>
#include <sys/wait.h>

static int host;
static pid_t child;
static uint32_t tx;
static uint16_t command;
static uint8_t buffer[400000], book[3 * 1024 * 128 - 12];

static void connect_host(int dir)
{
	int pair[2];
	assert(socketpair(AF_UNIX, SOCK_STREAM, 0, pair) == 0);
	child = fork();
	assert(child >= 0);
	if (!child) {
		close(pair[0]);
		serve(pair[1], dir);
		close(pair[1]);
		_exit(0);
	}
	close(pair[1]);
	host = pair[0];
	tx = 0;
}

static void disconnect_host(void)
{
	close(host);
	int status;
	assert(waitpid(child, &status, 0) == child);
	assert(WIFEXITED(status) && !WEXITSTATUS(status));
}

static void send_bytes(const void *bytes, size_t n)
{
	const uint8_t *p = bytes;
	while (n) {
		ssize_t written = write(host, p, n);
		assert(written > 0);
		p += written;
		n -= written;
	}
}

static void send_header(uint32_t n, uint16_t type)
{
	uint8_t h[12];
	store32(h, n + 12);
	store32(h + 4, ((uint32_t)command << 16) | type);
	store32(h + 8, tx);
	send_bytes(h, 5); // deliberately split headers
	send_bytes(h + 5, 7);
}

static void request(uint16_t code, const uint32_t *params, size_t n)
{
	command = code;
	tx++;
	send_header(n * 4, 1);
	for (size_t i = 0; i < n; i++) {
		uint8_t b[4];
		store32(b, params[i]);
		send_bytes(b, 4);
	}
}

#define cmd(code, ...) do { \
	const uint32_t params[] = {0, __VA_ARGS__}; \
	request(code, params + 1, COUNT(params) - 1); \
} while (0)

static void payload(const void *p, size_t n)
{
	send_header(n, 2);
	send_bytes(p, n);
}

static void read_bytes(uint8_t *p, size_t n)
{
	while (n) {
		ssize_t got = read(host, p, n);
		assert(got > 0);
		p += got;
		n -= got;
	}
}

static size_t packet(uint16_t type, uint16_t code)
{
	uint8_t h[12];
	read_bytes(h, 12);
	assert(u16(h + 4) == type && u16(h + 6) == code && u32(h + 8) == tx);
	size_t n = u32(h) - 12;
	assert(n <= sizeof(buffer));
	read_bytes(buffer, n);
	return n;
}

static size_t dataset(void)
{
	return packet(2, command);
}

static void response(uint16_t code)
{
	assert(packet(3, code) == 0);
}

static size_t ascii(uint8_t *p, const char *name)
{
	size_t len = strlen(name) + 1;
	p[0] = len;
	for (size_t i = 0; i < len; i++) {
		p[1 + 2 * i] = name[i];
		p[2 + 2 * i] = 0;
	}
	return 1 + 2 * len;
}

static const uint8_t unicode[] = {
	9, 'B',0, 0xfc,0, 0x3d,0xd8, 0xda,0xdc, '.',0, 'c',0, 'b',0, 'z',0, 0,0
};

static uint32_t create(uint32_t parent, const char *name, uint16_t fmt,
                       uint32_t size, uint16_t expected)
{
	uint8_t info[1024] = {0};
	store32(info, STORE);
	store32(info + 4, fmt);
	store32(info + 8, size);
	store32(info + 38, parent);
	size_t n = ascii(info + 52, name);
	cmd(0x100c, STORE, parent);
	payload(info, 52 + n + 3);
	if (expected != OK) {
		response(expected);
		return 0;
	}
	assert(packet(3, OK) == 12);
	assert(u32(buffer) == STORE && u32(buffer + 4) == (parent == ALL ? 0 : parent));
	assert(u32(buffer + 8) != 0);
	return u32(buffer + 8);
}

static void test_session(int dir)
{
	cmd(0x1001);
	assert(dataset() > 100);
	assert(u16(buffer) == 100 && u32(buffer + 2) == 6 && u16(buffer + 6) == 100);
	size_t off = 11 + 2 * buffer[8];
	assert(u32(buffer + off) == 20);
	for (size_t i = 0; i < COUNT(operations); i++)
		assert(u16(buffer + off + 4 + 2 * i) == operations[i]);
	response(OK);
	cmd(0x1004);
	response(0x2003);
	cmd(0x1002, 7);
	response(OK);
	cmd(0x1002, 8);
	assert(packet(3, 0x201e) == 4 && u32(buffer) == 7);
	cmd(0x1004);
	assert(dataset() == 8 && u32(buffer) == 1 && u32(buffer + 4) == STORE);
	response(OK);
	struct statvfs st;
	assert(!fstatvfs(dir, &st));
	cmd(0x1005, STORE);
	assert(dataset() > 26 && u16(buffer + 2) == 2);
	uint64_t total = u32(buffer + 6) | (uint64_t)u32(buffer + 10) << 32;
	uint64_t avail = u32(buffer + 14) | (uint64_t)u32(buffer + 18) << 32;
	assert(total == (uint64_t)st.f_blocks * st.f_frsize && avail && avail <= total);
	response(OK);
	cmd(0x1005, 123);
	response(BAD_STORE);
	uint8_t name[64];
	size_t n = ascii(name, "Tolino Vision 5");
	cmd(0x1014, 0xd402);
	assert(dataset() == n * 2 + 6 && u16(buffer) == 0xd402 && !buffer[4]);
	assert(!memcmp(buffer + 5, name, n) && !memcmp(buffer + 5 + n, name, n));
	response(OK);
	cmd(0x1015, 0xd402);
	assert(dataset() == n && !memcmp(buffer, name, n));
	response(OK);
	cmd(0x1007, ALL, 0, 0);
	assert(dataset() == 4 && !u32(buffer)); // .adds and symlinks hidden
	response(OK);
	cmd(0x7777);
	response(UNSUPPORTED);
}

static void test_props(uint32_t folder, uint32_t file)
{
	cmd(0x9801, 0x3000);
	assert(dataset() == 4 + 2 * COUNT(properties));
	assert(u32(buffer) == COUNT(properties));
	response(OK);
	cmd(0x9802, 0xdc07, 0x3000);
	assert(dataset() == 11 && u16(buffer) == 0xdc07 && u16(buffer + 2) == 0xffff);
	assert(buffer[4] && !buffer[5]);
	response(OK);
	cmd(0x9803, file, 0xdc04);
	assert(dataset() == 8 && u32(buffer) == sizeof(book) && !u32(buffer + 4));
	response(OK);
	cmd(0x9805, ALL, 0, ALL, 0, 0);
	assert(dataset() > 100 && u32(buffer) == 2 * COUNT(properties));
	response(OK);
	cmd(0x9805, folder, 0x3000, 0xdc0b, 0, 1);
	assert(dataset() == 16 && u32(buffer) == 1 && u32(buffer + 4) == file);
	assert(u16(buffer + 8) == 0xdc0b && u16(buffer + 10) == 6 && u32(buffer + 12) == folder);
	response(OK);
	cmd(0x9805, 0, 0, 0xdc02, 0, 1);
	assert(dataset() == 14 && u32(buffer + 4) == folder && u16(buffer + 12) == 0x3001);
	response(OK);
	cmd(0x9803, file, 0xbeef);
	response(BAD_PROP);
	cmd(0x9804, file, 0xdc07);
	payload(unicode, sizeof(unicode));
	response(OK);
	cmd(0x9803, file, 0xdc07);
	assert(dataset() == sizeof(unicode) && !memcmp(buffer, unicode, sizeof(unicode)));
	response(OK);
}

static void test_books(int dir)
{
	uint32_t folder = create(ALL, "Books", 0x3001, 0, OK);
	uint32_t file = create(folder, "title.cbz", 0x3000, sizeof(book), OK);
	for (size_t i = 0; i < sizeof(book); i++)
		book[i] = (i * 37 + i / 251) & 255;
	cmd(0x100d);
	payload(book, sizeof(book));
	response(OK);
	cmd(0x1006, STORE, 0, 0);
	assert(packet(3, OK) == 4 && u32(buffer) == 2);
	cmd(0x1007, STORE, 0, ALL);
	assert(dataset() == 8 && u32(buffer) == 1 && u32(buffer + 4) == folder);
	response(OK);
	cmd(0x1007, STORE, 0x3000, folder);
	assert(dataset() == 8 && u32(buffer + 4) == file);
	response(OK);
	cmd(0x1008, file);
	assert(dataset() > 72 && u32(buffer) == STORE && u16(buffer + 4) == 0x3000);
	assert(u32(buffer + 8) == sizeof(book) && u32(buffer + 38) == folder);
	uint8_t name[64];
	size_t n = ascii(name, "title.cbz");
	assert(!memcmp(buffer + 52, name, n));
	response(OK);
	cmd(0x1009, file);
	assert(dataset() == sizeof(book) && !memcmp(buffer, book, sizeof(book)));
	response(OK);
	cmd(0x101b, file, 74811, 190000);
	assert(dataset() == 190000 && !memcmp(buffer, book + 74811, 190000));
	assert(packet(3, OK) == 4 && u32(buffer) == 190000);
	cmd(0x101b, file, sizeof(book) - 5, ALL);
	assert(dataset() == 5 && !memcmp(buffer, book + sizeof(book) - 5, 5));
	assert(packet(3, OK) == 4 && u32(buffer) == 5);
	create(folder, "title.cbz", 0x3000, 0, DENIED);
	test_props(folder, file);
	int fd = openat(dir, "Books/B\xc3\xbc\xf0\x9f\x93\x9a.cbz", O_RDONLY);
	assert(fd >= 0);
	assert(read(fd, buffer, sizeof(buffer)) == (ssize_t)sizeof(book));
	assert(!memcmp(buffer, book, sizeof(book)));
	close(fd);

	// Rebuild the index from disk and obtain fresh handles. Verify that
	// renaming the parent preserves an existing child's handle.
	cmd(0x1003);
	response(OK);
	cmd(0x1002, 9);
	response(OK);
	cmd(0x1007, STORE, 0x3001, ALL);
	assert(dataset() == 8 && u32(buffer) == 1);
	folder = u32(buffer + 4);
	response(OK);
	cmd(0x1007, STORE, 0, folder);
	assert(dataset() == 8 && u32(buffer) == 1);
	file = u32(buffer + 4);
	response(OK);
	cmd(0x1008, file);
	assert(dataset() > 52 + sizeof(unicode) && !memcmp(buffer + 52, unicode, sizeof(unicode)));
	response(OK);
	cmd(0x9804, folder, 0xdc07);
	payload(name, ascii(name, "Comics"));
	response(OK);
	cmd(0x1009, file);
	assert(dataset() == sizeof(book) && !memcmp(buffer, book, sizeof(book)));
	response(OK);

	const char *invalid[] = { ".", "..", "x..y", "../escape", "/x", "x/y", "x\\y", ".adds", ".ADDS", ".adds." };
	for (size_t i = 0; i < COUNT(invalid); i++) {
		create(ALL, invalid[i], 0x3001, 0, BAD_PARAM);
		cmd(0x9804, file, 0xdc07);
		payload(name, ascii(name, invalid[i]));
		response(BAD_VALUE);
	}
	cmd(0x9804, file, 0xdc07);
	payload((uint8_t[]){ 3, 'x', 0, 0, 0 }, 5); // truncated UTF-16
	response(BAD_VALUE);
	create(file, "child", 0x3000, 1, BAD_PARENT);
	cmd(0x100b, file);
	response(OK);
	cmd(0x1008, file);
	response(BAD_HANDLE);
	file = create(folder, "empty", 0x3000, 0, OK);
	cmd(0x100d);
	payload(NULL, 0);
	response(OK);
	cmd(0x1009, file);
	assert(!dataset());
	response(OK);
	cmd(0x100b, folder);
	response(OK);
	assert(vacant(dir, "Books") && vacant(dir, "Comics"));
}

static void test_disconnect(int dir)
{
	cmd(0x100d);
	payload(book, 11);
	response(NO_INFO);
	create(ALL, "incomplete", 0x3000, 12, OK);
	cmd(0x100d);
	payload(book, 11);
	response(INCOMPLETE);
	assert(vacant(dir, "incomplete"));
	cmd(0x1003);
	response(OK);
	cmd(0x1002, 11);
	response(OK);
	create(ALL, "interrupted", 0x3000, sizeof(book), OK);
	cmd(0x100d);
	send_header(sizeof(book), 2);
	send_bytes(book, 170000);
	disconnect_host();
	assert(vacant(dir, "interrupted"));
	connect_host(dir);
	cmd(0x1004);
	response(NO_SESSION);
	cmd(0x1002, 12);
	response(OK);
	cmd(0x1007, STORE, 0, 0);
	assert(dataset() == 4 && !u32(buffer));
	response(OK);
}

int main(void)
{
	alarm(30);
	char path[] = "/tmp/mtp-test-XXXXXX";
	assert(mkdtemp(path));
	int dir = open(path, O_RDONLY | O_DIRECTORY);
	assert(dir >= 0);
	assert(!mkdirat(dir, ".adds", 0700));
	assert(!symlinkat(".adds", dir, "link"));
	connect_host(dir);
	test_session(dir);
	test_books(dir);
	test_disconnect(dir);

	// Replace a known folder with a link after enumeration.
	uint32_t h = create(ALL, "swap", 0x3001, 0, OK);
	assert(!unlinkat(dir, "swap", AT_REMOVEDIR));
	assert(!symlinkat(".adds", dir, "swap"));
	create(h, "forbidden", 0x3001, 0, BAD_PARENT);
	assert(vacant(dir, ".adds/forbidden"));
	disconnect_host();
	assert(!unlinkat(dir, "swap", 0));
	assert(!unlinkat(dir, "link", 0));
	assert(!unlinkat(dir, ".adds", AT_REMOVEDIR));
	close(dir);
	assert(!rmdir(path)); // no orphaned upload files
	puts("MTP responder tests passed");
	return 0;
}
