from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app


def test_frontend_workbench_and_static_assets() -> None:
    with TestClient(app) as client:
        resp_index = client.get("/")
        assert resp_index.status_code == 200
        assert "text/html" in resp_index.headers.get("content-type", "")
        assert "/static/app.js" in resp_index.text

        resp_css = client.get("/static/styles.css")
        assert resp_css.status_code == 200

        resp_js = client.get("/static/app.js")
        assert resp_js.status_code == 200
