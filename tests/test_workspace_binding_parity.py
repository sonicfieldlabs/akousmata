"""The workspace binding cases every Listening Stack owner reads the same way.

The table in tests/fixtures/workspace-binding-cases.json is identical in each owner that reads the
binding headers; change it in all of them together.
"""

import json
from pathlib import Path

import pytest

from akousmata_app.server import _compat_header


def read(headers):
    return (
        _compat_header(headers, "x-khipu-workspace", "x-telar-workspace", "x-centaur-workspace"),
        _compat_header(headers, "x-khipu-generation", "x-telar-generation", "x-centaur-generation"),
    )


CASES = json.loads((Path(__file__).parent / "fixtures" / "workspace-binding-cases.json").read_text())["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_workspace_binding_parity(case):
    try:
        got = list(read(case["headers"]))
    except ValueError:
        got = "conflict"
    assert got == case["expect"]
