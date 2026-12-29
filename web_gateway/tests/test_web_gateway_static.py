"""Static workbench hosting and API route precedence tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

import web_gateway.runtime as runtime_module
from tests.support.web_gateway_fakes import FakeDevicePlatform
from web_gateway.app import create_app
from web_gateway.config import parse_gateway_config

pytestmark = pytest.mark.unit

VALID_FRAMES = """\
default_frame: map1
transforms:
  - parent: map1
    child: map2
    translation: {x: 100.0, y: 20.0, z: 5.0}
    rotation_rpy_deg: {roll: 0.0, pitch: 0.0, yaw: 90.0}
"""


class _PlatformFactory:
    def __init__(self) -> None:
        self.platform = FakeDevicePlatform()
        self.start_calls = 0

    async def start(
        self,
        config: object,
        *,
        session: object = None,
        codec: object = None,
        event_consumer: object = None,
    ) -> FakeDevicePlatform:
        del config, session, codec, event_consumer
        self.start_calls += 1
        return self.platform


@asynccontextmanager
async def _running_client(app: Any) -> AsyncGenerator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://gateway.test",
        ) as client:
            yield client


def _static_app(tmp_path: Path) -> Any:
    (tmp_path / "frames.yaml").write_text(VALID_FRAMES, encoding="utf-8")
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><div id='root'></div>\n", encoding="utf-8")
    (web / "assets" / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (web / "favicon.svg").write_text("<svg></svg>\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8")
    config = parse_gateway_config(
        {
            "site_id": "site-a",
            "router": {"endpoint": "tcp/127.0.0.1:7447"},
            "frames_file": "frames.yaml",
            "static_dir": "web",
            "device_queries": {
                "max_concurrency": 8,
                "single_timeout_ms": 500,
                "total_timeout_ms": 2000,
            },
            "websocket": {"queue_capacity": 128},
        },
        base_dir=tmp_path,
    )
    return create_app(config)


@pytest.mark.asyncio
async def test_gateway_serves_static_ui_and_preserves_api_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The SPA fallback serves UI files without swallowing unknown API JSON errors."""
    factory = _PlatformFactory()
    monkeypatch.setattr(runtime_module, "PlatformClient", factory)
    app = _static_app(tmp_path)

    async with _running_client(app) as client:
        root = await client.get("/")
        assert root.status_code == 200
        assert root.headers["content-type"].startswith("text/html")
        assert "id='root'" in root.text

        deep_link = await client.get("/tasks/example")
        assert deep_link.status_code == 200
        assert deep_link.text == root.text

        asset = await client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "javascript" in asset.headers["content-type"]
        assert asset.text == "console.log('ok');\n"

        icon = await client.get("/favicon.svg")
        assert icon.status_code == 200
        assert icon.text == "<svg></svg>\n"

        missing_asset = await client.get("/assets/missing.js")
        assert missing_asset.status_code == 404
        assert missing_asset.text != root.text

        traversal = await client.get("/..%2Foutside.txt")
        assert traversal.status_code == 404
        assert traversal.text != "outside\n"

        missing_api = await client.get("/api/v1/not-a-route")
        assert missing_api.status_code == 404
        assert missing_api.headers["content-type"].startswith("application/json")
        assert missing_api.json() == {"detail": "Not Found"}

        bare_api = await client.get("/api/not-a-route")
        assert bare_api.status_code == 404
        assert bare_api.json() == {"detail": "Not Found"}

        frames = await client.get("/api/v1/frames")
        assert frames.status_code == 200
        assert frames.json()["default_frame"] == "map1"

    assert factory.start_calls == 1
    assert "/{path}" not in app.openapi()["paths"]
