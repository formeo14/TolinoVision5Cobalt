// MTP 1.0 responder for the Android f_mtp misc device. One host, one store.
#define _GNU_SOURCE
#define _FILE_OFFSET_BITS 64
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <time.h>
#include <unistd.h>

enum {
	DEVICE_INFO = 0x1001, OPEN_SESSION, CLOSE_SESSION, STORAGE_IDS, STORAGE_INFO,
	NUM_OBJECTS, HANDLES, OBJECT_INFO, GET_OBJECT, DELETE_OBJECT = 0x100b,
	SEND_INFO, SEND_OBJECT, DEVICE_DESC = 0x1014, DEVICE_VALUE, PARTIAL = 0x101b,
	PROPS = 0x9801, PROP_DESC, PROP_VALUE, SET_PROP, PROP_LIST,
};
enum {
	OK = 0x2001, ERROR, NO_SESSION, UNSUPPORTED = 0x2005, INCOMPLETE = 0x2007,
	BAD_STORE, BAD_HANDLE, BAD_DEVICE_PROP, BAD_FORMAT, FULL, DENIED = 0x200f,
	NO_INFO = 0x2015, BAD_PARENT = 0x201a, BAD_PARAM = 0x201d, ALREADY_OPEN,
	BAD_PROP = 0xa801, BAD_VALUE = 0xa803, BAD_GROUP = 0xa807, BAD_DEPTH = 0xa808,
};
enum {
	STORE = 0x10001, FILE_FMT = 0x3000, FOLDER = 0x3001, FRIENDLY = 0xd402,
	COMMAND = 1, DATA, RESPONSE, HEADER = 12, MAX_DEPTH = 64,
};
#define ALL UINT32_MAX
#define COUNT(a) (sizeof(a) / sizeof((a)[0]))
#define TEMP_PREFIX ".mtp-part-"
static const char friendly[] = "Tolino Vision 5";
static const uint16_t operations[] = {
	DEVICE_INFO, OPEN_SESSION, CLOSE_SESSION, STORAGE_IDS, STORAGE_INFO,
	NUM_OBJECTS, HANDLES, OBJECT_INFO, GET_OBJECT, DELETE_OBJECT, SEND_INFO,
	SEND_OBJECT, DEVICE_DESC, DEVICE_VALUE, PARTIAL, PROPS, PROP_DESC,
	PROP_VALUE, SET_PROP, PROP_LIST
};
static const uint16_t formats[] = { FILE_FMT, FOLDER };

// Android include/linux/usb/f_mtp.h. The stock E70K00 ioctl handler compares
// against 0x40204d04. A single ioctl keeps intermediate writes from sending
// short packets or ZLPs in the middle of a multi-buffer data phase.
struct mtp_file_range {
	int fd;
	int64_t offset, length;
	uint16_t command;
	uint32_t transaction_id;
};
#define SEND_FILE_WITH_HEADER _IOW('M', 4, struct mtp_file_range)
#ifdef __arm__
_Static_assert(SEND_FILE_WITH_HEADER == 0x40204d04, "f_mtp ABI");
#endif

static volatile sig_atomic_t stopping;
static int usb, root;
static bool gadget;
static uint32_t session, tid, args[5], reply[3];
static unsigned nreply;
static uint16_t op;
// The stock mtp_read rejects requests above 0x4000 bytes. Aggregate them
// before writing to FAT, keeping filesystem I/O at 128 KiB.
static uint8_t bulk[16384], io[128 * 1024];
static size_t pos, end;

static uint16_t u16(const uint8_t *p)
{
	return p[0] | p[1] << 8;
}

static uint32_t u32(const uint8_t *p)
{
	return u16(p) | (uint32_t)u16(p + 2) << 16;
}

static void store32(uint8_t *p, uint32_t v)
{
	for (unsigned i = 0; i < 4; i++)
		p[i] = v >> (8 * i);
}

static void header(uint8_t *p, uint32_t size, uint16_t type, uint16_t code)
{
	store32(p, size);
	store32(p + 4, type | (uint32_t)code << 16);
	store32(p + 8, tid);
}

