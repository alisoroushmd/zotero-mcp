"""Tests for item metadata accuracy: arXiv, PubMed IDs, chapters, citation keys, free PDFs.

Each group reproduces a defect seen on 2026-12-28 while adding four papers to a
live library. Fixtures copy the shape of the real API records.
"""

import json
from unittest.mock import patch

import httpx
import pytest
import respx

from zotero_mcp.web_client import WebClient, _normalize_metadata, _parse_arxiv_id

ITEMS_URL = "https://api.zotero.org/users/1/items"
DATACITE = "https://api.datacite.org/dois/10.48550/arXiv.2504.05278"
ARXIV_API = "https://export.arxiv.org/api/query"
ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
TITLE = "The challenge of uncertainty quantification of large language models in medicine"

DATACITE_RECORD = {
    "data": {
        "attributes": {
            "doi": "10.48550/arxiv.2504.05278",
            "creators": [
                {"name": "Atf, Zahra", "givenName": "Zahra", "familyName": "Atf"},
                {
                    "name": "Safavi-Naini, Seyed Amir Ahmad",
                    "givenName": "Seyed Amir Ahmad",
                    "familyName": "Safavi-Naini",
                },
                {"name": "Some Consortium", "nameType": "Organizational"},
            ],
            "titles": [{"title": TITLE}],
            "publicationYear": 2025,
            "dates": [
                {"date": "2025-04-07T17:24:11Z", "dateType": "Submitted", "dateInformation": "v1"},
                {"date": "2025-04-08T01:59:59Z", "dateType": "Updated", "dateInformation": "v1"},
                {"date": "2025", "dateType": "Issued"},
            ],
            "descriptions": [
                {"descriptionType": "Other", "description": "25 pages, 11 figures"},
                {"descriptionType": "Abstract", "description": "This study\n  investigates."},
            ],
        }
    }
}

ARXIV_FEED = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<id>http://arxiv.org/abs/2504.05278v1</id>
<title>{TITLE}</title>
<published>2025-04-07T17:24:11Z</published>
<summary>This study investigates.</summary>
<author><name>Zahra Atf</name></author><author><name>Peter R. Lewis</name></author>
</entry></feed>"""


@pytest.fixture
def client():
    with WebClient(api_key="k", user_id="1") as c:
        yield c


def _mock_zotero():
    """Mock the duplicate search and item creation; return the creation route."""
    respx.get(url__startswith=ITEMS_URL).mock(return_value=httpx.Response(200, json=[]))
    return respx.post(ITEMS_URL).mock(
        return_value=httpx.Response(200, json={"successful": {"0": {"key": "NEWKEY23"}}})
    )


def _created(route) -> dict:
    return json.loads(route.calls.last.request.content)[0]


# -- 1 and 2: arXiv links and DOIs --


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://arxiv.org/abs/2504.05278", "2504.05278"),
        ("https://arxiv.org/abs/2504.05278v2", "2504.05278"),
        ("https://arxiv.org/pdf/2504.05278v1.pdf", "2504.05278"),
        ("https://arxiv.org/pdf/2504.05278", "2504.05278"),
        ("https://www.arxiv.org/html/2504.05278v1?x=1#S2", "2504.05278"),
        ("https://arxiv.org/abs/cs/0112017", "cs/0112017"),
        ("https://doi.org/10.48550/arXiv.2504.05278", "2504.05278"),
        ("10.48550/arXiv.2504.05278", "2504.05278"),
        ("10.48550/arxiv.math.GT/0309136", "math.GT/0309136"),
        ("arXiv:2504.05278v3", "2504.05278"),
        ("2504.05278", "2504.05278"),
        ("42456912", ""),
        ("10.1016/j.cgh.2026.06.036", ""),
        ("https://example.com/arxiv.org/abs/2504.05278", ""),
        ("https://notarxiv.org/abs/2504.05278", ""),
    ],
)
def test_parse_arxiv_id(value, expected):
    assert _parse_arxiv_id(value) == expected


@respx.mock
@pytest.mark.parametrize(
    "value", ["https://arxiv.org/pdf/2504.05278v1", "10.48550/arXiv.2504.05278"]
)
def test_arxiv_link_and_doi_create_full_preprint(client, value):
    """Both routes store a complete preprint without asking any other resolver."""
    respx.get(DATACITE).mock(return_value=httpx.Response(200, json=DATACITE_RECORD))
    route = _mock_zotero()

    if value.startswith("http"):
        client.create_item_from_url(value)
    else:
        client.create_item_from_identifier(value)

    assert _created(route) == {
        "itemType": "preprint",
        "title": TITLE,
        "creators": [
            {"creatorType": "author", "firstName": "Zahra", "lastName": "Atf"},
            {
                "creatorType": "author",
                "firstName": "Seyed Amir Ahmad",
                "lastName": "Safavi-Naini",
            },
            {"creatorType": "author", "name": "Some Consortium"},
        ],
        "abstractNote": "This study investigates.",
        "date": "2025-04-07",
        "DOI": "10.48550/arXiv.2504.05278",
        "url": "https://arxiv.org/abs/2504.05278",
        "repository": "arXiv",
        "archiveID": "arXiv:2504.05278",
    }


@respx.mock
def test_arxiv_api_used_when_datacite_has_no_record(client):
    """A paper too new for DataCite still resolves, through arXiv's own API."""
    respx.get(DATACITE).mock(return_value=httpx.Response(404))
    respx.get(ARXIV_API).mock(return_value=httpx.Response(200, text=ARXIV_FEED))
    route = _mock_zotero()

    client.create_item_from_identifier("arXiv:2504.05278")

    item = _created(route)
    assert item["title"] == TITLE
    assert item["date"] == "2025-04-07"
    assert item["creators"][1] == {
        "creatorType": "author",
        "firstName": "Peter R.",
        "lastName": "Lewis",
    }


