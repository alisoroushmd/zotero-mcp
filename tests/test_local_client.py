"""Tests for LocalClient — read operations via Zotero local API."""

from unittest.mock import patch

import httpx
import pytest
import respx

from zotero_mcp.local_client import LocalClient

LOCAL_BASE = "http://localhost:23119/api"


@respx.mock
def test_search_items_returns_summaries():
    """search_items returns formatted item summaries."""
    respx.get(f"{LOCAL_BASE}/users/0/items/top").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "key": "ABC123",
                    "version": 5,
                    "data": {
                        "key": "ABC123",
                        "version": 5,
                        "itemType": "journalArticle",
                        "title": "Test Paper",
                        "creators": [
                            {
                                "creatorType": "author",
                                "firstName": "John",
                                "lastName": "Doe",
                            }
                        ],
                        "date": "2024",
                        "DOI": "10.1234/test",
                        "collections": ["COL1"],
                        "tags": [{"tag": "oncology"}],
                    },
                }
            ],
        )
    )
    client = LocalClient(probe=False)
    results = client.search_items("test")
    assert len(results) == 1
    assert results[0]["key"] == "ABC123"
    assert results[0]["title"] == "Test Paper"
    assert results[0]["creators"] == "John Doe"
    assert results[0]["tags"] == ["oncology"]


@respx.mock
def test_get_item_json():
    """get_item returns full metadata as dict."""
    respx.get(f"{LOCAL_BASE}/users/0/items/ABC123").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "ABC123",
                "version": 5,
                "data": {
                    "key": "ABC123",
                    "version": 5,
                    "itemType": "journalArticle",
                    "title": "Test Paper",
                    "creators": [],
                    "date": "2024",
                    "DOI": "10.1234/test",
                },
            },
        )
    )
    client = LocalClient(probe=False)
    result = client.get_item("ABC123")
    assert result["title"] == "Test Paper"
    assert result["DOI"] == "10.1234/test"


@respx.mock
def test_get_item_bibtex():
    """get_item with format=bibtex returns raw string."""
    respx.get(f"{LOCAL_BASE}/users/0/items/ABC123").mock(
        return_value=httpx.Response(
            200,
            text="@article{doe2024, title={Test Paper}}",
            headers={"content-type": "text/plain"},
        )
    )
    client = LocalClient(probe=False)
    result = client.get_item("ABC123", fmt="bibtex")
    assert "@article" in result


@respx.mock
def test_get_collections():
    """get_collections returns flat list with parent info."""
    respx.get(f"{LOCAL_BASE}/users/0/collections").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "key": "COL1",
                    "data": {
                        "key": "COL1",
                        "name": "Oncology",
                        "parentCollection": False,
                    },
                    "meta": {"numItems": 10},
                }
            ],
        )
    )
    client = LocalClient(probe=False)
    results = client.get_collections()
    assert len(results) == 1
    assert results[0]["name"] == "Oncology"
    assert results[0]["num_items"] == 10


@respx.mock
def test_get_collection_items():
    """get_collection_items returns summaries for collection."""
    respx.get(f"{LOCAL_BASE}/users/0/collections/COL1/items/top").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "key": "XYZ789",
                    "data": {
                        "key": "XYZ789",
                        "itemType": "journalArticle",
                        "title": "Collection Paper",
                        "creators": [],
                        "date": "2025",
                        "DOI": "",
                        "collections": ["COL1"],
                        "tags": [],
                    },
                }
            ],
        )
    )
    client = LocalClient(probe=False)
    results = client.get_collection_items("COL1")
    assert len(results) == 1
    assert results[0]["title"] == "Collection Paper"


@respx.mock
def test_get_attachment_path_returns_path():
    """get_attachment_path returns local file path for a stored PDF."""
    respx.get(f"{LOCAL_BASE}/users/0/items/ATT001").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "ATT001",
                "data": {
                    "key": "ATT001",
                    "itemType": "attachment",
                    "linkMode": "imported_file",
                    "path": "storage/ATT001/paper.pdf",
                    "contentType": "application/pdf",
                },
            },
        )
    )
    client = LocalClient(probe=False)
    path = client.get_attachment_path("ATT001")
    assert path == "storage/ATT001/paper.pdf"


