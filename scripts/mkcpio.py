#!/usr/bin/env python3
"""Pack a gzip newc archive from a gen_init_cpio style list.

dir PATH MODE | file PATH MODE SOURCE | slink PATH TARGET | nod PATH MODE MAJOR MINOR

Owners are always root and times are zero, so the same input gives the same
archive on every machine and no root rights are needed for the device nodes.
"""
import gzip
import pathlib
import stat
import sys


def entry(name, mode, data=b"", inode=0, device=(0, 0)):
    encoded = name.encode() + b"\0"
    fields = (inode, mode, 0, 0, 1, 0, len(data), 0, 0, *device, len(encoded), 0)
    head = b"070701" + b"".join(b"%08X" % field for field in fields) + encoded
    head += b"\0" * (-len(head) % 4)
    return head + data + b"\0" * (-len(data) % 4)


def pack(entries):
    """entries: (path, mode with type bits, data, (major, minor))"""
    archive = b"".join(
        entry(path.strip("/"), mode, data, number, device)
        for number, (path, mode, data, device) in enumerate(entries, 1)
    )
    archive += entry("TRAILER!!!", 0)
    return gzip.compress(archive + b"\0" * (-len(archive) % 512), 9, mtime=0)


def parse(line):
    kind, path, *rest = line.split()
    if kind == "dir":
        return path, stat.S_IFDIR | int(rest[0], 8), b"", (0, 0)
    if kind == "file":
        return path, stat.S_IFREG | int(rest[0], 8), pathlib.Path(rest[1]).read_bytes(), (0, 0)
    if kind == "slink":
        return path, stat.S_IFLNK | 0o777, rest[0].encode(), (0, 0)
    if kind == "nod":
        return path, stat.S_IFCHR | int(rest[0], 8), b"", (int(rest[1]), int(rest[2]))
    raise ValueError(f"unknown entry: {line}")


def main():
    if len(sys.argv) != 3:
        sys.exit("usage: mkcpio.py LIST OUTPUT")
    lines = pathlib.Path(sys.argv[1]).read_text().splitlines()
    entries = [parse(line) for line in lines if line.strip() and not line.startswith("#")]
    pathlib.Path(sys.argv[2]).write_bytes(pack(entries))


if __name__ == "__main__":
    main()
