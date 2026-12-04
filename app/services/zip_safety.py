"""Bound ZIP directory parsing before ``ZipFile`` creates ``ZipInfo`` objects.

This is a metadata preflight, not a replacement for per-file, path, CRC or
expanded-content validation. Keep the standalone API/runtime copies identical.
"""
import struct
from zipfile import BadZipFile


_END = struct.Struct("<4s4H2LH")
_LOCATOR64 = struct.Struct("<4sLQL")
_END64 = struct.Struct("<4sQ2H2L4Q")
_CENTRAL = struct.Struct("<4s6H3L5H2L")
_TAIL_BYTES = _END.size + 65535


def _read_at(source, offset, size):
    if offset < 0:
        raise BadZipFile("Invalid ZIP directory offset")
    source.seek(offset)
    value = source.read(size)
    if len(value) != size:
        raise BadZipFile("Truncated ZIP directory")
    return value


def _directory(source, size, max_entries, max_directory_bytes):
    tail_start = max(0, size - _TAIL_BYTES)
    tail = _read_at(source, tail_start, size - tail_start)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < _END.size:
        raise BadZipFile("Missing ZIP end record")
    _, disk, start_disk, disk_count, count, directory_size, directory_offset, comment = _END.unpack_from(tail, offset)
    if len(tail) - offset != _END.size + comment:
        raise BadZipFile("Invalid ZIP end record length")
    end_at = tail_start + offset
    directory_end = end_at
    has_zip64 = False
    if end_at >= _LOCATOR64.size:
        locator_at = end_at - _LOCATOR64.size
        locator = _read_at(source, locator_at, _LOCATOR64.size)
        if locator.startswith(b"PK\x06\x07"):
            has_zip64 = True
            _, locator_disk, relative_at, disks = _LOCATOR64.unpack(locator)
            if locator_disk or disks != 1 or relative_at > locator_at - _END64.size:
                raise BadZipFile("Unsupported ZIP64 disk or offset")
            # ZIP64 can have a leading executable/sparse prefix. Try its
            # declared offset, then the fixed record immediately before the
            # locator, matching supported Python ZipFile prefix behavior.
            record_at = relative_at
            record = _read_at(source, record_at, _END64.size)
            if not record.startswith(b"PK\x06\x06"):
                record_at = locator_at - _END64.size
                record = _read_at(source, record_at, _END64.size)
            values = _END64.unpack(record)
            signature, record_size, _, _, disk, start_disk, disk_count, count, directory_size, directory_offset = values
            if (signature != b"PK\x06\x06" or record_size < 44
                    or record_at + 12 + record_size != locator_at
                    or directory_offset + directory_size != relative_at):
                raise BadZipFile("Invalid ZIP64 end record")
            directory_end = record_at
    if not has_zip64 and (count == 0xffff or disk_count == 0xffff
                          or directory_size == 0xffffffff or directory_offset == 0xffffffff):
        raise BadZipFile("Missing ZIP64 end record")
    if (disk or start_disk or disk_count != count or count > max_entries
            or directory_size > max_directory_bytes):
        raise BadZipFile("ZIP directory exceeds limits or uses multiple disks")
    directory_start = directory_end - directory_size
    # A prefix is valid, but a negative prefix would point outside the data.
    if directory_start < directory_offset or directory_start < 0:
        raise BadZipFile("Invalid ZIP directory bounds")
    return directory_start, directory_end, count


def preflight_zip(source, *, max_entries, max_directory_bytes):
    """Check actual central records using bounded reads and restore position.

    The caller applies its compressed-byte cap before this function. Count is
    checked against actual records as well as EOCD/ZIP64 declarations, because
    ZipFile reads until directory byte size regardless of the declared count.
    """
    if type(max_entries) is not int or max_entries < 0 or type(max_directory_bytes) is not int or max_directory_bytes < 0:
        raise ValueError("Invalid ZIP preflight limits")
    position = source.tell()
    try:
        source.seek(0, 2)
        start, end, declared_count = _directory(source, source.tell(), max_entries, max_directory_bytes)
        count = 0
        names = set()
        cursor = start
        while cursor < end:
            if count >= max_entries or end - cursor < _CENTRAL.size:
                raise BadZipFile("Too many or truncated ZIP directory records")
            fields = _CENTRAL.unpack(_read_at(source, cursor, _CENTRAL.size))
            if fields[0] != b"PK\x01\x02":
                raise BadZipFile("Invalid ZIP directory signature")
            name_size, extra_size, comment_size = fields[10:13]
            following = cursor + _CENTRAL.size + name_size + extra_size + comment_size
            if following > end:
                raise BadZipFile("Truncated ZIP directory entry")
            name_bytes = _read_at(source, cursor + _CENTRAL.size, name_size)
            try:
                name = name_bytes.decode("utf-8" if fields[3] & 0x800 else "cp437")
            except UnicodeError as error:
                raise BadZipFile("Invalid ZIP filename encoding") from error
            if not name or "\0" in name or name in names:
                raise BadZipFile("Empty, NUL or duplicate ZIP filename")
            names.add(name)
            count += 1
            cursor = following
        if cursor != end or count != declared_count:
            raise BadZipFile("ZIP directory entry count does not match")
    finally:
        source.seek(position)