@respx.mock
def test_arxiv_api_error_entry_is_not_a_paper(client):
    """arXiv answers an unknown ID with HTTP 200 and an entry titled 'Error'."""
    feed = (
        '<feed xmlns="http://www.w3.org/2005/Atom"><entry>'
        "<id>http://arxiv.org/api/errors#bad</id><title>Error</title></entry></feed>"
    )
    respx.get(DATACITE).mock(return_value=httpx.Response(404))
    respx.get(ARXIV_API).mock(return_value=httpx.Response(200, text=feed))
    assert client._resolve_via_arxiv("2504.05278") is None


@respx.mock
def test_unresolved_paper_link_fails_instead_of_saving_a_stub(client):
    """A link that names a paper must not become a webpage titled with its URL."""
    respx.route(host="api.zotero.org", method="GET").mock(return_value=httpx.Response(200, json=[]))
    create = respx.post(ITEMS_URL)
    respx.route().mock(return_value=httpx.Response(503))

    with pytest.raises(RuntimeError, match="10.48550/arXiv.2504.05278"):
        client.create_item_from_url("https://arxiv.org/abs/2504.05278")
    assert not create.called


@respx.mock
def test_plain_webpage_stub_is_flagged(client):
    """An ordinary page may still be saved as a stub, but the result says so."""
    respx.post("https://translate.zotero.org/web").mock(return_value=httpx.Response(503))
    _mock_zotero()
    result = client.create_item_from_url("https://example.com/guidance")
    assert result["item_type"] == "webpage"
    assert result["metadata_resolved"] is False
    assert "No metadata" in result["warning"]


# -- 3: citation keys --


def _mock_update(extra: str):
    respx.get(f"{ITEMS_URL}/ABCD2345").mock(
        return_value=httpx.Response(
            200,
            json={"key": "ABCD2345", "version": 5, "data": {"version": 5, "extra": extra}},
            headers={"Last-Modified-Version": "5"},
        )
    )
    return respx.patch(f"{ITEMS_URL}/ABCD2345").mock(
        return_value=httpx.Response(204, headers={"Last-Modified-Version": "6"})
    )


@respx.mock
def test_citation_key_update_rewrites_extra_line(client):
    """The native key and a pinned Extra line must not diverge."""
    route = _mock_update("tldr: x\nCitation Key: oldKey\nPMID: 1")
    client.update_item("ABCD2345", {"citationKey": "atf2025"})
    assert json.loads(route.calls.last.request.content) == {
        "citationKey": "atf2025",
        "extra": "tldr: x\nCitation Key: atf2025\nPMID: 1",
    }


@respx.mock
def test_citation_key_update_leaves_extra_without_a_key_line_alone(client):
    route = _mock_update("PMID: 1")
    client.update_item("ABCD2345", {"citationKey": "atf2025"})
    assert json.loads(route.calls.last.request.content) == {"citationKey": "atf2025"}


@pytest.mark.parametrize("key", ["two words", "a,b", "a{b}", ""])
def test_update_item_rejects_malformed_citation_key(key):
    import zotero_mcp.server as srv

    with patch.object(srv, "_get_web") as web:
        result = json.loads(srv.update_item("ABCD2345", {"citationKey": key}))
    assert result["error"] == "invalid_input"
    web.return_value.update_item.assert_not_called()


# -- 4: PubMed IDs and journal abbreviation --

