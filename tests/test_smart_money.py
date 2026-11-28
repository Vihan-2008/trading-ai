"""Smart-money tips: politicians' trades (House STOCK Act reports) and institutions' 13F holdings.

Everything runs on hand-made fixtures behind httpx.MockTransport: no test touches the network.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import struct
import xml.etree.ElementTree as ET
import zipfile
import zlib
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from tests.test_api_v2 import _app, _client
from trading_ai.core.config import AppConfig, SmartMoneyConfig
from trading_ai.core.db import SessionFactory
from trading_ai.core.models import (
    DisclosureReport,
    Heartbeat,
    InstitutionFiling,
    InstitutionHolding,
    Instrument,
    PoliticianTrade,
    SmartSignal,
)
from trading_ai.core.settings import Settings
from trading_ai.marketdata import pdftext
from trading_ai.marketdata.house import (
    HouseClient,
    HouseError,
    parse_index,
    parse_ptr_text,
)
from trading_ai.marketdata.pdftext import extract_text, rc4
from trading_ai.marketdata.sec13f import (
    SecClient,
    SecError,
    lookup_ticker,
    norm_name,
    parse_info_table,
    parse_submissions,
    pick_table,
    ticker_map,
    valid_user_agent,
)
from trading_ai.marketdata.smartmoney import SmartMoneyService, compute_signals, strong_tips
from trading_ai.modes import auto
from trading_ai.modes.config import InvestingConfig, TradingConfig

NOW = datetime(2026, 11, 21, 12, 0, tzinfo=UTC).timestamp()
UA = "Test Runner test@example.com"


async def _no_sleep(_s: float) -> None:
    return None


# ------------------------------------------------------------------ PDF fixtures
def _pdf(objs: dict[int, tuple[bytes, bytes | None]], trailer: bytes) -> bytes:
    out = b"%PDF-1.4\n"
    for num, (head, stream) in objs.items():
        out += f"{num} 0 obj\n".encode()
        if stream is None:
            out += head
        else:
            out += head.replace(b"LEN", str(len(stream)).encode()) + b"\nstream\n" + stream + b"\nendstream"
        out += b"\nendobj\n"
    return out + b"trailer\n" + trailer + b"\n%%EOF\n"


CMAP = (b"/CIDInit /ProcSet findresource begin begincmap 1 begincodespacerange <0000> <FFFF> endcodespacerange "
        b"1 beginbfchar <0001> <004E> endbfchar 1 beginbfrange <0002> <0003> <0041> endbfrange endcmap")


def _doc_objects(page_text: bytes, form_text: bytes) -> dict[int, tuple[bytes, bytes | None]]:
    return {
        1: (b"<< /Type /Catalog /Pages 2 0 R >>", None),
        2: (b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", None),
        3: (b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> /XObject << /X1 6 0 R >> >> "
            b"/Contents 5 0 R >>", None),
        4: (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", None),
        5: (b"<< /Length LEN /Filter /FlateDecode >>", zlib.compress(page_text)),
        6: (b"<< /Type /XObject /Subtype /Form /Resources << /Font << /F2 7 0 R >> >> /Length LEN >>", form_text),
        7: (b"<< /Type /Font /Subtype /Type0 /BaseFont /X /Encoding /Identity-H /ToUnicode 8 0 R >>", None),
        8: (b"<< /Length LEN >>", CMAP),
    }


PAGE = b"BT /F1 12 Tf (Hello) Tj ET /X1 Do"
FORM = b"BT /F2 10 Tf <000100020003> Tj ET"


def test_pdf_text_plain_flate_tounicode_and_form_xobject() -> None:
    text = extract_text(_pdf(_doc_objects(PAGE, FORM), b"<< /Root 1 0 R >>"))
    assert "Hello" in text and "NAB" in text
    assert text.index("Hello") < text.index("NAB")  # content-stream order
    assert extract_text(b"not a pdf") == ""
    assert extract_text(b"%PDF-1.4 garbage without objects") == ""


def test_pdf_text_rc4_encrypted_with_empty_password() -> None:
    o_val, perm, ident = bytes(range(32)), -1028, bytes(range(16, 32))
    n = 16
    key = hashlib.md5(pdftext._PAD + o_val + struct.pack("<i", perm) + ident).digest()
    for _ in range(50):
        key = hashlib.md5(key[:n]).digest()
    key = key[:n]
    objs = _doc_objects(PAGE, FORM)
    enc: dict[int, tuple[bytes, bytes | None]] = {}
    for num, (head, stream) in objs.items():
        if stream is not None:
            k = hashlib.md5(key + struct.pack("<I", num)[:3] + struct.pack("<H", 0)).digest()[:16]
            stream = rc4(k, stream)
        enc[num] = (head, stream)
    enc[9] = (b"<< /Filter /Standard /V 2 /R 3 /Length 128 /O <" + o_val.hex().encode() + b"> /U <"
              + bytes(32).hex().encode() + b"> /P -1028 >>", None)
    data = _pdf(enc, b"<< /Root 1 0 R /Encrypt 9 0 R /ID [<" + ident.hex().encode() + b"><"
                + ident.hex().encode() + b">] >>")
    text = extract_text(data)
    assert "Hello" in text and "NAB" in text
    # AES (V4) is refused cleanly: no text, no exception
    assert extract_text(data.replace(b"/V 2 /R 3", b"/V 4 /R 4")) == ""


# ------------------------------------------------------------------ House
INDEX_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<FinancialDisclosure>
  <Member><Prefix>Hon.</Prefix><Last>Doe</Last><First>Jane</First><Suffix /><FilingType>P</FilingType>
    <StateDst>CA11</StateDst><Year>2026</Year><FilingDate>11/10/2026</FilingDate><DocID>20031001</DocID></Member>
  <Member><Last>Roe</Last><First>Rick</First><FilingType>P</FilingType><StateDst>TX02</StateDst>
    <Year>2026</Year><FilingDate>11/12/2026</FilingDate><DocID>20031002</DocID></Member>
  <Member><Last>Poe</Last><First>Pat</First><FilingType>P</FilingType><StateDst>NY01</StateDst>
    <Year>2026</Year><FilingDate>11/13/2026</FilingDate><DocID>8221234</DocID></Member>
  <Member><Last>Annual</Last><First>Ann</First><FilingType>O</FilingType><StateDst>NY02</StateDst>
    <Year>2026</Year><FilingDate>05/15/2026</FilingDate><DocID>10070001</DocID></Member>
  <Member><Last>Old</Last><First>Olly</First><FilingType>P</FilingType><StateDst>FL01</StateDst>
    <Year>2026</Year><FilingDate>01/05/2026</FilingDate><DocID>20020001</DocID></Member>
</FinancialDisclosure>"""

