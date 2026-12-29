"""#255: USDA's listing address moved — `download-datasets.html` now 301s to `download-datasets`,
which 302s onto plain `http://` and answers 403 there. Every FDC fetcher died at its first step
because `latest_release` followed that chain into the 403. This test replays that chain: it fails
on any address USDA refuses and passes only on the one that answers the listing page."""

import httpx
import pytest

from fooddb.fetchers import fdc

PAGE = '<a href="/fdc-datasets/FoodData_Central_foundation_food_json_2025-12-18.zip">Foundation</a>'

# What fdc.nal.usda.gov currently answers, reproduced 6/6 in the issue.
CHAIN = {
    "https://fdc.nal.usda.gov/download-datasets.html": (301, "https://fdc.nal.usda.gov/download-datasets"),
    "https://fdc.nal.usda.gov/download-datasets": (302, "http://fdc.nal.usda.gov/download-datasets/"),
    "http://fdc.nal.usda.gov/download-datasets/": (403, None),
    "https://fdc.nal.usda.gov/download-datasets/": (200, PAGE),
}


def test_fdc_listing_address_survives_usda_redirects(monkeypatch):
    def usda(url: str, *, follow_redirects: bool = False, **_):
        while True:
            status, nxt = CHAIN[url]
            request = httpx.Request("GET", url)
            if status == 200 or not follow_redirects or nxt is None:
                return httpx.Response(status, text=PAGE if status == 200 else "", request=request)
            url = nxt

    monkeypatch.setattr(httpx, "get", usda)
    assert fdc.latest_release("foundation") == "FoodData_Central_foundation_food_json_2025-12-18.zip"


def test_fdc_listing_raises_usda_own_error_when_the_page_has_no_release(monkeypatch):
    monkeypatch.setattr(
        httpx, "get", lambda *a, **k: httpx.Response(200, text="<p>empty</p>", request=httpx.Request("GET", a[0])),
    )
    with pytest.raises(RuntimeError, match="no foundation release"):
        fdc.latest_release("foundation")