static bool write_all(int fd, const uint8_t *p, size_t n)
{
	while (n && !stopping) {
		ssize_t r = write(fd, p, n);
		if (r <= 0)
			return false;
		p += r;
		n -= r;
	}
	return !n;
}

// Always offer a full OUT request, even for a 12-byte header. The next
// bytes in that request may already be the first part of the file.
static bool receive(uint8_t *p, size_t n)
{
	while (n && !stopping) {
		if (pos == end) {
			ssize_t r = read(usb, bulk, sizeof(bulk));
			if (r <= 0)
				return false;
			pos = 0;
			end = r;
		}
		size_t take = n < end - pos ? n : end - pos;
		memcpy(p, bulk + pos, take);
		pos += take;
		p += take;
		n -= take;
	}
	return !n;
}

// Metadata is a single USB write. Reserve space for the header up front.
static struct {
	uint8_t *p;
	size_t len, cap;
	bool failed;
} data;

static void put(uint64_t value, unsigned bytes)
{
	if (data.failed)
		return;
	if (data.len + bytes > data.cap) {
		size_t cap = data.cap ? 2 * data.cap : 1024;
		uint8_t *p = cap <= 32 * 1024 * 1024 ? realloc(data.p, cap) : NULL;
		if (!p) {
			data.failed = true;
			return;
		}
		data.p = p;
		data.cap = cap;
	}
	for (unsigned i = 0; i < bytes; i++, value >>= 8)
		data.p[data.len++] = value;
}

static void array(const uint16_t *values, size_t count)
{
	put(count, 4);
	for (size_t i = 0; i < count; i++)
		put(values[i], 2);
}

// MTP strings count UTF-16 units, including the terminator. The mount uses
// UTF-8. Reject unrepresentable names instead of silently truncating them.
static bool encode(const char *s, bool emit)
{
	const uint8_t *p = (const uint8_t *)s;
	size_t at = data.len;
	unsigned units = 0;
	if (emit)
		put(0, 1);
	while (*p) {
		uint32_t c = *p++;
		if (c >= 128) {
			if (c < 0xc2 || c > 0xf4)
				return false;
			unsigned n = c < 0xe0 ? 1 : c < 0xf0 ? 2 : 3;
			c &= 0x7f >> (n + 1);
			for (unsigned i = 0; i < n; i++) {
				if ((*p & 0xc0) != 0x80)
					return false;
				c = c << 6 | (*p++ & 63);
			}
			if ((n == 2 && c < 0x800) || (n == 3 && c < 0x10000) ||
			    (c >= 0xd800 && c <= 0xdfff) || c > 0x10ffff)
				return false;
		}
		if (c >= 0x10000) {
			c -= 0x10000;
			if (emit)
				put(0xd800 + (c >> 10), 2);
			units++;
			c = 0xdc00 + (c & 1023);
		}
		if (++units > 254)
			return false;
		if (emit)
			put(c, 2);
	}
	if (emit && units && !data.failed) {
		data.p[at] = units + 1;
		put(0, 2);
	}
	return true;
}

static void string(const char *s)
{
	if (!encode(s, true))
		data.failed = true;
}

static bool allowed(const char *s)
{
	size_t n = strlen(s);
	if (!n || n > NAME_MAX || s[n-1] == '.' || s[n-1] == ' ' ||
	    !strcasecmp(s, ".adds") || !strncasecmp(s, TEMP_PREFIX, strlen(TEMP_PREFIX)) ||
	    strpbrk(s, "/\\:*?\"<>|"))
		return false;
	for (; *s; s++)
		if ((unsigned char)*s < 32)
			return false;
	return true;
}

static bool filename(const uint8_t *p, size_t len, char *name)
{
	if (!len || !p[0] || 1u + 2u * p[0] > len || u16(p + 2 * p[0] - 1))
		return false;
	unsigned units = *p++ - 1, n = 0;
	for (unsigned i = 0; i < units; i++) {
		uint32_t c = u16(p + i * 2);
		if (!c || (c >= 0xdc00 && c <= 0xdfff))
			return false;
		if (c >= 0xd800 && c < 0xdc00) {
			if (++i >= units)
				return false;
			uint32_t low = u16(p + i * 2);
			if (low < 0xdc00 || low > 0xdfff)
				return false;
			c = 0x10000 + (c - 0xd800) * 1024 + low - 0xdc00;
		}
		unsigned bytes = c < 128 ? 1 : c < 2048 ? 2 : c < 65536 ? 3 : 4;
		if (n + bytes > NAME_MAX)
			return false;
		n += bytes;
		for (unsigned j = 1; j < bytes; j++, c >>= 6)
			name[n-j] = 0x80 | (c & 63);
		name[n-bytes] = c | (bytes == 1 ? 0 : bytes == 2 ? 0xc0 : bytes == 3 ? 0xe0 : 0xf0);
	}
	name[n] = 0;
	return allowed(name) && !strstr(name, "..");
}