PTR_DOE = (
    "ID Owner Asset Transaction Type Date Notification Date Amount Cap. Gains > $200? "
    "NVIDIA Corporation - Common Stock (NVDA) [ST] P 10/20/2026 10/21/2026 $15,001 - $50,000 "
    "F S : New "
    "SP Apple Inc. - Common Stock (AAPL) [ST] S (partial) 10/22/2026 10/23/2026 $1,001 - $15,000 "
    "Microsoft Corporation (MSFT) [OP] P 10/24/2026 10/24/2026 $50,001 - $100,000 "
    "D : Purchased 10 call options with a strike price of $500 "
    "SPDR S&P 500 ETF Trust (SPY) [EF] P 10/25/2026 10/26/2026 Over $50,000,000 "
    "Some Muni Bond (XYZ) [GS] P 10/25/2026 10/26/2026 $1,001 - $15,000 "
)
PTR_ROE = ("Tesla, Inc. (TSLA) [OP] P 10/28/2026 10/29/2026 $1,001 - $15,000 D : bought 5 put options "
           "NVIDIA Corporation (NVDA) [ST] P 10/30/2026 10/31/2026 $1,001 ")


def test_house_index_keeps_periodic_transaction_reports_only() -> None:
    filings = parse_index(INDEX_XML, 2026)
    assert [f.doc_id for f in filings] == ["20031001", "20031002", "8221234", "20020001"]
    doe = filings[0]
    assert doe.member == "Jane Doe" and doe.state_district == "CA11" and doe.filed_on == "2026-11-10"
    with pytest.raises(ET.ParseError):  # entity tricks are refused, not expanded
        parse_index(b'<!DOCTYPE x [<!ENTITY a "aaaa">]><FinancialDisclosure/>', 2026)


def test_house_report_rows() -> None:
    rows = parse_ptr_text(PTR_DOE)
    by = {r.ticker: r for r in rows}
    assert set(by) == {"NVDA", "AAPL", "MSFT", "SPY", "XYZ"}
    assert by["NVDA"].action == "buy" and (by["NVDA"].amount_min, by["NVDA"].amount_max) == (15001, 50000)
    assert by["NVDA"].traded_on == "2026-10-20" and by["NVDA"].owner is None
    assert by["AAPL"].action == "sell" and by["AAPL"].partial and by["AAPL"].owner == "SP"
    assert by["MSFT"].asset_type == "OP" and by["MSFT"].option == "call"
    assert by["SPY"].asset_type == "EF" and by["SPY"].amount_max is None and by["SPY"].amount_min == 50_000_001
    roe = {r.ticker: r for r in parse_ptr_text(PTR_ROE)}
    assert roe["TSLA"].option == "put"
    assert (roe["NVDA"].amount_min, roe["NVDA"].amount_max) == (1001, 1001)  # an exact amount


def test_house_client_refuses_other_hosts_and_paths() -> None:
    HouseClient.check_url(httpx.URL("https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/1.pdf"))
    for bad in ("https://evil.example/public_disc/ptr-pdfs/2026/1.pdf",
                "http://disclosures-clerk.house.gov/public_disc/ptr-pdfs/2026/1.pdf",
                "https://disclosures-clerk.house.gov/other/1.pdf",
                "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/../x"):
        with pytest.raises(HouseError):
            HouseClient.check_url(httpx.URL(bad))


