"""FR-021 — Local-first bulk mirror with a last-good guarantee (F4 / local-first pillar).

Every bulk source's archive is fetched once to data/mirror/<source>/, kept as
last-good, and re-fetched only when stale. In steady state ingestion reads the
local mirror; on a network failure it falls back to the last-good copy so
coverage never regresses — and a run can be fully offline.
"""

from __future__ import annotations

import json
import pytest

from crible.ingest.mirror import MirrorError, fetch_if_stale
from crible.providers.edgar import is_ticker_directory
from crible.providers.fx import is_rates
from crible.providers.twse import is_report

URL = "https://example.test/archive.bin"


class FakeResp:
    def __init__(self, status: int, body: bytes, etag: str | None = None) -> None:
        self.status_code = status
        self._body = body
        self.headers = {"ETag": etag} if etag else {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size: int = 0):
        yield self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHttp:
    def __init__(self, body: bytes = b"data", fail: bool = False, etag: str | None = None) -> None:
        self.body = body
        self.fail = fail
        self.etag = etag
        self.calls = 0

    def stream(self, method: str, url: str, headers=None):
        self.calls += 1
        if self.fail:
            raise ConnectionError("offline")
        return FakeResp(200, self.body, self.etag)


def test_mirror_downloads_then_serves_from_cache(tmp_path) -> None:
    http = FakeHttp(body=b"companyfacts")
    r1 = fetch_if_stale(
        tmp_path,
        "edgar",
        "companyfacts.bin",
        URL,
        http=http,
        max_age_seconds=1e9,
        now=lambda: 1000.0,
    )
    assert r1.source == "downloaded"
    assert r1.path.read_bytes() == b"companyfacts"
    assert http.calls == 1

    # within max_age → served from the local mirror, no second network hit
    r2 = fetch_if_stale(
        tmp_path,
        "edgar",
        "companyfacts.bin",
        URL,
        http=http,
        max_age_seconds=1e9,
        now=lambda: 1500.0,
    )
    assert r2.source == "cached"
    assert http.calls == 1


def test_mirror_falls_back_to_last_good_when_offline(tmp_path) -> None:
    ok = FakeHttp(body=b"v1")
    fetch_if_stale(
        tmp_path,
        "gleif",
        "isin-lei.csv",
        URL,
        http=ok,
        max_age_seconds=0,
        now=lambda: 1000.0,
    )
    # stale (max_age 0) forces a re-fetch, but the network is down → last-good
    down = FakeHttp(fail=True)
    r = fetch_if_stale(
        tmp_path,
        "gleif",
        "isin-lei.csv",
        URL,
        http=down,
        max_age_seconds=0,
        now=lambda: 2000.0,
    )
    assert r.source == "last-good"
    assert r.path.read_bytes() == b"v1"
    assert down.calls == 1  # it did try


def test_mirror_without_last_good_raises_when_offline(tmp_path) -> None:
    with pytest.raises(MirrorError):
        fetch_if_stale(
            tmp_path,
            "gleif",
            "isin-lei.csv",
            URL,
            http=FakeHttp(fail=True),
            max_age_seconds=0,
            now=lambda: 1000.0,
        )


def test_mirror_aborts_a_response_over_the_size_ceiling(tmp_path) -> None:
    """A pathological/huge response must not fill the disk — the stream aborts
    past max_bytes and leaves no partial file behind."""
    with pytest.raises(MirrorError):
        fetch_if_stale(
            tmp_path,
            "edgar",
            "companyfacts.zip",
            URL,
            http=FakeHttp(body=b"x" * 5000),
            max_age_seconds=0,
            now=lambda: 1000.0,
            max_bytes=1000,
        )
    # no partial download left behind
    assert not (tmp_path / "mirror" / "edgar" / "companyfacts.zip").exists()
    assert (
        not list((tmp_path / "mirror" / "edgar").glob("*.tmp"))
        if (tmp_path / "mirror" / "edgar").exists()
        else True
    )


def test_mirror_closes_the_client_it_creates(tmp_path, monkeypatch) -> None:
    import httpx

    from crible.ingest.mirror import fetch_if_stale

    closed = []

    class Client:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def stream(self, method, url, headers=None):
            raise httpx.ConnectError("offline")

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(httpx, "Client", Client)
    (tmp_path / "mirror" / "x").mkdir(parents=True)
    (tmp_path / "mirror" / "x" / "a.zip").write_bytes(b"last-good")
    fetch_if_stale(tmp_path, "x", "a.zip", "https://example.invalid/a.zip", max_age_seconds=0)
    assert closed == [True]


