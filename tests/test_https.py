"""Start an app that only speaks HTTPS and reach it through the proxy."""

from pathlib import Path

import httpx
import pytest
from conftest import start

SEALED = Path(__file__).parent / "apps" / "sealed" / "docker-compose.yml"

pytestmark = pytest.mark.docker


def test_an_https_only_app_answers_through_the_proxy(run_id):
    url = start(run_id, SEALED, entry=("web", 8443))

    page = httpx.get(url)
    assert page.status_code == 200
    assert "hello from sealed" in page.text
    assert "x-unlatched-https" not in page.headers

    replay = httpx.get(url, headers={"X-Unlatched-Replay": "1"})
    assert replay.status_code == 200
    assert replay.headers.get("x-unlatched-https") == "1"

    inside = httpx.get(f"{url}/inside")
    assert inside.status_code == 302
    assert inside.headers["location"] == f"{url}/login"

    elsewhere = httpx.get(f"{url}/elsewhere")
    assert elsewhere.status_code == 403
    assert "location" not in elsewhere.headers

    seen = httpx.get(f"{url}/headers", headers={"Origin": url, "Referer": f"{url}/form"}).json()
    headers = {name.lower(): value for name, value in seen.items()}
    https_url = "https://" + url.removeprefix("http://")
    assert headers["host"] == url.removeprefix("http://")
    assert headers["origin"] == https_url
    assert headers["referer"] == f"{https_url}/form"
