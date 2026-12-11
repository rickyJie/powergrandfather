from csm.config import settings
from fastapi.testclient import TestClient

from mobile.oss_reader import create_app


def test_open_path_and_oss_url_use_same_standalone_preview(monkeypatch):
    monkeypatch.setattr(settings, "oss_base_url", "https://oss.example.test")
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        health = client.get("/healthz")
        assert health.status_code == 204
        assert health.headers["x-oss-reader"] == "1"
        assert 'name="uri"' in client.get("/").text
        for address in ["s3://reports/run/index.html", "https://oss.example.test/reports/run/index.html"]:
            page = client.get("/open", params={"uri": address})
            assert 'src="/api/files/oss/view/reports/run/index.html"' in page.text
            assert 'sandbox="allow-scripts"' in page.text
        assert "<iframe" not in client.get("/open", params={"uri": "https://another.example/reports/index.html"}).text


def test_credentials_and_prefix_apply_to_members_of_the_same_bucket():
    app = create_app(password="test-password", prefixes=("reports/run",))
    with TestClient(app, base_url="http://127.0.0.1", follow_redirects=False) as client:
        assert client.get("/").status_code == 401
        assert client.get("/healthz").status_code == 204
        auth = ("oss", "test-password")
        view = client.get("/api/files/oss/view/reports/run/index.html", auth=auth)
        assert view.status_code == 302
        outside = view.headers["location"].replace("/reports/run/", "/reports/another/")
        assert client.get(outside).status_code == 403
