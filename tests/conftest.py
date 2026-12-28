"""Fixtures shared by every test."""

import pytest

from zotero_mcp import s2_pacing


@pytest.fixture(autouse=True)
def _no_semantic_scholar_pacing(tmp_path, monkeypatch):
    """Keep tests off the real slot file, and stop them waiting for a slot."""
    monkeypatch.setattr(s2_pacing, "SLOT_FILE", tmp_path / "next-request")
    monkeypatch.setattr(s2_pacing, "INTERVAL", 0.0)
    monkeypatch.setattr(s2_pacing, "_next_free", 0.0)