def _zip() -> bytes:
    import io
    import zipfile

    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as archive:
        archive.writestr("a.csv", "x")
    return body.getvalue()


@pytest.mark.parametrize(
    ("name", "good", "answer"),
    [
        ("income.json", b'[{"code": "2330"}]', b""),
        ("income.json", b'[{"code": "2330"}]', b"[]"),
        ("income.json", b'[{"code": "2330"}]', b"<html>maintenance</html>"),
        ("income.json", b'[{"code": "2330"}]', b'[{"code": "23'),
        ("dfp.zip", _zip(), b""),
        ("dfp.zip", _zip(), b"<html>maintenance</html>"),
        ("dfp.zip", _zip(), _zip()[:-30]),
        ("rates.csv", b"USD,1.1", b""),
    ],
)
def test_an_answer_that_is_not_the_file_never_replaces_the_last_good_copy(
    tmp_path, name, good, answer
) -> None:
    """TWSE answered HTTP 200 with nothing: the mirror kept that for the
    last-good copy, and served it as fresh for a day."""

    def fetch(http, at: float):
        return fetch_if_stale(tmp_path, "twse", name, URL, http=http, max_age_seconds=100, now=lambda: at)

    fetch(FakeHttp(body=good, etag="v1"), 1000.0)
    kept = fetch(FakeHttp(body=answer, etag="v2"), 2000.0)
    assert (kept.source, kept.path.read_bytes()) == ("last-good", good)
    # still stale: the next run asks again, and says which copy it holds
    again = FakeHttp(body=good)
    assert fetch(again, 2001.0).source == "downloaded" and again.calls == 1
    assert [f.name for f in kept.path.parent.iterdir() if f.name.endswith(".tmp")] == []


@pytest.mark.parametrize(("name", "answer"), [("a.json", b""), ("a.zip", b"<html>"), ("a.csv", b"")])
def test_an_answer_that_is_not_the_file_is_an_outage_without_a_last_good_copy(tmp_path, name, answer) -> None:
    with pytest.raises(MirrorError, match="the answer is"):
        fetch_if_stale(tmp_path, "x", name, URL, http=FakeHttp(body=answer))
    assert not (tmp_path / "mirror" / "x" / name).exists()


def test_an_empty_copy_an_older_version_kept_is_fetched_again(tmp_path) -> None:
    folder = tmp_path / "mirror" / "twse"
    folder.mkdir(parents=True)
    (folder / "income.json").write_bytes(b"")
    (folder / "income.json.meta.json").write_text('{"etag": "v1", "fetched_at": 1000.0}')

    def fetch(http):
        return fetch_if_stale(
            tmp_path, "twse", "income.json", URL, http=http, max_age_seconds=1e9, now=lambda: 1001.0
        )

    with pytest.raises(MirrorError):
        fetch(FakeHttp(fail=True))
    assert fetch(FakeHttp(body=b"[1]")).path.read_bytes() == b"[1]"


REPORT = '[{"公司代號": "2330", "年度": "114", "季別": "4", "營業收入": "1"}]'.encode()
RATES = b'{"base": "EUR", "rates": {"USD": 1.1}}'
TICKERS = b'{"0": {"ticker": "TM", "cik_str": 1094517, "financial_currency": "JPY"}}'


@pytest.mark.parametrize(
    ("expects", "good", "answer"),
    [
        (is_report, REPORT, b'{"error": "maintenance"}'),
        (is_report, REPORT, b'[{"error": "maintenance"}]'),
        (is_report, REPORT, b'["maintenance"]'),
        (is_report, REPORT, b'"maintenance"'),
        (is_rates, RATES, b'{"message": "not found"}'),
        (is_rates, RATES, b'{"base": "EUR", "rates": {}}'),
        (is_rates, RATES, b'{"base": "EUR", "rates": {"USD": null}}'),
        (is_ticker_directory, TICKERS, b'{"error": "maintenance"}'),
        (is_ticker_directory, TICKERS, b'[{"ticker": "TM"}]'),
    ],
)
def test_json_without_the_expected_data_never_replaces_the_last_good_copy(
    tmp_path, expects, good, answer
) -> None:
    """TWSE answered HTTP 200 with {"error": "maintenance"}: JSON, and not
    empty. It replaced the reports, and was served as fresh for a day."""

    def fetch(http, at: float):
        return fetch_if_stale(
            tmp_path, "s", "a.json", URL, http=http, max_age_seconds=100, now=lambda: at, expects=expects
        )

    with pytest.raises(MirrorError, match="not the data asked for"):
        fetch(FakeHttp(body=answer), 900.0)
    fetch(FakeHttp(body=good, etag="v1"), 1000.0)
    kept = fetch(FakeHttp(body=answer, etag="v2"), 2000.0)
    assert (kept.source, kept.path.read_bytes()) == ("last-good", good)

    # an older version stored it: it is asked again, and never served
    kept.path.write_bytes(answer)
    with pytest.raises(MirrorError):
        fetch(FakeHttp(fail=True), 1001.0)
    again = fetch(FakeHttp(body=good), 1001.0)
    assert (again.source, again.path.read_bytes()) == ("downloaded", good)


