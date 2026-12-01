"""Optional cross-repository check. Skipped unless LAKEFORGE_ROOT is set."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.lakeforge_live


@pytest.mark.skipif(not os.environ.get("LAKEFORGE_ROOT"), reason="LAKEFORGE_ROOT is not set")
def test_local_lakeforge_interface_still_matches_vendored_copy() -> None:
    root = Path(os.environ["LAKEFORGE_ROOT"])
    vendored = Path(__file__).resolve().parents[2] / "contracts" / "lakeforge" / "interface.json"
    producer = root / "forgeflow" / "interface.json"
    assert producer.is_file()
    assert producer.read_text(encoding="utf-8") == vendored.read_text(encoding="utf-8")
