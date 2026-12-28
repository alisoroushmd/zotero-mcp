"""Semantic Scholar allows one request per second across every process."""

import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import respx

from zotero_mcp import s2_pacing
from zotero_mcp.semantic_scholar_client import SemanticScholarClient

SOURCE = Path(s2_pacing.__file__).parents[1]
IMPORT = "import zotero_mcp.s2_pacing as p"


def test_waiting_requests_are_spaced(monkeypatch):
    monkeypatch.setattr(s2_pacing, "INTERVAL", 1.1)
    monkeypatch.setattr(s2_pacing.time, "time", lambda: 1000.0)
    assert [round(s2_pacing.reserve(), 3) for _ in range(3)] == [0.0, 1.1, 2.2]


def test_separate_processes_share_one_limit(tmp_path):
    code = (
        "import sys, time, pathlib; sys.path.insert(0, sys.argv[1]); IMPORT;"
        "p.SLOT_FILE = pathlib.Path(sys.argv[2]);"
        "print(*[time.time() + p.reserve() for _ in range(4)])"
    ).replace("IMPORT", IMPORT)
    args = [sys.executable, "-c", code, str(SOURCE), str(tmp_path / "slot")]
    running = [subprocess.Popen(args, stdout=subprocess.PIPE, text=True) for _ in range(3)]
    starts = sorted(float(t) for p in running for t in p.communicate()[0].split())
    assert len(starts) == 12
    assert min(b - a for a, b in zip(starts, starts[1:])) > 1.0


@pytest.mark.parametrize("content", ["junk", "", "nan", "9e99"])
def test_damaged_or_far_off_slot_does_not_block(content):
    s2_pacing.SLOT_FILE.write_text(content)
    assert s2_pacing.reserve() == 0


def test_unwritable_slot_file_still_paces_this_process(tmp_path, monkeypatch):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(s2_pacing, "SLOT_FILE", tmp_path / "file" / "slot")
    monkeypatch.setattr(s2_pacing, "INTERVAL", 1.1)
    s2_pacing.reserve()
    assert s2_pacing.reserve() > 1.0


@respx.mock
def test_every_attempt_waits_for_a_slot(monkeypatch):
    slots = []
    monkeypatch.setattr(s2_pacing, "pace", lambda: slots.append(1))
    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    respx.post(url__regex=r".*/recommendations/.*").mock(
        side_effect=[httpx.Response(429), httpx.Response(200, json={"recommendedPapers": []})]
    )
    SemanticScholarClient().get_recommendations(["10.1/seed"])
    assert len(slots) == 2