@respx.mock
def test_get_attachment_path_returns_none_for_linked_url():
    """get_attachment_path returns None for linked_url attachments (no local file)."""
    respx.get(f"{LOCAL_BASE}/users/0/items/ATT002").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "ATT002",
                "data": {
                    "key": "ATT002",
                    "itemType": "attachment",
                    "linkMode": "linked_url",
                    "url": "https://example.com/paper.pdf",
                    "contentType": "application/pdf",
                },
            },
        )
    )
    client = LocalClient(probe=False)
    path = client.get_attachment_path("ATT002")
    assert path is None


@respx.mock
def test_get_attachment_path_constructs_storage_path_for_imported_url():
    """For imported_url with no explicit path, construct path from ZOTERO_DATA_DIR/storage/KEY/filename."""
    respx.get(f"{LOCAL_BASE}/users/0/items/UE89AVJC").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "UE89AVJC",
                "data": {
                    "key": "UE89AVJC",
                    "itemType": "attachment",
                    "linkMode": "imported_url",
                    "path": "",
                    "filename": "Canals2023.pdf",
                    "contentType": "application/pdf",
                },
            },
        )
    )
    client = LocalClient(probe=False)

    expected = "/Users/test/Zotero/storage/UE89AVJC/Canals2023.pdf"
    with (
        patch("zotero_mcp.local_client.get_config") as mock_cfg,
        patch("zotero_mcp.local_client.os.path.exists", return_value=True),
    ):
        mock_cfg.return_value.effective_zotero_data_dir = "/Users/test/Zotero"
        path = client.get_attachment_path("UE89AVJC")

    assert path == expected


@respx.mock
def test_get_attachment_path_returns_none_when_storage_file_missing():
    """Returns None when storage path is constructed but file not on disk."""
    respx.get(f"{LOCAL_BASE}/users/0/items/UE89AVJC").mock(
        return_value=httpx.Response(
            200,
            json={
                "key": "UE89AVJC",
                "data": {
                    "key": "UE89AVJC",
                    "itemType": "attachment",
                    "linkMode": "imported_url",
                    "path": "",
                    "filename": "Canals2023.pdf",
                    "contentType": "application/pdf",
                },
            },
        )
    )
    client = LocalClient(probe=False)

    with (
        patch("zotero_mcp.local_client.get_config") as mock_cfg,
        patch("zotero_mcp.local_client.os.path.exists", return_value=False),
    ):
        mock_cfg.return_value.effective_zotero_data_dir = "/Users/test/Zotero"
        path = client.get_attachment_path("UE89AVJC")

    assert path is None


@respx.mock
def test_connection_error_gives_clear_message():
    """Connection refused gives actionable error message."""
    respx.get(f"{LOCAL_BASE}/users/0/items/top").mock(
        side_effect=httpx.ConnectError("Connection refused")
    )
    client = LocalClient(probe=False)
    with pytest.raises(RuntimeError, match="Local Read mode requires Zotero desktop"):
        client.search_items("test")


@respx.mock
def test_items_with_doi_reads_every_page_and_ignores_case():
    """The DOI is on page two, stored with a resolver prefix and capitals."""
    page_one = [{"key": f"K{i}", "data": {"key": f"K{i}", "DOI": f"10.1/{i}"}} for i in range(100)]
    match = {"key": "HIT", "data": {"key": "HIT", "DOI": "https://doi.org/10.1055/A-0808"}}
    route = respx.get(f"{LOCAL_BASE}/users/0/items/top").mock(
        side_effect=[httpx.Response(200, json=page_one), httpx.Response(200, json=[match])]
    )
    found = LocalClient(probe=False).items_with_doi("doi:10.1055/a-0808")
    assert [item["key"] for item in found] == ["HIT"]
    assert route.call_count == 2
