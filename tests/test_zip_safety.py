"""Actual metadata is bounded before the allocating ZipFile parser runs."""
import io
import hashlib
import json
from pathlib import Path
import struct
import warnings
import zipfile

import pytest

from app.zip_safety import preflight_zip
import app.zip_safety as safety


def test_shared_source_matches_canonical_provenance():
    source = Path(safety.__file__)
    provenance = json.loads(source.with_suffix(".provenance.json").read_text())
    assert provenance["canonical_source"] == "zoj-core/zoj_judge_formats/zip_safety.py"
    assert hashlib.sha256(source.read_bytes()).hexdigest() == provenance["sha256"]


def archive(names=("a", "b"), *, prefix=b"", force_local_zip64=False):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as package:
        for name in names:
            if force_local_zip64:
                with package.open(name, "w", force_zip64=True) as entry:
                    entry.write(b"data")
            else:
                package.writestr(name, b"data")
    return prefix + output.getvalue()


def zip64(data, *, count=None, directory_size=None, declared32_count=None, extra=b""):
    end = list(struct.unpack("<4s4H2LH", data[-22:]))
    body = data[:-22]
    count = end[4] if count is None else count
    directory_size = end[5] if directory_size is None else directory_size
    record = struct.pack("<4sQ2H2L4Q", b"PK\x06\x06", 44 + len(extra), 45, 45, 0, 0,
                         count, count, directory_size, end[6]) + extra
    locator = struct.pack("<4sLQL", b"PK\x06\x07", 0, len(body), 1)
    if declared32_count is not None:
        end[3] = end[4] = declared32_count
    return body + record + locator + struct.pack("<4s4H2LH", *end)


def check(data, *, entries=2, metadata=2048):
    source = io.BytesIO(data)
    source.seek(3)
    preflight_zip(source, max_entries=entries, max_directory_bytes=metadata)
    assert source.tell() == 3


@pytest.mark.parametrize("count", [1, 2, 3])
def test_actual_count_below_at_and_above_limit(count):
    data = archive(tuple(str(index) for index in range(count)))
    if count <= 2:
        check(data)
    else:
        with pytest.raises(zipfile.BadZipFile):
            check(data)


@pytest.mark.parametrize("prefix", [b"", b"leading prefix" * 100])
@pytest.mark.parametrize("local64", [False, True])
def test_valid_prefix_and_local_zip64_files_remain_supported(prefix, local64):
    data = archive(prefix=prefix, force_local_zip64=local64)
    check(data)
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert package.read("a") == b"data"


def test_full_zip64_and_leading_prefix_remain_supported():
    data = zip64(archive())
    for prefix in (b"", b"prefix" * 100):
        check(prefix + data)
        with zipfile.ZipFile(io.BytesIO(prefix + data)) as package:
            assert package.read("b") == b"data"


def test_bounded_zip64_extensible_metadata_is_not_read_in_one_allocation():
    check(zip64(archive(), extra=b"x" * 32768))


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_directory_byte_boundary(delta):
    data = archive()
    actual_size = struct.unpack("<4s4H2LH", data[-22:])[5]
    if delta >= 0:
        check(data, metadata=actual_size + delta)
    else:
        with pytest.raises(zipfile.BadZipFile):
            check(data, metadata=actual_size + delta)


def test_ordinary_eocd_count_cannot_hide_actual_records():
    data = bytearray(archive(("a", "b", "c")))
    struct.pack_into("<HH", data, len(data) - 22 + 8, 1, 1)
    # ZipFile ignores the understated EOCD count and allocates all records.
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        assert len(package.infolist()) == 3
    with pytest.raises(zipfile.BadZipFile):
        check(data)


@pytest.mark.parametrize("count,size", [(20001, None), (2, 20_000_001)])
def test_zip64_cannot_override_ordinary_eocd_with_unbounded_metadata(count, size):
    data = zip64(archive(), count=count, directory_size=size, declared32_count=1)
    with pytest.raises(zipfile.BadZipFile):
        check(data)


@pytest.mark.parametrize("mutator", [
    lambda data: data[:-1],
    lambda data: data[:-22] + b"bad end record",
    lambda data: data.replace(b"PK\x01\x02", b"XXXX", 1),
])
def test_truncated_or_invalid_directory_is_rejected(mutator):
    with pytest.raises(zipfile.BadZipFile):
        check(mutator(archive()))


def test_nul_in_central_filename_is_rejected_before_zipinfo_truncates_it():
    data = bytearray(archive(("name",)))
    central = data.index(b"PK\x01\x02")
    data[central + 46 + 1] = 0
    with pytest.raises(zipfile.BadZipFile):
        check(data)


def test_duplicate_names_are_rejected_before_zipinfo_allocation():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        data = archive(("same", "same"))
    with pytest.raises(zipfile.BadZipFile):
        check(data)


def test_multiple_disk_archive_is_not_supported():
    data = bytearray(archive())
    struct.pack_into("<H", data, len(data) - 22 + 4, 1)
    with pytest.raises(zipfile.BadZipFile):
        check(data)


def test_oversized_directory_is_rejected_before_reading_its_body():
    data = bytearray(archive())
    struct.pack_into("<L", data, len(data) - 22 + 12, 200_000_000)
    class BoundedReads(io.BytesIO):
        def read(self, size=-1):
            assert 0 <= size <= 65_557
            return super().read(size)
    with pytest.raises(zipfile.BadZipFile):
        preflight_zip(BoundedReads(data), max_entries=2, max_directory_bytes=2048)