def test_the_sources_say_what_they_expect(tmp_path, monkeypatch) -> None:
    from crible.compute.snapshot import STATEMENT_CURRENCIES_FILE
    from crible.ingest import service
    from crible.providers.edgar import EdgarClient
    from crible.providers.fx import fetch_rates

    http = FakeHttp(body=b'{"error": "maintenance"}')
    monkeypatch.setattr(
        "httpx.Client", lambda **_: type("Client", (FakeHttp,), {"close": lambda self: None})(http.body)
    )
    with pytest.raises(MirrorError, match="not the data asked for"):
        fetch_rates(tmp_path, http=http)
    with pytest.raises(MirrorError, match="not the data asked for"):
        EdgarClient(http=http, cache_dir=tmp_path).company_tickers()
    with pytest.raises(MirrorError, match="not the data asked for"):
        service._heal_statement_currencies(tmp_path)
    assert not (tmp_path / "mirror" / "/".join(STATEMENT_CURRENCIES_FILE)).exists()


# ------------------------------------------- the currencies of the statements


def _directory(count: int, currencies: int) -> bytes:
    entries = [{"ticker": f"T{n}", "cik_str": n, "financial_currency": "USD"} for n in range(count)]
    for entry in entries[currencies:]:
        entry["financial_currency"] = ""
    return json.dumps(dict(enumerate(entries))).encode()


def test_a_ticker_directory_that_lost_its_currencies_replaces_nothing(tmp_path, monkeypatch) -> None:
    """The tickers were all there, so it was taken for the directory: every
    American receipt went back to a dollar price on statements in yen."""
    from crible.compute.snapshot import load_statement_currencies
    from crible.ingest import service

    served, whole = {}, _directory
    entry = {"ticker": "T", "cik_str": 1, "financial_currency": "USD"}
    one = json.dumps(dict.fromkeys(range(10_000), entry)).encode()
    monkeypatch.setattr(
        "httpx.Client", lambda **_: type("Client", (FakeHttp,), {"close": lambda self: None})(served["body"])
    )
    meta = tmp_path / "mirror/defeatbeta/company_tickers.json.meta.json"

    def night(count: int, currencies: int):
        meta.unlink(missing_ok=True)  # the published dataset has no date for it
        served["body"] = _directory(count, currencies)
        return service._heal_statement_currencies(tmp_path), len(load_statement_currencies(tmp_path))

    with pytest.raises(MirrorError, match="not the data asked for"):
        night(100, 0)  # nor does it make a first copy
    # and a first copy is held to the same: nothing is there to compare it with
    with pytest.raises(MirrorError, match="not the data asked for"):
        night(10_000, 1)
    assert night(10_000, 10_000) == ("downloaded", 10_000)
    for lost in ((10_000, 0), (10_000, 7_999), (7_999, 7_999)):
        told, held = night(*lost)
        assert held == 10_000 and "not the data asked for" in told["last_good"]
    # ten thousand entries of one ticker are one currency for the compute
    monkeypatch.setattr(f"{__name__}._directory", lambda *_: one)
    told, held = night(10_000, 10_000)
    assert held == 10_000 and "not the data asked for" in told["last_good"]
    monkeypatch.setattr(f"{__name__}._directory", whole)
    assert night(10_000, 8_000) == ("downloaded", 8_000)


def test_the_last_failure_stands_until_the_source_answers(tmp_path) -> None:
    from crible.ingest.mirror import last_failure

    def fetch(http, at: float):
        return fetch_if_stale(tmp_path, "x", "a.bin", URL, http=http, max_age_seconds=10, now=lambda: at)

    class Unchanged(FakeHttp):
        def stream(self, method, url, headers=None):
            return FakeResp(304, b"")

    fetch(FakeHttp(etag="v1"), 0)
    assert last_failure(tmp_path, "x", "a.bin") is None
    assert fetch(FakeHttp(fail=True), 100).source == "last-good"
    assert last_failure(tmp_path, "x", "a.bin")
    assert fetch(Unchanged(), 200).source == "cached"
    assert last_failure(tmp_path, "x", "a.bin") is None