// Handles index a session snapshot. Names are individual components, never
// paths. Keep deleted slots vacant so a stale handle cannot target a new book.
struct object {
	char *name;
	uint32_t parent;
	uint16_t format, depth;
	uint64_t size;
	time_t modified;
};
static struct object *objects;
static uint32_t count, capacity, pending;

static struct object *lookup(uint32_t h)
{
	return h && h <= count && objects[h].name ? &objects[h] : NULL;
}

static void forget(uint32_t h)
{
	free(objects[h].name);
	objects[h].name = NULL;
}

static void reset(void)
{
	while (count)
		forget(count--);
	free(objects);
	objects = NULL;
	capacity = pending = session = 0;
}

static uint32_t add(uint32_t parent, const char *name, uint16_t format,
                    uint64_t size, time_t modified)
{
	if (count + 1 >= capacity) {
		uint32_t cap = capacity ? 2 * capacity : 256;
		struct object *p = cap <= 131072 ? realloc(objects, cap * sizeof(*p)) : NULL;
		if (!p)
			return 0;
		objects = p;
		capacity = cap;
	}
	char *copy = strdup(name);
	if (!copy)
		return 0;
	unsigned depth = parent ? objects[parent].depth + 1 : 1;
	objects[++count] = (struct object){ copy, parent, format, depth, size, modified };
	return count;
}

