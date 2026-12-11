from pathlib import Path

import httpx
import pytest
from csm.api import oss_preview
from csm.main import RequireClientHeaderMiddleware
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def preview(monkeypatch):
    seen = []
    files = {
        "/reports/run/index.html": ("text/html", b'<img src="chart.png">'),
        "/reports/run/chart.png": ("image/png", b"image data"),
        "/reports/run": ("text/html", b'<a href="/reports/run/notes.md">Notes</a>'),
        "/reports/run/notes.md": (
            "application/octet-stream", b"# Notes\n\n![Chart](chart.png)\n\n<script>bad()</script>",
        ),
    }

    def serve(request):
        seen.append(request)
        if request.url.path == "/reports/redirect":
            return httpx.Response(302, headers={"Location": "http://localhost/"})
        if request.url.path == "/reports/run/":
            return httpx.Response(302, headers={"Location": "/reports/run"})
        kind, body = files[request.url.path]
        return httpx.Response(200, headers={"Content-Type": kind}, stream=httpx.ByteStream(body))

    real_client = httpx.AsyncClient

    def client(**args):
        assert args["trust_env"] is False
        return real_client(transport=httpx.MockTransport(serve), **args)

    monkeypatch.setattr(oss_preview.httpx, "AsyncClient", client)
    monkeypatch.setattr(oss_preview.settings, "oss_base_url", "https://oss.example.test")
    monkeypatch.setattr(oss_preview.settings, "access_token", "test-token")
    app = FastAPI()
    app.add_middleware(RequireClientHeaderMiddleware)
    app.include_router(oss_preview.router)
    return TestClient(app, follow_redirects=False), seen


def test_preview_uses_local_urls_and_supports_assets_without_pgf_cookie(preview):
    client, seen = preview
    url = "/api/files/oss/view/reports/run/index.html"
    assert client.get(url).status_code == 401
    result = client.get(url, headers={"X-CSM-Token": "test-token"})
    assert result.status_code == 302
    location = result.headers["location"]
    assert location.startswith("/api/files/oss/content/")
    page = client.get(location)
    assert page.status_code == 200
    assert page.text == '<img src="chart.png">'
    assert "sandbox allow-scripts" in page.headers["content-security-policy"]
    sibling = str(Path(location).with_name("chart.png"))
    asset = client.get(sibling, headers={"Origin": "null"})
    assert asset.content == b"image data"
    assert asset.headers["access-control-allow-origin"] == "null"
    assert client.get(sibling.replace("/reports/", "/elsewhere/")).status_code == 403
    assert [req.url.host for req in seen] == ["oss.example.test", "oss.example.test"]
    assert all("x-csm-token" not in req.headers for req in seen)


def test_markdown_preview_and_source_download(preview):
    client, seen = preview
    url = "/api/files/oss/view/reports/run/notes.md"
    page = client.get(url, headers={"X-CSM-Token": "test-token"}, follow_redirects=True)
    assert "<h1>Notes</h1>" in page.text
    assert 'src="chart.png"' in page.text
    assert "<script>" not in page.text
    assert "sandbox;" in page.headers["content-security-policy"]
    download = client.get(
        url, params={"download": "true"}, headers={"X-CSM-Token": "test-token"}, follow_redirects=True,
    )
    assert download.text.startswith("# Notes")
    assert download.headers["content-disposition"].startswith("attachment;")
    assert [request.url.params.get("view") for request in seen] == ["raw", "raw"]


def test_upstream_redirect_does_not_leave_configured_oss(preview):
    client, seen = preview
    page = client.get(
        "/api/files/oss/view/reports/redirect",
        headers={"X-CSM-Token": "test-token"}, follow_redirects=True,
    )
    assert page.status_code == 502
    assert len(seen) == 1


def test_directory_index_links_stay_on_pgf(preview):
    client, _ = preview
    page = client.get(
        "/api/files/oss/view/reports/run/",
        headers={"X-CSM-Token": "test-token"}, follow_redirects=True,
    )
    assert page.status_code == 200
    href = page.text.split('"')[1]
    assert href.startswith("/api/files/oss/content/")
    assert "<h1>Notes</h1>" in client.get(href).text