PUBMED_XML = """<PubmedArticleSet><PubmedArticle><MedlineCitation><Article>
<Journal><ISSN>1542-7714</ISSN><JournalIssue><Volume>9</Volume><Issue>1</Issue>
<PubDate><Year>2026</Year><Month>Jul</Month></PubDate></JournalIssue>
<Title>Clinical gastroenterology and hepatology</Title>
<ISOAbbreviation>Clin. Gastroenterol. Hepatol.</ISOAbbreviation></Journal>
<ArticleTitle>A paper.</ArticleTitle><Pagination><MedlinePgn>1-2</MedlinePgn></Pagination>
<PublicationTypeList><PublicationType>{ptype}</PublicationType></PublicationTypeList>
</Article>{medline}</MedlineCitation>
<PubmedData><ArticleIdList><ArticleId IdType="pubmed">42456912</ArticleId>
<ArticleId IdType="pmc">PMC111</ArticleId><ArticleId IdType="doi">10.1/a</ArticleId></ArticleIdList>
<ReferenceList><Reference><ArticleIdList><ArticleId IdType="pmc">PMC999</ArticleId>
<ArticleId IdType="doi">10.1/cited</ArticleId></ArticleIdList></Reference></ReferenceList>
</PubmedData></PubmedArticle></PubmedArticleSet>"""


def _pubmed(ptype="Journal Article", medline="") -> dict:
    return WebClient._parse_pubmed_xml(PUBMED_XML.format(ptype=ptype, medline=medline), "42456912")


def test_pubmed_article_uses_native_id_fields():
    item = _pubmed()
    assert (item["PMID"], item["PMCID"]) == ("42456912", "PMC111")
    assert item["journalAbbreviation"] == "Clin Gastroenterol Hepatol"
    assert "extra" not in item


def test_pubmed_preprint_keeps_ids_in_extra():
    """PMID and PMCID are journalArticle fields; elsewhere the API rejects them."""
    item = _normalize_metadata(_pubmed(ptype="Preprint"))
    assert item["extra"] == "PMID: 42456912\nPMCID: PMC111"
    assert not {"PMID", "PMCID", "journalAbbreviation", "publicationTitle", "ISSN"} & set(item)


def test_pubmed_never_takes_ids_from_the_reference_list():
    xml = PUBMED_XML.format(ptype="Journal Article", medline="")
    xml = xml.replace('<ArticleId IdType="pmc">PMC111</ArticleId>', "")
    xml = xml.replace('<ArticleId IdType="doi">10.1/a</ArticleId>', "")
    item = WebClient._parse_pubmed_xml(xml, "42456912")
    assert item["DOI"] == ""
    assert "PMCID" not in item


def test_translation_server_ids_move_out_of_extra():
    item = _normalize_metadata(
        {"itemType": "journalArticle", "title": "T", "extra": "PMID: 5\nPMCID: PMC6\ntldr: keep"}
    )
    assert (item["PMID"], item["PMCID"], item["extra"]) == ("5", "PMC6", "tldr: keep")


def test_get_pdf_content_reads_native_pmid():
    """Moving the PMID out of Extra must not break the PMC route."""
    import zotero_mcp.server as srv

    item = {"key": "ABCD2345", "title": "T", "DOI": "", "extra": "", "PMID": "42456912"}
    with (
        patch.object(srv, "_read_local_or_web", return_value=item),
        patch.object(srv, "_get_web") as web,
    ):
        web.return_value.resolve_pmid_to_pmcid.return_value = "PMC111"
        result = json.loads(srv.get_pdf_content("ABCD2345"))
    assert (result["content_source"], result["pmcid"]) == ("pmc", "PMC111")


# -- 5: preprint fields --


def test_update_item_accepts_archive_id():
    import zotero_mcp.server as srv

    with patch.object(srv, "_get_web") as web:
        web.return_value.update_item.return_value = {"key": "ABCD2345"}
        srv.update_item("ABCD2345", {"archiveID": "arXiv:2504.05278"})
    web.return_value.update_item.assert_called_once()


@respx.mock
def test_manual_preprint_accepts_repository_and_archive_id():
    import zotero_mcp.server as srv

    route = _mock_zotero()
    with WebClient(api_key="k", user_id="1") as c, patch.object(srv, "_get_web", return_value=c):
        srv.create_item_manual(
            item_type="preprint", title="T", doi="10.1/x", repository="OSF", archive_id="osf:1"
        )
    item = _created(route)
    assert (item["repository"], item["archiveID"]) == ("OSF", "osf:1")