def _zip(xml: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("2026FD.txt", "ignored")
        zf.writestr("2026FD.xml", xml)
    return buf.getvalue()


def _text_pdf(text: str) -> bytes:
    body = "BT /F1 9 Tf " + " ".join("(" + w.replace("(", "\\(").replace(")", "\\)") + ") Tj" for w in text.split(" ")) + " ET"
    return _pdf({
        1: (b"<< /Type /Catalog /Pages 2 0 R >>", None),
        2: (b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>", None),
        3: (b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>", None),
        4: (b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>", None),
        5: (b"<< /Length LEN /Filter /FlateDecode >>", zlib.compress(body.encode("latin-1"))),
    }, b"<< /Root 1 0 R >>")


def house_transport(log: list[str]) -> httpx.MockTransport:
    pdfs = {"20031001": _text_pdf(PTR_DOE), "20031002": _text_pdf(PTR_ROE),
            "8221234": _pdf({1: (b"<< /Type /Catalog >>", None)}, b"<< /Root 1 0 R >>")}  # a scan: no text

    def h(req: httpx.Request) -> httpx.Response:
        log.append(req.url.path)
        assert req.url.host == "disclosures-clerk.house.gov"
        if req.url.path == "/public_disc/financial-pdfs/2026FD.zip":
            return httpx.Response(200, content=_zip(INDEX_XML))
        if req.url.path.startswith("/public_disc/financial-pdfs/"):
            return httpx.Response(404)
        doc = req.url.path.rsplit("/", 1)[-1].removesuffix(".pdf")
        return httpx.Response(200, content=pdfs[doc]) if doc in pdfs else httpx.Response(404)

    return httpx.MockTransport(h)


# ------------------------------------------------------------------ SEC 13F
def _submissions(name: str, filings: list[tuple[str, str, str, str]]) -> dict[str, Any]:
    return {"name": name, "filings": {"recent": {
        "form": [f[0] for f in filings], "accessionNumber": [f[1] for f in filings],
        "filingDate": [f[2] for f in filings], "reportDate": [f[3] for f in filings]}}}


def _table(rows: list[tuple[str, str, int, str, str | None]]) -> bytes:
    """rows: (issuer, cusip, shares, SH|PRN, putCall)."""
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<informationTable xmlns="http://www.sec.gov/edgar/document/thirteenf/informationtable">']
    for name, cusip, shares, kind, pc in rows:
        out.append(f"<infoTable><nameOfIssuer>{name}</nameOfIssuer><titleOfClass>COM</titleOfClass>"
                   f"<cusip>{cusip}</cusip><value>{shares * 100}</value><shrsOrPrnAmt><sshPrnamt>{shares}</sshPrnamt>"
                   f"<sshPrnamtType>{kind}</sshPrnamtType></shrsOrPrnAmt>"
                   + (f"<putCall>{pc}</putCall>" if pc else "") + "</infoTable>")
    out.append("</informationTable>")
    return "\n".join(out).encode()


TICKERS = {"0": {"cik_str": 1, "ticker": "AAPL", "title": "Apple Inc."},
           "1": {"cik_str": 2, "ticker": "NVDA", "title": "NVIDIA CORP"},
           "2": {"cik_str": 3, "ticker": "OXY", "title": "OCCIDENTAL PETROLEUM CORP /DE/"},
           "3": {"cik_str": 4, "ticker": "KO", "title": "COCA COLA CO"},
           "4": {"cik_str": 5, "ticker": "GOOGL", "title": "Alphabet Inc."},
           "5": {"cik_str": 5, "ticker": "GOOG", "title": "Alphabet Inc."}}

# Berkshire (cik 1067983) and Allstate (cik 899051): two quarters each
TABLES = {
    "000095012326000001": _table([("APPLE INC", "037833100", 900, "SH", None), ("NVIDIA CORP", "67066G104", 500, "SH", None),
                                  ("COCA COLA CO", "191216100", 1000, "SH", None), ("APPLE INC", "037833100", 50, "SH", "Call"),
                                  ("SOME BOND", "000000AA1", 10_000, "PRN", None)]),
    "000095012326000002": _table([("APPLE INC", "037833100", 1000, "SH", None), ("COCA COLA CO", "191216100", 1000, "SH", None),
                                  ("OCCIDENTAL PETE CORP", "674599105", 300, "SH", None)]),
    "000089905126000003": _table([("NVIDIA CORP", "67066G104", 200, "SH", None), ("ALPHABET INC", "02079K305", 100, "SH", None)]),
    "000089905126000004": _table([("NVIDIA CORP", "67066G104", 100, "SH", None), ("ALPHABET INC", "02079K305", 100, "SH", None)]),
}
SUBS = {
    "1067983": _submissions("BERKSHIRE HATHAWAY INC", [
        ("13F-HR", "0000950123-26-000001", "2026-11-14", "2026-09-30"),
        ("13F-HR/A", "0000950123-26-000009", "2026-10-01", "2026-06-30"),
        ("13F-HR", "0000950123-26-000002", "2026-08-14", "2026-06-30"),
        ("10-Q", "0000950123-26-000005", "2026-08-01", "2026-06-30")]),
    "899051": _submissions("ALLSTATE CORP", [
        ("13F-HR", "0000899051-26-000003", "2026-11-10", "2026-09-30"),
        ("13F-HR", "0000899051-26-000004", "2026-08-10", "2026-06-30")]),
}


def sec_transport(log: list[httpx.Request]) -> httpx.MockTransport:
    def h(req: httpx.Request) -> httpx.Response:
        log.append(req)
        p = req.url.path
        if req.url.host == "data.sec.gov" and p.startswith("/submissions/CIK"):
            cik = str(int(p.removeprefix("/submissions/CIK").removesuffix(".json")))
            return httpx.Response(200, json=SUBS[cik]) if cik in SUBS else httpx.Response(404)
        if p == "/files/company_tickers.json":
            return httpx.Response(200, json=TICKERS)
        if p.endswith("/index.json"):
            return httpx.Response(200, json={"directory": {"item": [
                {"name": "primary_doc.xml", "size": "99999"}, {"name": "infotable.xml", "size": "2000"},
                {"name": "0000950123-26-000001-index.html", "size": "1"}]}})
        if p.endswith("/infotable.xml"):
            acc = p.split("/")[-2]
            return httpx.Response(200, content=TABLES[acc]) if acc in TABLES else httpx.Response(404)
        return httpx.Response(404)

    return httpx.MockTransport(h)


def test_sec_parsing_helpers() -> None:
    assert valid_user_agent(UA) and not valid_user_agent("no contact") and not valid_user_agent(None)
    assert not valid_user_agent("Bad\nHeader a@b.c")
    name, filings = parse_submissions(SUBS["1067983"], "1067983")
    assert name == "BERKSHIRE HATHAWAY INC"
    assert [f.accession for f in filings] == ["0000950123-26-000001", "0000950123-26-000002"]  # no 13F-HR/A
    assert norm_name("AMAZON COM INC") == norm_name("Amazon.com, Inc.")
    tm = ticker_map(TICKERS)
    assert tm[norm_name("NVIDIA CORP")] == "NVDA" and tm[norm_name("ALPHABET INC")] == "GOOGL"
    pos = parse_info_table(TABLES["000095012326000001"])
    assert pos["037833100"].shares == 900  # the call-option row is not a share holding
    assert "000000AA1" not in pos  # bond principal amounts are not shares
    with pytest.raises(SecError):
        parse_info_table(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><informationTable/>')
    assert pick_table({"directory": {"item": [{"name": "primary_doc.xml", "size": "9"},
                                              {"name": "form13f.xml", "size": "5"}]}}) == "form13f.xml"
    assert pick_table({"directory": {"item": [{"name": "../x.xml", "size": "5"}]}}) is None


def test_issuer_names_match_listed_companies() -> None:
    """13F issuer names that went unmatched in live filings (Markel, Berkshire, Loews) vs listed names."""
    listed = {str(i): {"ticker": tk, "title": title} for i, (tk, title) in enumerate([
        ("DIS", "Walt Disney Co"), ("TXN", "TEXAS INSTRUMENTS INC"), ("UNP", "UNION PACIFIC CORP"),
        ("LOW", "LOWES COMPANIES INC"), ("NSC", "NORFOLK SOUTHERN CORP"), ("ITW", "ILLINOIS TOOL WORKS INC"),
        ("DG", "DOLLAR GENERAL CORP"), ("ODFL", "OLD DOMINION FREIGHT LINE, INC."),
        ("JEF", "Jefferies Financial Group Inc."), ("CHKP", "CHECK POINT SOFTWARE TECHNOLOGIES LTD"),
        ("M", "Macy's, Inc."), ("SIRI", "Sirius XM Holdings Inc."), ("DHI", "HORTON D R INC /DE/"),
        ("NYT", "NEW YORK TIMES CO"), ("FNV", "FRANCO NEVADA Corp"), ("MMC", "MARSH & MCLENNAN COMPANIES, INC."),
        ("BAM", "Brookfield Asset Management Ltd."), ("IBM", "INTERNATIONAL BUSINESS MACHINES CORP"),
        ("NTRS", "NORTHERN TRUST CORP"), ("COST", "COSTCO WHOLESALE CORP /NEW"), ("LPX", "LOUISIANA-PACIFIC CORP"),
        ("CVX", "CHEVRON CORP"), ("FA", "First American Corp"), ("AF", "American First Corp"),
        ("META", "Meta Platforms, Inc."), ("GOOGL", "Alphabet Inc."), ("FDS", "FACTSET RESEARCH SYSTEMS INC"),
        ("ACN", "Accenture plc"), ("APD", "AIR PRODUCTS & CHEMICALS, INC."),
        ("EPD", "ENTERPRISE PRODUCTS PARTNERS L.P."), ("BK", "Bank of New York Mellon Corp"),
        ("CBOE", "Cboe Global Markets, Inc."), ("CNI", "CANADIAN NATIONAL RAILWAY CO"), ("ITIC", "INVESTORS TITLE CO"),
        ("TSM", "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD"), ("AB1", "ALPHA BETA GAMMA DELTA EPSILON INC"),
        ("AB2", "ALPHA BETA GAMMA DELTA EPSILON TWO INC"),
    ])}
    tm = ticker_map(listed)
    for filed, ticker in [
        ("DISNEY WALT CO", "DIS"), ("TEXAS INSTRS INC", "TXN"), ("UNION PAC CORP", "UNP"), ("LOWES COS INC", "LOW"),
        ("NORFOLK SOUTHN CORP", "NSC"), ("ILLINOIS TOOL WKS INC", "ITW"), ("DOLLAR GEN CORP", "DG"),
        ("OLD DOMINION FREIGHT LINE IN", "ODFL"), ("JEFFERIES FINANCIAL GROUP IN", "JEF"),
        ("CHECK POINT SOFTWARE TECH LT", "CHKP"), ("MACYS INC", "M"), ("SIRIUSXM HOLDINGS INC", "SIRI"),
        ("D R HORTON INC", "DHI"), ("NEW YORK TIMES CO", "NYT"), ("FRANCO NEV CORP", "FNV"),
        ("MARSH & MCLENNAN COS INC", "MMC"), ("BROOKFIELD ASSET MANAGMT LTD", "BAM"),
        ("INTERNATIONAL BUSINESS MACHS", "IBM"), ("NORTHERN TR CORP", "NTRS"), ("COSTCO WHSL CORP NEW", "COST"),
        ("LOUISIANA PAC CORP", "LPX"), ("CHEVRON CORP NEW", "CVX"), ("FIRST AMERN CORP", None),
        ("META PLATFORMS CL A ORD", "META"), ("ALPHABET CL A ORD", "GOOGL"), ("FACTSET RESH SYS INC", "FDS"),
        ("ACCENTURE PLC IRELAND", "ACN"), ("AIR PRODUCTS AND CHEMICALS I", "APD"),
        ("ENTERPRISE PRODS PARTNERS L", "EPD"), ("BANK OF NY MELLON CORP", "BK"), ("CBOE GLOBAL MKTS INC", "CBOE"),
        ("CANADIAN NATL RY CO", "CNI"), ("INVESTORS TITLE CO NC", "ITIC"),
        ("TAIWAN SEMICONDUCTOR MANUFAC", "TSM"),  # cut off mid-word: the one listed name starting so
        ("ALPHA BETA GAMMA DELTA EPSIL", None),  # two listed names start so: ambiguous
        ("TAIWAN SEMI", None),  # too short to have been cut off: no prefix guessing
    ]:
        assert lookup_ticker(tm, filed) == ticker, filed
    # reordered words shared by two companies are ambiguous: never matched loosely
    assert lookup_ticker(tm, "FIRST AMERICAN CORP") == "FA" and lookup_ticker(tm, "AMERICAN FIRST CORP") == "AF"
    assert "~AMER FIRST" not in tm


async def test_improved_matching_clears_old_13f_holdings(sf: SessionFactory) -> None:
    """Quarters matched with different rules would show newly matched stocks as new buying."""
    from trading_ai.core.migrate import _v5_reread_13f

    async with sf() as s:
        s.add(InstitutionFiling(accession="0000950123-26-000001", cik="1067983", filer="BERKSHIRE HATHAWAY INC",
                                period="2026-09-30", filed_on="2026-11-14", status="stored", positions=1, fetched_at=NOW))
        s.add(InstitutionHolding(accession="0000950123-26-000001", cik="1067983", period="2026-09-30",
                                 symbol="US:AAPL", shares=10.0, value_usd=1000.0))
        await s.commit()
        engine = s.bind
    async with engine.begin() as conn:  # type: ignore[union-attr]
        assert await _v5_reread_13f(conn) == {"holdings_cleared": 1, "filings_cleared": 1}
    async with sf() as s:
        assert (await s.execute(select(InstitutionFiling))).first() is None


def test_sec_client_allowlist_and_contact() -> None:
    SecClient.check_url(httpx.URL("https://data.sec.gov/submissions/CIK0001067983.json"))
    SecClient.check_url(httpx.URL("https://www.sec.gov/Archives/edgar/data/1067983/x/index.json"))
    for bad in ("https://www.sec.gov/cgi-bin/browse-edgar", "https://evil.example/submissions/x",
                "http://data.sec.gov/submissions/CIK1.json", "https://www.sec.gov/Archives/edgar/data/../x"):
        with pytest.raises(SecError):
            SecClient.check_url(httpx.URL(bad))
    with pytest.raises(SecError):
        SecClient("no contact here")


# ------------------------------------------------------------------ the service, end to end
def _sm_cfg(cfg: AppConfig, **kw: Any) -> AppConfig:
    from trading_ai.core.config import InstitutionConfig
    sm = SmartMoneyConfig(institutions=[
        InstitutionConfig(cik=1067983, name="Berkshire Hathaway", kind="conviction", weight=2.0),
        InstitutionConfig(cik=899051, name="Allstate", kind="insurer", weight=1.0)], **kw)
    return cfg.model_copy(update={"smart_money": sm})


class Clock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


async def test_service_reads_reports_and_holdings_then_scores(cfg: AppConfig, sf: SessionFactory) -> None:
    hlog: list[str] = []
    slog: list[httpx.Request] = []
    clock = Clock(NOW)
    svc = SmartMoneyService(
        _sm_cfg(cfg), sf, Settings(sec_user_agent=None),
        house=HouseClient(transport=house_transport(hlog), gap_s=0),
        clock=clock, sleep=_no_sleep)
    try:
        info = await svc.step()
        assert info["sec"]["status"] == "unavailable" and "SEC_USER_AGENT" in info["sec"]["reason"]
        assert info["house"]["status"] == "ok"
        # only reports filed in the lookback window; the annual report and the January one are skipped
        assert sorted(p.rsplit("/", 1)[-1] for p in hlog if "ptr-pdfs" in p) == [
            "20031001.pdf", "20031002.pdf", "8221234.pdf"]
        async with sf() as s:
            reports = {r.report_id: r.status for r in (await s.execute(select(DisclosureReport))).scalars()}
            trades = list((await s.execute(select(PoliticianTrade))).scalars())
        assert reports == {"20031001": "parsed", "20031002": "parsed", "8221234": "unreadable"}
        assert {t.symbol for t in trades} >= {"US:NVDA", "US:AAPL", "US:MSFT", "US:TSLA", "US:SPY"}
        assert all(t.disclosed_on in ("2026-11-10", "2026-11-12") for t in trades)

        # nothing is fetched twice
        n = len(hlog)
        clock.t += 7 * 3600
        await svc.step()
        assert [p for p in hlog[n:] if "ptr-pdfs" in p] == []

        # politicians only so far: NVDA bought by two members, AAPL sold by one
        async with sf() as s:
            sig = {r.symbol: r for r in (await s.execute(select(SmartSignal))).scalars()}
        assert sig["US:NVDA"].pol_buyers == 2 and sig["US:NVDA"].score == pytest.approx(2 / 4, abs=1e-3)
        assert sig["US:AAPL"].pol_sellers == 1 and sig["US:AAPL"].score == pytest.approx(-1 / 3, abs=1e-3)
        assert sig["US:MSFT"].pol_buyers == 1  # a call option bought counts as buying
        assert sig["US:TSLA"].pol_sellers == 1  # a put option bought counts as selling
        assert "US:XYZ" not in sig  # bonds and other asset types never count
    finally:
        await svc.close()

    # with the owner's SEC contact: two quarters per institution, compared by shares
    svc = SmartMoneyService(_sm_cfg(cfg, house_enabled=False), sf, Settings(sec_user_agent=UA),
                            sec=SecClient(UA, transport=sec_transport(slog), gap_s=0), clock=clock, sleep=_no_sleep)
    try:
        info = await svc.step()
        assert info["sec"]["status"] == "ok", info
        assert all(r.headers["user-agent"] == UA for r in slog)
        async with sf() as s:
            filings = {f.accession: f for f in (await s.execute(select(InstitutionFiling))).scalars()}
            hold = {(h.accession, h.symbol): h.shares for h in (await s.execute(select(InstitutionHolding))).scalars()}
            sig = {r.symbol: r for r in (await s.execute(select(SmartSignal))).scalars()}
        assert set(filings) == {"0000950123-26-000001", "0000950123-26-000002", "0000899051-26-000003",
                                "0000899051-26-000004"}
        assert hold[("0000950123-26-000001", "US:AAPL")] == 900
        # Berkshire: NVDA new (+2), AAPL -10% (cut 2), OXY sold out (cut 2), KO unchanged
        # Allstate: NVDA doubled (+1), GOOGL unchanged
        assert sig["US:NVDA"].inst_adds == 3.0 and sig["US:NVDA"].pol_buyers == 2
        assert sig["US:NVDA"].score == pytest.approx(((2 / 4) + (3 / 5)) / 2, abs=1e-3)
        assert sig["US:AAPL"].inst_cuts == 2.0
        assert sig["US:OXY"].inst_cuts == 2.0 and sig["US:OXY"].pol_buyers == 0
        assert "US:KO" not in sig and "US:GOOGL" not in sig
        assert sig["US:NVDA"].detail["institutions"]["added"] == ["Allstate", "Berkshire Hathaway"]
        # tomorrow: nothing new is downloaded for filings already stored
        n = len(slog)
        clock.t += 25 * 3600
        await svc.step()
        assert not [r for r in slog[n:] if r.url.path.endswith(".xml")]
    finally:
        await svc.close()

    assert await strong_tips(sf, "us", 10) == ["US:NVDA"]  # strong AND backed by more than one buyer
    assert await strong_tips(sf, "us", 0) == []


async def test_signal_window_follows_the_disclosure_date(cfg: AppConfig, sf: SessionFactory) -> None:
    async with sf() as s:
        for i, (member, disclosed, action) in enumerate([
                ("A", "2026-11-01", "buy"), ("B", "2026-07-01", "buy"),  # B disclosed too long ago
                ("C", "2026-11-02", "buy"), ("C", "2026-11-03", "sell")]):  # C net: bought 15k, sold 1k
            s.add(PoliticianTrade(source="house", report_id=str(i), row=0, member=member, symbol="US:PLTR",
                                  asset_type="ST", action=action, option=None, owner=None, traded_on="2026-06-01",
                                  disclosed_on=disclosed, amount_min=15001 if action == "buy" else 1001,
                                  amount_max=None, detected_at=NOW))
        await s.commit()
    assert await compute_signals(sf, SmartMoneyConfig(), NOW) == 1
    async with sf() as s:
        sig = await s.get(SmartSignal, "US:PLTR")
    assert sig is not None and sig.pol_buyers == 2 and sig.pol_sellers == 0  # A and C; B is outside the window


# ------------------------------------------------------------------ automatic picks
def _cand(sym: str, size: float, tip: float = 0.0) -> auto.Candidate:
    return auto.Candidate(sym, size, 100.0, 0.0005, vol=0.25, avg_value=size, tip=tip,
                          tip_note="politicians 3 buying / 0 selling" if tip else None)


def test_tips_tilt_scores_and_trading_picks_but_only_by_the_weight() -> None:
    plain = auto.scores([_cand("US:A", 100.0)])["US:A"]
    assert auto.scores([_cand("US:A", 100.0, 0.3)])["US:A"] == pytest.approx(plain * 1.3)
    cands = [_cand("US:BIG", 1000.0), _cand("US:MID", 900.0), _cand("US:SMALL", 850.0, 0.15), _cand("US:TINY", 100.0, 0.3)]
    prop = auto.propose_trading(TradingConfig(symbols_mode="auto", auto={"count": 2}), "us", cands, set())
    assert prop is not None and prop.symbols == ["US:BIG", "US:SMALL"]  # 850 x 1.15 beats MID's 900; TINY stays out
    assert any("smart-money tips" in e and "SMALL" in e for e in prop.explanation)
    inv = auto.propose_investing(InvestingConfig(allocation="auto", auto={"count": 2}), "us", cands, set(), 1.0)
    assert inv is not None and "US:SMALL" in inv.symbols


async def test_candidates_carry_tips_and_drop_stale_stocks(sf: SessionFactory) -> None:
    async with sf() as s:
        for sym, as_of in (("US:NVDA", "2026-11-20"), ("US:OLD", "2026-10-01"), ("US:ONE", "2026-11-20"),
                           ("US:DUMP", "2026-11-20")):
            s.add(Instrument(symbol=sym, market="us", currency="USD", name=sym, source_id=sym[3:].lower(), active=True,
                             liquidity={"daily_value": 1e9, "price": 100.0, "as_of": as_of}, updated_at=NOW))
        s.add(SmartSignal(symbol="US:NVDA", market="us", score=0.5, pol_buyers=2, pol_sellers=0, inst_adds=3.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        # one member's single trade is noise; two members selling is a tip
        s.add(SmartSignal(symbol="US:ONE", market="us", score=1 / 3, pol_buyers=1, pol_sellers=0, inst_adds=0.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        s.add(SmartSignal(symbol="US:DUMP", market="us", score=-0.5, pol_buyers=0, pol_sellers=2, inst_adds=0.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        await s.commit()
        cands = {c.symbol: c for c in await auto.load_candidates(s, "us", tip_weight=0.3, now=NOW)}
        assert set(cands) == {"US:NVDA", "US:ONE", "US:DUMP"}  # US:OLD has had no daily data for weeks
        assert cands["US:NVDA"].tip == pytest.approx(0.15) and "politicians 2 buying" in (cands["US:NVDA"].tip_note or "")
        assert cands["US:ONE"].tip == 0.0 and cands["US:ONE"].tip_note is None
        assert cands["US:DUMP"].tip == pytest.approx(-0.15) and cands["US:DUMP"].tip_note
        assert (await auto.load_candidates(s, "us", now=NOW))[0].tip == 0.0  # tips off -> no tilt
        pool = await auto.load_candidates(s, "us", with_vol_top=0, tip_weight=1.0, now=NOW)
        assert auto.tip_tags(pool) == ["DUMP-", "NVDA+"]


async def test_allocator_repicks_when_tips_change_at_most_weekly(cfg: AppConfig, sf: SessionFactory, limits: Any) -> None:
    from tests.test_us_universe import auto_us_books
    from tests.v2_helpers import Clock as V2Clock
    from trading_ai.core.models import Decision
    from trading_ai.risk.auto_allocator import AutoAllocator

    clock = V2Clock(NOW)
    await auto_us_books(cfg, sf, clock)
    async with sf() as s:
        for i, sym in enumerate(("US:SPY", "US:QQQ", "US:IWM", "US:DIA", "US:AAPL", "US:MSFT", "US:NVDA")):
            s.add(Instrument(symbol=sym, market="us", currency="USD", name=sym, source_id=sym[3:].lower(), active=True, updated_at=NOW,
                             liquidity={"daily_value": 5e9 - i * 1e8, "price": 100.0, "as_of": "2026-11-20"}))
        await s.commit()
    alloc = AutoAllocator(sf, limits, clock=clock, tip_weight=0.3, repick_days=7)
    assert await alloc.step() == {"investing:us": "updated", "trading:us": "updated"}

    async def decisions() -> list[Decision]:
        async with sf() as s:
            return list((await s.execute(select(Decision).where(Decision.kind == "auto_select")
                                         .order_by(Decision.id))).scalars())

    assert all(d.trigger["tips"] == [] for d in await decisions())
    clock.t += 3600
    assert await alloc.step() == {}  # fresh and no tips: nothing to do
    async with sf() as s:
        s.add(SmartSignal(symbol="US:NVDA", market="us", score=0.6, pol_buyers=3, pol_sellers=0, inst_adds=2.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        await s.commit()
    clock.t += 3600
    assert await alloc.step() == {}  # tips changed, but the last pick was 2 hours ago
    clock.t += 7 * 86400
    res = await alloc.step()
    assert set(res) == {"investing:us", "trading:us"}
    last = (await decisions())[-2:]
    assert all(d.trigger["tips"] == ["NVDA+"] and d.trigger["reason"] == "tips changed" for d in last)
    clock.t += 86400
    assert await alloc.step() == {}  # same tips: no re-pick until the refresh is due

    # decisions made before tips existed (no "tips" key) are re-picked straight away once tips appear
    async with sf() as s:
        for d in (await s.execute(select(Decision).where(Decision.kind == "auto_select"))).scalars():
            d.trigger = {k: v for k, v in d.trigger.items() if k != "tips"}
        await s.commit()
    clock.t += 60
    assert set(await alloc.step()) == {"investing:us", "trading:us"}


async def test_tips_wait_for_the_whole_report_backlog(cfg: AppConfig, sf: SessionFactory) -> None:
    """Scores from the first few reports would trigger early re-picks on a fraction of the data."""
    hlog: list[str] = []
    svc = SmartMoneyService(_sm_cfg(cfg, house_reports_per_step=1), sf, Settings(sec_user_agent=None),
                            house=HouseClient(transport=house_transport(hlog), gap_s=0), clock=Clock(NOW),
                            sleep=_no_sleep)
    try:
        info = await svc.step()
        assert info["signals"]["status"] == "waiting" and "2 politicians' reports" in info["signals"]["reason"]
        async with sf() as s:
            assert (await s.execute(select(SmartSignal))).first() is None
        await svc.step()
        info = await svc.step()
        assert info["signals"]["status"] == "ok"
        async with sf() as s:
            assert await s.get(SmartSignal, "US:NVDA") is not None
    finally:
        await svc.close()


async def test_heartbeat_stays_fresh_between_steps(cfg: AppConfig, sf: SessionFactory) -> None:
    """The keepalive beats through the sleep between steps (with the step's own status, not "working"):
    the 120 s step interval alone came close to the supervisor's 180 s stale-heartbeat restart."""
    seen: list[tuple[str, float]] = []

    async def sleep(_s: float) -> None:
        for _ in range(2):
            async with sf() as s:
                hb = await s.get(Heartbeat, "smartmoney")
                assert hb is not None
                seen.append((hb.status, hb.ts))
            await asyncio.sleep(0.15)
        raise asyncio.CancelledError

    svc = SmartMoneyService(_sm_cfg(cfg, house_enabled=False), sf, Settings(sec_user_agent=None),
                            clock=Clock(NOW), sleep=sleep)
    svc.keepalive_s = 0.02
    with pytest.raises(asyncio.CancelledError):
        await svc.run_forever()
    assert [st for st, _ in seen] == ["ok", "ok"]
    assert seen[1][1] > seen[0][1]  # beat again while sleeping


async def test_stock_splits_are_not_buying(cfg: AppConfig, sf: SessionFactory) -> None:
    async with sf() as s:
        for acc, period, filed in (("A1", "2026-06-30", "2026-08-14"), ("A2", "2026-09-30", "2026-11-14")):
            s.add(InstitutionFiling(accession=acc, cik="1067983", filer="BERKSHIRE", period=period, filed_on=filed,
                                    status="stored", positions=3, fetched_at=NOW))
        rows = [  # (accession, symbol, shares, value)
            ("A1", "US:SPLT", 100, 40_000), ("A2", "US:SPLT", 200, 40_000),    # 2-for-1 split, nothing bought
            ("A1", "US:MORE", 100, 40_000), ("A2", "US:MORE", 300, 60_000),    # split and 50% more shares
            ("A1", "US:RVRS", 1000, 10_000), ("A2", "US:RVRS", 100, 10_000),   # 1-for-10 reverse split
            ("A1", "US:DROP", 100, 40_000), ("A2", "US:DROP", 100, 25_000)]    # price fell 37%: no split
        for acc, sym, sh, v in rows:
            s.add(InstitutionHolding(accession=acc, cik="1067983", period="x", symbol=sym, shares=sh, value_usd=v))
        await s.commit()
    await compute_signals(sf, _sm_cfg(cfg).smart_money, NOW)
    async with sf() as s:
        sig = {r.symbol: r for r in (await s.execute(select(SmartSignal))).scalars()}
    assert set(sig) == {"US:MORE"} and sig["US:MORE"].inst_adds == 2.0


# ------------------------------------------------------------------ dashboard
async def test_api_smart_money(cfg: AppConfig, sf: SessionFactory) -> None:
    async with sf() as s:
        s.add(SmartSignal(symbol="US:NVDA", market="us", score=0.55, pol_buyers=2, pol_sellers=0, inst_adds=3.0,
                          inst_cuts=0.0, detail={"politicians": {"buyers": ["Jane Doe", "Rick Roe"], "sellers": []}},
                          as_of="2026-11-14", updated_at=NOW))
        s.add(SmartSignal(symbol="US:ONE", market="us", score=0.6, pol_buyers=1, pol_sellers=0, inst_adds=0.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        s.add(PoliticianTrade(source="house", report_id="1", row=0, member="Jane Doe", symbol="US:NVDA",
                              asset_type="ST", action="buy", option=None, owner="SP", traded_on="2026-10-20",
                              disclosed_on="2026-11-10", amount_min=15001, amount_max=50000, detected_at=NOW))
        s.add(InstitutionFiling(accession="0000950123-26-000001", cik="1067983", filer="BERKSHIRE HATHAWAY INC",
                                period="2026-09-30", filed_on="2026-11-14", status="stored", positions=40,
                                fetched_at=NOW))
        await s.commit()
    async with _client(_app(cfg, sf)) as c:
        r = await c.get("/api/v2/smart-money")
    assert r.status_code == 200
    body = r.json()
    assert body["tips"][0]["symbol"] == "US:NVDA" and body["tips"][0]["in_portfolio"] is False
    assert [(x["symbol"], x["used"]) for x in body["tips"]] == [("US:NVDA", True), ("US:ONE", False)]  # counted first
    assert body["trades"][0]["member"] == "Jane Doe" and body["trades"][0]["owner"] == "SP"
    berk = next(i for i in body["institutions"] if i["name"] == "Berkshire Hathaway")
    assert berk["period"] == "2026-09-30" and berk["positions"] == 40
    assert next(i for i in body["institutions"] if i["name"] == "Wells Fargo").get("period") is None


def test_desk_never_sees_report_text() -> None:
    """The desk gets numbers and dates only: free text from a PDF never reaches a model prompt."""
    import inspect

    from trading_ai.desk import runner
    src = inspect.getsource(runner.Desk._smart_money)
    assert "detail" not in src and "member" not in src


async def test_strong_tips_join_the_us_candidates(cfg: AppConfig, sf: SessionFactory) -> None:
    from tests.test_stock_feeds import TOKEN_VALUE, _cfg, _settings
    from tests.test_stock_feeds import _no_sleep as feed_sleep
    from tests.test_us_universe import ET as NY
    from tests.test_us_universe import SEEDS, eod_calls, handler
    from tests.v2_helpers import Clock as V2Clock
    from trading_ai.marketdata.stocks_service import StocksService
    from trading_ai.marketdata.tiingo import TiingoBudget, TiingoClient

    tipped, weak = SEEDS[-1], "US:ZZZZ"
    async with sf() as s:
        s.add(SmartSignal(symbol=tipped, market="us", score=0.6, pol_buyers=2, pol_sellers=0, inst_adds=1.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        s.add(SmartSignal(symbol=weak, market="us", score=0.1, pol_buyers=1, pol_sellers=0, inst_adds=0.0,
                          inst_cuts=0.0, detail={}, as_of="2026-11-14", updated_at=NOW))
        await s.commit()
    clock = V2Clock(datetime(2026, 11, 21, 11, 0, tzinfo=NY).timestamp())
    log: list[httpx.Request] = []
    tiingo = TiingoClient(TOKEN_VALUE, transport=httpx.MockTransport(handler(log, set())), sleep=feed_sleep(),
                          budget=TiingoBudget(clock=clock))
    svc = StocksService(_cfg(cfg, in_enabled=False, fx_enabled=False, us_universe=list(SEEDS[:-1])), sf, _settings(),
                        tiingo=tiingo, clock=clock, sleep=feed_sleep())
    try:
        await svc.step()
    finally:
        await svc.close()
    # the strongly tipped symbol gets daily history like the starter universe; the weak tip does not
    assert sorted(eod_calls(log)) == sorted(s[3:].lower() for s in SEEDS)