static bool scan(int fd, uint32_t parent)
{
	DIR *dir = fdopendir(fd);
	if (!dir) {
		close(fd);
		return false;
	}
	bool ok = true;
	while (ok && !stopping) {
		errno = 0;
		struct dirent *entry = readdir(dir);
		if (!entry) {
			ok = !errno;
			break;
		}
		const char *name = entry->d_name;
		struct stat st;
		if (!allowed(name) || !encode(name, false) ||
		    fstatat(fd, name, &st, AT_SYMLINK_NOFOLLOW) ||
		    !(S_ISREG(st.st_mode) || S_ISDIR(st.st_mode)))
			continue;
		bool folder = S_ISDIR(st.st_mode);
		uint32_t h = add(parent, name, folder ? FOLDER : FILE_FMT,
		                 folder ? 0 : st.st_size, st.st_mtime);
		if (!h)
			ok = false;
		else if (folder && objects[h].depth < MAX_DEPTH) {
			int child = openat(fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
			if (child >= 0)
				ok = scan(child, h);
		}
	}
	closedir(dir);
	return ok && !stopping;
}

// Linux 3.0 has no openat2. Walk from the pinned root with O_NOFOLLOW
// at every level, including after a concurrent change by a local app.
static int directory(uint32_t h)
{
	if (!h)
		return openat(root, ".", O_RDONLY | O_DIRECTORY);
	struct object *o = lookup(h);
	if (!o || o->format != FOLDER)
		return -1;
	int base = directory(o->parent);
	if (base < 0)
		return -1;
	int fd = openat(base, o->name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
	close(base);
	return fd;
}

static bool vacant(int dir, const char *name)
{
	struct stat st;
	return fstatat(dir, name, &st, AT_SYMLINK_NOFOLLOW) < 0 && errno == ENOENT;
}

static int remove_object(uint32_t h)
{
	struct object *o = lookup(h);
	if (!o)
		return BAD_HANDLE;
	if (o->format == FOLDER) {
		// Remove only indexed children. A protected or newly created entry
		// will prevent rmdir, rather than being silently removed as well.
		for (uint32_t i = h + 1; i <= count; i++)
			if (lookup(i) && objects[i].parent == h && remove_object(i) != OK)
				return DENIED;
	}
	int dir = directory(o->parent);
	if (dir < 0)
		return DENIED;
	int r = unlinkat(dir, o->name, o->format == FOLDER ? AT_REMOVEDIR : 0);
	close(dir);
	if (r)
		return DENIED;
	forget(h);
	return OK;
}

static int send_info(size_t len)
{
	char name[NAME_MAX + 1];
	if (len <= 52 || !filename(io + 52, len - 52, name))
		return BAD_PARAM;
	if (args[0] && args[0] != STORE)
		return BAD_STORE;
	uint32_t parent = args[1] == ALL ? 0 : args[1];
	if (parent && (!lookup(parent) || objects[parent].format != FOLDER ||
	               objects[parent].depth >= MAX_DEPTH))
		return BAD_PARENT;
	uint16_t format = u16(io + 4);
	if (format != FILE_FMT && format != FOLDER)
		return BAD_FORMAT;
	int dir = directory(parent);
	if (dir < 0)
		return BAD_PARENT;
	int result = DENIED;
	if (vacant(dir, name)) {
		uint32_t h = add(parent, name, format, format == FOLDER ? 0 : u32(io + 8), time(NULL));
		if (!h)
			result = FULL;
		else if (format == FOLDER && mkdirat(dir, name, 0755)) {
			result = errno == ENOSPC ? FULL : DENIED;
			forget(h);
		} else {
			if (format != FOLDER)
				pending = h;
			reply[0] = STORE;
			reply[1] = parent;
			reply[2] = h;
			nreply = 3;
			result = OK;
		}
	}
	close(dir);
	return result;
}

// Publish only a complete, synced book. Drain the data phase on local
// errors so the next command still begins on a container boundary.
static int upload(uint32_t bytes)
{
	uint32_t h = pending;
	pending = 0;
	struct object *o = lookup(h);
	int result = !o ? NO_INFO : o->size != bytes && o->size != ALL ? INCOMPLETE : OK;
	int dir = result == OK ? directory(o->parent) : -1;
	char tmp[64];
	snprintf(tmp, sizeof(tmp), TEMP_PREFIX "%08x-%08x", session, tid);
	int fd = dir < 0 ? -1 : openat(dir, tmp, O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW, 0644);
	if (result == OK && fd < 0)
		result = errno == ENOSPC ? FULL : DENIED;

	for (uint32_t left = bytes; left;) {
		size_t n = left < sizeof(io) ? left : sizeof(io);
		if (!receive(io, n)) {
			result = -1;
			break;
		}
		if (result == OK && !write_all(fd, io, n))
			result = errno == ENOSPC ? FULL : ERROR;
		left -= n;
	}
	if (fd >= 0) {
		if (result == OK && fsync(fd))
			result = ERROR;
		if (close(fd) && result == OK)
			result = ERROR;
		if (result == OK && (stopping || !vacant(dir, o->name) ||
		                     renameat(dir, tmp, dir, o->name)))
			result = DENIED;
		if (result != OK)
			unlinkat(dir, tmp, 0);
	}
	if (dir >= 0)
		close(dir);
	if (result == OK) {
		o->size = bytes;
		o->modified = time(NULL);
	} else if (h)
		forget(h);
	return result;
}

static bool send_file(int fd, uint32_t offset, uint32_t bytes)
{
	if (gadget && bytes) {
		struct mtp_file_range range = { fd, offset, bytes, op, tid };
		return ioctl(usb, SEND_FILE_WITH_HEADER, &range) == 0;
	}
	// Stream transport for socket peers, also handles empty data phases.
	if (lseek(fd, offset, SEEK_SET) < 0)
		return false;
	header(io, bytes + HEADER, DATA, op);
	size_t used = HEADER;
	do {
		size_t n = sizeof(io) - used;
		if (n > bytes)
			n = bytes;
		ssize_t r = read(fd, io + used, n);
		if (r < 0 || (!r && bytes) || !write_all(usb, io, used + r))
			return false;
		used = 0;
		bytes -= r;
	} while (bytes);
	return true;
}

static int download(struct object *o)
{
	if (!o || o->format == FOLDER)
		return BAD_HANDLE;
	int dir = directory(o->parent);
	if (dir < 0)
		return DENIED;
	int fd = openat(dir, o->name, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
	close(dir);
	if (fd < 0)
		return DENIED;
	struct stat st;
	int result = DENIED;
	if (!fstat(fd, &st) && S_ISREG(st.st_mode)) {
		uint32_t offset = op == PARTIAL ? args[1] : 0;
		uint64_t bytes = st.st_size > offset ? (uint64_t)st.st_size - offset : 0;
		if (op == PARTIAL) {
			if (bytes > args[2])
				bytes = args[2];
			reply[nreply++] = bytes;
		}
		result = bytes > ALL - HEADER ? 0xa809 : send_file(fd, offset, bytes) ? OK : -1;
	}
	close(fd);
	return result;
}

static void device_info(void)
{
	const uint16_t props[] = { FRIENDLY };
	put(100, 2); // PTP 1.0
	put(6, 4);   // Microsoft MTP
	put(100, 2);
	string("microsoft.com: 1.0;");
	put(0, 2);
	array(operations, COUNT(operations));
	put(0, 4); // events
	array(props, COUNT(props));
	put(0, 4); // capture formats
	array(formats, COUNT(formats));
	string("Tolino");
	string("Vision 5 (Cobalt)");
	string("1.0");
	string("vision5-ramtest");
}

static int storage_info(void)
{
	struct statvfs st;
	if (args[0] != STORE)
		return BAD_STORE;
	if (fstatvfs(root, &st))
		return ERROR;
	put(3, 2); // fixed RAM
	put(2, 2); // generic hierarchical
	put(0, 2); // read/write
	put((uint64_t)st.f_blocks * st.f_frsize, 8);
	put((uint64_t)st.f_bavail * st.f_frsize, 8);
	put(ALL, 4);
	string("Internal storage");
	string("onboard");
	return OK;
}

static void date(time_t t)
{
	char value[24];
	struct tm tm;
	if (gmtime_r(&t, &tm) && strftime(value, sizeof(value), "%Y%m%dT%H%M%SZ", &tm))
		string(value);
	else
		string("");
}

static void object_info(const struct object *o)
{
	put(STORE, 4);
	put(o->format, 2);
	put(0, 2);
	put(o->size, 4);
	put(0, 2); // no thumbnail
	for (unsigned i = 0; i < 6; i++)
		put(0, 4);
	put(o->parent, 4);
	put(o->format == FOLDER, 2);
	put(0, 4);
	put(0, 4);
	string(o->name);
	string("");
	date(o->modified);
	string("");
}

enum { UINT16 = 4, UINT32 = 6, UINT64 = 8, UINT128 = 10, STR = 0xffff };
enum { FILENAME = 0xdc07 };
struct property { uint16_t code, type; };
static const struct property properties[] = {
	{0xdc01, UINT32}, {0xdc02, UINT16}, {0xdc03, UINT16}, {0xdc04, UINT64},
	{FILENAME, STR}, {0xdc09, STR}, {0xdc0b, UINT32}, {0xdc41, UINT128}, {0xdc44, STR}
};

static const struct property *property(uint32_t code)
{
	for (size_t i = 0; i < COUNT(properties); i++)
		if (properties[i].code == code)
			return &properties[i];
	return NULL;
}

static void value(const struct property *p, const struct object *o)
{
	if (!o) {
		put(0, p->type == STR ? 1 : 1u << (p->type / 2 - 1));
		return;
	}
	switch (p->code) {
	case 0xdc01: put(STORE, 4); break;
	case 0xdc02: put(o->format, 2); break;
	case 0xdc03: put(0, 2); break;
	case 0xdc04: put(o->size, 8); break;
	case FILENAME: case 0xdc44: string(o->name); break;
	case 0xdc09: date(o->modified); break;
	case 0xdc0b: put(o->parent, 4); break;
	case 0xdc41: {
		// FAT inodes can change on remount. Derive a reproducible ID
		// from the components, independent of enumeration order.
		uint64_t id = 14695981039346656037ULL;
		for (; o; o = lookup(o->parent)) {
			for (const unsigned char *s = (const unsigned char *)o->name; *s; s++)
				id = (id ^ *s) * 1099511628211ULL;
			id *= 1099511628211ULL;
		}
		put(id, 8);
		put(STORE, 8);
		break;
	}
	}
}

static int rename_object(struct object *o, size_t len)
{
	char name[NAME_MAX + 1];
	if (!o)
		return BAD_HANDLE;
	if (args[1] != FILENAME)
		return BAD_PROP;
	if (!filename(io, len, name))
		return BAD_VALUE;
	if (!strcmp(o->name, name))
		return OK;
	int dir = directory(o->parent);
	if (dir < 0)
		return DENIED;
	char *copy = strdup(name);
	int result = DENIED;
	if (copy && vacant(dir, name) && !renameat(dir, o->name, dir, name)) {
		free(o->name);
		o->name = copy;
		result = OK;
	} else
		free(copy);
	close(dir);
	return result;
}

static int enumerate(void)
{
	bool list = op == PROP_LIST;
	uint32_t target = list ? args[0] : args[2], format = args[1];
	if (format && format != FILE_FMT && format != FOLDER)
		return BAD_FORMAT;
	if (list) {
		if (target && target != ALL && !lookup(target))
			return BAD_HANDLE;
		if (!args[2])
			return BAD_GROUP;
		if (args[2] != ALL && !property(args[2]))
			return BAD_PROP;
		if (args[4] > 1 && args[4] != ALL)
			return BAD_DEPTH;
	} else {
		if (args[0] != STORE && args[0] != ALL)
			return BAD_STORE;
		if (target && target != ALL && (!lookup(target) || objects[target].format != FOLDER))
			return BAD_PARENT;
	}

	uint32_t n = 0;
	if (op != NUM_OBJECTS)
		put(0, 4);
	for (uint32_t i = 1; i <= count; i++) {
		struct object *o = lookup(i);
		if (!o || (format && o->format != format))
			continue;
		if (!list) {
			// GetObjectHandles: zero means the entire store, ALL the root.
			if (target && o->parent != (target == ALL ? 0 : target))
				continue;
			if (op == HANDLES)
				put(i, 4);
			n++;
			continue;
		}
		// GetObjectPropList: zero denotes the virtual root, ALL every object.
		if (target != ALL) {
			uint32_t ancestor = i;
			for (uint32_t depth = 0; ancestor && ancestor != target && depth < args[4]; depth++)
				ancestor = objects[ancestor].parent;
			if (ancestor != target)
				continue;
		}
		for (size_t j = 0; j < COUNT(properties); j++) {
			const struct property *p = &properties[j];
			if (args[2] != ALL && args[2] != p->code)
				continue;
			put(i, 4);
			put(p->code, 2);
			put(p->type, 2);
			value(p, o);
			n++;
		}
	}
	if (op == NUM_OBJECTS)
		reply[nreply++] = n;
	else if (!data.failed)
		store32(data.p + HEADER, n);
	return OK;
}

static int dispatch(void)
{
	if (pending && op != SEND_OBJECT) {
		forget(pending);
		pending = 0;
	}
	if (op == DEVICE_INFO) {
		device_info();
		return OK;
	}
	if (op == OPEN_SESSION) {
		if (!args[0])
			return BAD_PARAM;
		if (session) {
			reply[nreply++] = session;
			return ALREADY_OPEN;
		}
		int dir = directory(0);
		if (dir < 0 || !scan(dir, 0)) {
			reset();
			return ERROR;
		}
		session = args[0];
		return OK;
	}
	if (!session)
		return NO_SESSION;

	struct object *o = lookup(args[0]);
	const struct property *p;
	switch (op) {
	case CLOSE_SESSION:
		reset();
		break;
	case STORAGE_IDS:
		put(1, 4);
		put(STORE, 4);
		break;
	case STORAGE_INFO:
		return storage_info();
	case NUM_OBJECTS: case HANDLES: case PROP_LIST:
		return enumerate();
	case OBJECT_INFO:
		if (!o)
			return BAD_HANDLE;
		object_info(o);
		break;
	case GET_OBJECT: case PARTIAL:
		return download(o);
	case DELETE_OBJECT:
		if (args[1])
			return BAD_FORMAT;
		return remove_object(args[0]);
	case SEND_INFO: case SEND_OBJECT: case SET_PROP: {
		uint8_t h[HEADER];
		if (!receive(h, HEADER) || u32(h) < HEADER || u16(h + 4) != DATA ||
		    u16(h + 6) != op || u32(h + 8) != tid)
			return -1;
		uint32_t len = u32(h) - HEADER;
		if (op == SEND_OBJECT) {
			if (u32(h) == ALL && pending && objects[pending].size != ALL)
				len = objects[pending].size;
			return upload(len);
		}
		if (len > sizeof(io) || !receive(io, len))
			return -1;
		return op == SEND_INFO ? send_info(len) : rename_object(o, len);
	}
	case DEVICE_DESC: case DEVICE_VALUE:
		if (args[0] != FRIENDLY)
			return BAD_DEVICE_PROP;
		if (op == DEVICE_DESC) {
			put(FRIENDLY, 2);
			put(STR, 2);
			put(0, 1);
			string(friendly);
		}
		string(friendly);
		if (op == DEVICE_DESC)
			put(0, 1);
		break;
	case PROPS:
		put(COUNT(properties), 4);
		for (size_t i = 0; i < COUNT(properties); i++)
			put(properties[i].code, 2);
		break;
	case PROP_DESC:
		p = property(args[0]);
		if (!p)
			return BAD_PROP;
		put(p->code, 2);
		put(p->type, 2);
		put(p->code == FILENAME, 1);
		value(p, NULL);
		put(0, 4); // group
		put(0, 1); // form
		break;
	case PROP_VALUE:
		if (!o)
			return BAD_HANDLE;
		p = property(args[1]);
		if (!p)
			return BAD_PROP;
		value(p, o);
		break;
	default:
		return UNSUPPORTED;
	}
	return OK;
}

static bool transaction(void)
{
	uint8_t h[HEADER + sizeof(args)];
	if (!receive(h, HEADER))
		return false;
	uint32_t len = u32(h);
	if (len < HEADER || len > sizeof(h) || len % 4 || u16(h + 4) != COMMAND ||
	    !receive(h + HEADER, len - HEADER))
		return false;
	op = u16(h + 6);
	tid = u32(h + 8);
	memset(args, 0, sizeof(args));
	for (unsigned i = HEADER; i < len; i += 4)
		args[(i - HEADER) / 4] = u32(h + i);
	nreply = 0;
	data.len = HEADER;
	data.failed = false;
	int result = dispatch();
	if (result < 0)
		return false;
	if (data.failed)
		result = ERROR;
	if (result == OK && data.len > HEADER) {
		header(data.p, data.len, DATA, op);
		if (!write_all(usb, data.p, data.len))
			return false;
	}
	header(h, HEADER + 4 * nreply, RESPONSE, result);
	for (unsigned i = 0; i < nreply; i++)
		store32(h + HEADER + 4 * i, reply[i]);
	return write_all(usb, h, HEADER + 4 * nreply);
}

static void serve(int fd, int storage)
{
	struct stat st;
	usb = fd;
	root = storage;
	gadget = !fstat(fd, &st) && S_ISCHR(st.st_mode);
	pos = end = 0;
	while (!stopping && transaction())
		;
	reset();
	free(data.p);
	data.p = NULL;
	data.cap = 0;
}

#ifndef MTP_TEST
static void stop(int sig)
{
	(void)sig;
	stopping = 1;
}

int main(int argc, char **argv)
{
	if (argc != 3) {
		fprintf(stderr, "usage: mtp_daemon /dev/mtp_usb /mnt/onboard\n");
		return 2;
	}
	struct sigaction sa = { .sa_handler = stop };
	sigemptyset(&sa.sa_mask);
	sigaction(SIGTERM, &sa, NULL);
	sigaction(SIGINT, &sa, NULL);
	int storage = open(argv[2], O_RDONLY | O_DIRECTORY | O_NOFOLLOW);
	if (storage < 0) {
		perror(argv[2]);
		return 1;
	}
	while (!stopping) {
		int fd = open(argv[1], O_RDWR);
		if (fd >= 0) {
			serve(fd, storage);
			close(fd);
		}
		if (!stopping)
			sleep(1);
	}
	close(storage);
	return 0;
}
#endif