@respx.mock
def test_manual_arxiv_preprint_fills_repository_and_archive_id(client):
    route = _mock_zotero()
    client.create_item_manual("preprint", "T", doi="10.48550/arXiv.2604.08226")
    item = _created(route)
    assert (item["repository"], item["archiveID"]) == ("arXiv", "arXiv:2604.08226")


# -- 6: book chapters --


@pytest.mark.parametrize(
    ("containers", "book", "series"),
    [
        (
            ["Lecture Notes in Computer Science", "Explainable and Responsible AI"],
            "Explainable and Responsible AI",
            "Lecture Notes in Computer Science",
        ),
        (["Advances in Computing"], "Advances in Computing", None),
    ],
)
def test_chapter_separates_series_from_book_title(containers, book, series):
    item = WebClient._parse_crossref_work(
        {"type": "book-chapter", "title": ["T"], "container-title": containers}, "10.1007/x"
    )
    assert item["bookTitle"] == book
    assert item.get("series") == series


# -- 7: free PDFs --

DOI = "10.1016/j.cgh.2026.06.036"
PDF_URL = "https://www.cghjournal.org/article/S1542-3565(26)00521-5/pdf"


@pytest.fixture
def _real_email(monkeypatch):
    from zotero_mcp.config import _reset_config

    monkeypatch.setenv("ZOTERO_MCP_EMAIL", "tester@institution.edu")
    _reset_config()
    yield
    _reset_config()


def _mock_pdf_sources(unpaywall: dict, openalex: dict):
    respx.get(f"https://api.unpaywall.org/v2/{DOI}").mock(
        return_value=httpx.Response(200, json=unpaywall)
    )
    respx.get(ESEARCH).mock(
        return_value=httpx.Response(200, json={"esearchresult": {"idlist": []}})
    )
    respx.get(url__startswith=f"https://api.openalex.org/works/doi:{DOI}").mock(
        return_value=httpx.Response(200, json=openalex)
    )


@respx.mock
@pytest.mark.usefixtures("_real_email")
def test_openalex_finds_pdf_that_unpaywall_lacks(client):
    _mock_pdf_sources(
        {"best_oa_location": None},
        {"best_oa_location": {"pdf_url": PDF_URL}, "locations": [{"pdf_url": None}]},
    )
    respx.get(PDF_URL).mock(return_value=httpx.Response(200, content=b"%PDF-1.7 x"))
    pdf, _, source = client._download_free_pdf(DOI)
    assert (pdf, source) == (b"%PDF-1.7 x", "openalex")


@respx.mock
@pytest.mark.usefixtures("_real_email")
def test_other_unpaywall_locations_are_tried(client):
    _mock_pdf_sources(
        {
            "best_oa_location": {"url_for_pdf": PDF_URL},
            "oa_locations": [
                {"url_for_pdf": PDF_URL},
                {"url_for_pdf": "https://example.com/copy.pdf"},
            ],
        },
        {},
    )
    blocked = respx.get(PDF_URL).mock(return_value=httpx.Response(403))
    respx.get("https://example.com/copy.pdf").mock(
        return_value=httpx.Response(200, content=b"%PDF-1.7 y")
    )
    pdf, _, source = client._download_free_pdf(DOI)
    assert (pdf, source) == (b"%PDF-1.7 y", "unpaywall")
    assert blocked.call_count == 1


@respx.mock
@pytest.mark.usefixtures("_real_email")
def test_blocked_free_pdf_is_reported_with_its_link(client):
    """A publisher that refuses automated downloads is not 'no free PDF found'."""
    _mock_pdf_sources({"best_oa_location": {"url_for_pdf": PDF_URL}}, {})
    respx.get(PDF_URL).mock(return_value=httpx.Response(403))
    result = client.attach_pdf("ABCD2345", doi=DOI)
    assert result["status"] == "not_found"
    assert result["free_pdf_urls"] == [PDF_URL]
    assert "could not be downloaded" in result["message"]


@respx.mock
def test_attach_pdf_reads_doi_from_cloud_when_desktop_lacks_the_item(client):
    """A just-created item is not in the desktop copy yet."""
    respx.get(f"{ITEMS_URL}/ABCD2345").mock(
        return_value=httpx.Response(
            200, json={"key": "ABCD2345", "version": 5, "data": {"version": 5, "DOI": DOI}}
        )
    )
    with patch.object(client, "_download_free_pdf", return_value=(None, "", "")) as download:
        result = client.attach_pdf("ABCD2345")
    assert download.call_args.args[0] == DOI
    assert result["doi_url"] == f"https://doi.org/{DOI}"


# -- 8: group authors --


