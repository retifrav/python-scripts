import collections
import stat
import struct
import sys
import zipfile

HOSTS = {0: "FAT", 3: "Unix", 10: "NTFS", 11: "VFAT", 19: "OSX"}
EXTRA_NAMES = {
    0x0001: "Zip64",
    0x000A: "NTFS-times",
    0x5455: "UT-times",
    0x5855: "old-InfoZIP-Unix",
    0x7855: "Ux-uid/gid",
    0x7875: "ux-uid/gid",
    0x7075: "Unicode-path",
    0xCAFE: "JAR-marker",
}
METHODS = {0: "store", 8: "deflate", 9: "deflate64", 12: "bzip2", 14: "lzma", 93: "zstd", 95: "xz"}


def extra_ids(raw: bytes) -> str:
    ids, i = [], 0
    while i + 4 <= len(raw):
        hid, size = struct.unpack_from("<HH", raw, i)
        ids.append(EXTRA_NAMES.get(hid, f"0x{hid:04x}"))
        i += 4 + size
    return ",".join(ids) or "-"


def version(v: int) -> str:
    return f"{v // 10}.{v % 10}"


def fingerprint(path: str) -> None:
    groups = collections.Counter()
    with zipfile.ZipFile(path) as zf, open(path, "rb") as fh:
        for zi in zf.infolist():
            fh.seek(zi.header_offset)
            local = fh.read(30)
            (_, needed_raw, lflags, _, _, _, _, _, _, nlen, xlen) = struct.unpack("<IHHHHHIIIHH", local)
            fh.seek(nlen, 1)
            local_extra = fh.read(xlen)
            unix_mode = zi.external_attr >> 16
            kind = "dir " if zi.filename.endswith("/") else "file"
            if stat.S_ISLNK(unix_mode):
                kind = "link"
            mode_s = f"{unix_mode:06o} ({stat.filemode(unix_mode)})" if unix_mode else "0 (none)"
            row = (
                kind,
                f"{version(zi.create_version)} {HOSTS.get(zi.create_system, zi.create_system)}",
                f"{version(needed_raw & 0xFF)} {HOSTS.get(needed_raw >> 8, needed_raw >> 8)}",
                f"0x{zi.flag_bits:04x}",
                METHODS.get(zi.compress_type, str(zi.compress_type)),
                mode_s,
                f"0x{zi.external_attr & 0xFFFF:02x}",
                extra_ids(local_extra),
                extra_ids(zi.extra),
            )
            groups[row] += 1
    print(f"--- {path}")
    print("count kind  made-by     needed      flags  method   unix-mode            dos   local-extra / central-extra")
    for row, n in sorted(groups.items()):
        print(f"{n:5} {row[0]}  {row[1]:<11} {row[2]:<11} {row[3]} {row[4]:<8} {row[5]:<20} {row[6]:<5} {row[7]} / {row[8]}")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        fingerprint(arg)
