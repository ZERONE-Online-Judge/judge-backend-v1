"""Untrusted upload routes must reject metadata bombs before ZipFile."""
import io
import struct
import zipfile

import pytest

from app.services import editor_judging, problem_archive, testcase_zip, upload_limits
from app.services.errors import AppError
from tests.test_zip_safety import archive, zip64


@pytest.mark.parametrize("gate", ["package", "testcase", "editor_snapshot"])
@pytest.mark.parametrize("kind", ["understated_count", "zip64_count", "zip64_size", "nul"])
def test_upload_metadata_is_bounded_before_zipinfo(monkeypatch, gate, kind):
    limit = 2102 if gate == "editor_snapshot" else 2
    if kind == "understated_count":
        data = bytearray(archive(tuple(str(i) for i in range(limit + 1))))
        struct.pack_into("<HH", data, len(data) - 22 + 8, 1, 1)
    elif kind == "nul":
        data = bytearray(archive(("name",)))
        data[data.index(b"PK\x01\x02") + 47] = 0
    else:
        data = zip64(archive(), count=limit + 1 if kind == "zip64_count" else 2,
                     directory_size=30_000_000 if kind == "zip64_size" else None,
                     declared32_count=1)
    monkeypatch.setattr(problem_archive, "MAX_ENTRIES", 2)
    monkeypatch.setattr(upload_limits, "TESTCASE_ZIP_MAX_ENTRIES", 2)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **kw: pytest.fail("Allocating parser reached"))
    with pytest.raises(AppError) as error:
        if gate == "package":
            with problem_archive.read_archive(io.BytesIO(data)):
                pytest.fail("Invalid package yielded")
        elif gate == "testcase":
            with testcase_zip.staged_testcase_zip(io.BytesIO(data), "contest", "problem"):
                pytest.fail("Invalid testcases yielded")
        else:
            editor_judging.create("nobody@example.test", io.BytesIO(data), "fingerprint")
    assert error.value.status_code == 422
