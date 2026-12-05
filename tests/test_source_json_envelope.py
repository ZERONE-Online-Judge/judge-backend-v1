"""Decoded source limits must fit through their escaped JSON envelope."""
import json
from pathlib import Path
import re

import pytest

from app.source_limits import MAX_SOURCE_BYTES
from tests.test_contest_permissions import client, context


@pytest.mark.parametrize("character", ["\0", "\\", '"'])
def test_valid_byte_limit_source_with_json_escapes_is_admitted(context, character):
    source = character * MAX_SOURCE_BYTES
    body = json.dumps({"language": "cpp17", "source_code": source}).encode()
    assert len(source.encode()) == MAX_SOURCE_BYTES
    assert len(body) <= 6 * MAX_SOURCE_BYTES + 128
    c = context
    url = c["prefix"] + f"/problems/{c['problem'].problem_id}/test-submissions"
    response = client.post(url, headers={**c["tokens"]["problem_author"], "content-type": "application/json"},
                           content=body)
    assert response.status_code == 200, response.text


def test_participant_and_mock_proxy_envelope_fits_worst_case_source_json():
    config = (Path(__file__).parents[1] / "deploy/nginx/default.conf").read_text()
    location = re.search(r"location ~ \^/api/contests/\[\^/\]\+/problems/\[\^/\]\+/\(submissions\|mock-submissions\)\$ \{(.*?)\n  \}",
                         config, re.S)
    assert location
    cap = int(re.search(r"client_max_body_size (\d+)m;", location[1])[1]) * 1024**2
    worst = json.dumps({"language": "typescript", "source_code": "\0" * MAX_SOURCE_BYTES}).encode()
    assert cap >= len(worst)
