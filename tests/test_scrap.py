import pytest

from discoger import scrap


class Resp:
    def __init__(self, status=200, text="", headers=None):
        self.status_code = status
        self.text = text
        self.headers = headers or {}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise Exception("HTTP %s" % self.status_code)


class Http:
    """Fake session returning queued responses; the last one repeats."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def get(self, url, timeout=None):
        self.calls += 1
        resp = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(resp, Exception):
            raise resp
        return resp


LISTING_HTML = """
<table class="mpitems">
  <tr><th>header</th></tr>
  <tr>
    <td>
      <a class="item_description_title" href="/sell/item/123456">Pink Floyd - Animals (LP, Album)</a>
      <p class="item_condition">
        <span class="mplabel">Media Condition:</span>
        <span class="has-tooltip">?</span>
        <span>Very Good Plus (VG+)</span>
        <span class="item_sleeve_condition">Near Mint (NM or M-)</span>
      </p>
    </td>
    <td class="seller_info"><ul><li>Ships From:France</li></ul></td>
    <td><span class="price" data-currency="EUR" data-pricevalue="25.00">25,00 EUR</span></td>
  </tr>
</table>
"""


def test_parses_listing():
    sales = scrap.check_sales(Http(Resp(text=LISTING_HTML)), "https://x", True, "42", "release")
    assert sales == [{
        "id": "123456",
        "price": "EUR 25.00",
        "url": "https://www.discogs.com/sell/item/123456",
        "media_condition": "Very Good Plus (VG+)",
        "sleeve_condition": "Near Mint (NM or M-)",
        "shipping_from": "France",
    }]


def test_every_listing_returned_newest_first():
    second = LISTING_HTML.split("<tr>", 2)[2].rsplit("</table>", 1)[0].replace("123456", "123999")
    html = LISTING_HTML.replace("</table>", "<tr>" + second + "</table>")
    sales = scrap.check_sales(Http(Resp(text=html)), "https://x", True, "42", "release")
    assert [s["id"] for s in sales] == ["123999", "123456"]


def test_no_listing_returns_empty():
    assert scrap.check_sales(Http(Resp(text="<html></html>")), "https://x", True, "42", "release") == []


def test_unofficial_skipped():
    html = LISTING_HTML.replace("Animals (LP, Album)", "Animals (LP, Unofficial Release)")
    assert scrap.check_sales(Http(Resp(text=html)), "https://x", True, "42", "release") == []
    sales = scrap.check_sales(Http(Resp(text=html)), "https://x", False, "42", "release")
    assert sales[0]["id"] == "123456"


def test_cloudflare_403_raises_without_retry(monkeypatch):
    monkeypatch.setattr(scrap.time, "sleep", lambda s: None)
    http = Http(Resp(status=403, headers={"cf-mitigated": "challenge"}))
    with pytest.raises(scrap.ScrapeError) as exc:
        scrap.check_sales(http, "https://x", True, "42", "master")
    assert exc.value.cloudflare is True
    assert exc.value.rate_limited is False
    assert http.calls == 1


def test_cloudflare_challenge_with_200_raises(monkeypatch):
    http = Http(Resp(headers={"cf-mitigated": "challenge"}))
    with pytest.raises(scrap.ScrapeError) as exc:
        scrap.check_sales(http, "https://x", True, "42", "release")
    assert exc.value.cloudflare is True


def test_transient_network_error_recovers(monkeypatch):
    monkeypatch.setattr(scrap.time, "sleep", lambda s: None)
    http = Http(ConnectionError("curl: (35) TLS connect error"), Resp(text=LISTING_HTML))
    sales = scrap.check_sales(http, "https://x", True, "42", "release")
    assert sales[0]["id"] == "123456"
    assert http.calls == 2


def test_persistent_network_error_raises(monkeypatch):
    monkeypatch.setattr(scrap.time, "sleep", lambda s: None)
    http = Http(ConnectionError("curl: (35) TLS connect error"))
    with pytest.raises(scrap.ScrapeError) as exc:
        scrap.check_sales(http, "https://x", True, "42", "release")
    assert exc.value.cloudflare is False
    assert http.calls == 3


def test_non_cloudflare_error(monkeypatch):
    monkeypatch.setattr(scrap.time, "sleep", lambda s: None)
    with pytest.raises(scrap.ScrapeError) as exc:
        scrap.check_sales(Http(Resp(status=500)), "https://x", True, "42", "release")
    assert exc.value.cloudflare is False


def test_rate_limit_429_counts_as_block_without_retry(monkeypatch):
    monkeypatch.setattr(scrap.time, "sleep", lambda s: None)
    http = Http(Resp(status=429))
    with pytest.raises(scrap.ScrapeError) as exc:
        scrap.check_sales(http, "https://x", True, "42", "release")
    assert exc.value.cloudflare is True
    assert exc.value.rate_limited is True
    assert http.calls == 1


def test_get_stats_api_error_means_no_data():
    # d=None makes the API call blow up: no data, never a fake change
    assert scrap.get_stats(None, "42", "release") is None


def test_get_stats_release_and_master():
    class D:
        _base_url = "https://api"

        def _get(self, url):
            if "/masters/" in url:
                return {"num_for_sale": 29, "lowest_price": 2.09}
            assert url.endswith("/marketplace/stats/42?curr_abbr=EUR")
            return {"num_for_sale": 1, "lowest_price": {"value": 40.0, "currency": "EUR"}}

    assert scrap.get_stats(D(), "42", "release") == {"num_for_sale": 1, "lowest_price": 40.0, "currency": "EUR"}
    assert scrap.get_stats(D(), "7", "master") == {"num_for_sale": 29, "lowest_price": 2.09, "currency": "USD"}


def test_get_stats_missing_count_is_no_data():
    class D:
        _base_url = "https://api"

        def _get(self, url):
            return {"num_for_sale": None, "lowest_price": None}

    assert scrap.get_stats(D(), "42", "release") is None