def test_pubmed_keeps_group_authors_in_order():
    """PubMed names a consortium in CollectiveName, with no LastName."""
    authors = (
        "<AuthorList><Author><LastName>Laine</LastName><ForeName>Loren</ForeName></Author>"
        "<Author><CollectiveName>SCENIC Guideline\n Development Panel.</CollectiveName></Author>"
        "<Author><LastName>Rex</LastName></Author><Author></Author></AuthorList>"
    )
    xml = PUBMED_XML.format(ptype="Journal Article", medline="")
    xml = xml.replace("<PublicationTypeList>", authors + "<PublicationTypeList>")
    assert WebClient._parse_pubmed_xml(xml, "42456912")["creators"] == [
        {"creatorType": "author", "lastName": "Laine", "firstName": "Loren"},
        {"creatorType": "author", "name": "SCENIC Guideline Development Panel"},
        {"creatorType": "author", "lastName": "Rex", "firstName": ""},
    ]


def _crossref(**fields) -> dict:
    work = {"type": "journal-article", "title": ["T"], **fields}
    return _normalize_metadata(WebClient._parse_crossref_work(work, "10.1/a"))


def test_crossref_keeps_group_authors():
    item = _crossref(author=[{"family": "Liu", "given": "Peng"}, {"name": "ProBar Group"}, {}])
    assert item["creators"] == [
        {"creatorType": "author", "lastName": "Liu", "firstName": "Peng"},
        {"creatorType": "author", "name": "ProBar Group"},
    ]


# -- 9: HTML entities --


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Human-AI teaming in healthcare: 1 + 1 &gt; 2?",
            "Human-AI teaming in healthcare: 1 + 1 > 2?",
        ),
        ("Diagnosis &amp;amp; therapy", "Diagnosis & therapy"),
        ("Barrett&#39;s and Barrett&#x2019;s", "Barrett's and Barrett\u2019s"),
        # Not entities: nothing here ends in a semicolon.
        ("R&D at AT&T &copy 2026", "R&D at AT&T &copy 2026"),
    ],
)
def test_html_entities_are_decoded_in_titles(raw, expected):
    assert _crossref(title=[raw])["title"] == expected


def test_html_entities_are_decoded_in_other_text_but_not_urls():
    item = _crossref(
        abstract="<jats:p>Risk fell (P &lt; 0.05) in A &amp; B.</jats:p>",
        author=[{"family": "O&#39;Rourke", "given": "Paul"}, {"name": "Smith &amp; Co"}],
        publisher="Wiley &amp; Sons",
        **{"container-title": ["Science &amp; justice"]},
    )
    assert item["abstractNote"] == "Risk fell (P < 0.05) in A & B."
    assert [c.get("lastName") or c["name"] for c in item["creators"]] == ["O'Rourke", "Smith & Co"]
    assert (item["publisher"], item["publicationTitle"]) == ("Wiley & Sons", "Science & Justice")
    link = "https://example.org/?a=1&lt;=2"
    assert _normalize_metadata({"itemType": "webpage", "url": link})["url"] == link


# -- 10: the publisher field is named differently on some item types --


@pytest.mark.parametrize(
    ("item_type", "field"),
    [("report", "institution"), ("thesis", "university"), ("book", "publisher")],
)
@respx.mock
def test_manual_item_stores_publisher_in_the_types_own_field(client, item_type, field):
    route = _mock_zotero()
    client.create_item_manual(item_type=item_type, title="NCCN guideline", publisher="NCCN")
    created = _created(route)
    assert created[field] == "NCCN"
    assert field == "publisher" or "publisher" not in created


def test_crossref_report_and_thesis_do_not_carry_publisher():
    report = _crossref(type="report", publisher="RAND")
    thesis = _crossref(type="dissertation", publisher="Yale")
    assert (report["institution"], thesis["university"]) == ("RAND", "Yale")
    assert "publisher" not in report and "publisher" not in thesis


def test_existing_institution_is_not_overwritten():
    item = _normalize_metadata({"itemType": "report", "institution": "WHO", "publisher": "Other"})
    assert item == {"itemType": "report", "institution": "WHO"}


@pytest.mark.parametrize("field", ["institution", "university"])
def test_update_item_accepts_institution_and_university(field):
    import zotero_mcp.server as srv

    with patch.object(srv, "_get_web") as web:
        web.return_value.update_item.return_value = {"key": "ABCD2345", "version": 2}
        result = json.loads(srv.update_item("ABCD2345", {field: "NCCN"}))
    assert result["version"] == 2
    web.return_value.update_item.assert_called_once_with("ABCD2345", {field: "NCCN"})
