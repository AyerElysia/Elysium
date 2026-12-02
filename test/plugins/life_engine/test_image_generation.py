"""Images API generation produces one validated, sendable local artifact."""

from __future__ import annotations

import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image

from plugins.life_engine.core.config import LifeEngineConfig
from plugins.life_engine.tools import image_generation
from plugins.life_engine.tools.image_generation import GenerateImageTool


@pytest.fixture
def image_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (16, 32), "blue").save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def generate_tool(tmp_path, monkeypatch):
    config = LifeEngineConfig.model_validate({
        "settings": {"workspace_path": str(tmp_path)},
        "image_generation": {"enabled": True},
    })
    tool = GenerateImageTool(plugin=SimpleNamespace(config=config))
    monkeypatch.setattr(image_generation, "get_model_set_by_name", lambda alias: [{
        "api_key": "test-only",
        "base_url": "https://images.example.test/v1",
        "model_identifier": "gpt-image-2.6-sunburst",
        "api_provider": "test-a6",
        "client_type": "openai",
    }] if alias == "a6-image-sunburst" else [])
    return tool


def install_transport(monkeypatch, handler):
    def http_client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(image_generation, "DefaultAsyncHttpxClient", http_client)


@pytest.mark.asyncio
async def test_real_image_http_contract_and_atomic_file(generate_tool, image_bytes, tmp_path, monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        assert request.url.path == "/v1/images/generations"
        assert request.headers["authorization"] == "Bearer test-only"
        assert json.loads(request.content) == {
            "model": "gpt-image-2.6-sunburst", "prompt": "蓝色方块", "n": 1,
            "size": "1024x1536", "quality": "low",
        }
        payload = {"data": [{"b64_json": base64.b64encode(image_bytes).decode("ascii")}]}
        return httpx.Response(200, json=payload)

    install_transport(monkeypatch, handle)
    success, result = await generate_tool.execute("蓝色方块", size="1024x1536", quality="low")
    assert success and len(calls) == 1
    path = Path(result["path"])
    assert path.parent == tmp_path / "runtime" / "generated_images"
    assert path.read_bytes() == image_bytes
    assert (result["width"], result["height"], result["mime_type"]) == (16, 32, "image/png")


@pytest.mark.asyncio
async def test_rejection_has_no_automatic_retry_or_sensitive_body(generate_tool, tmp_path, monkeypatch):
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(503, json={"error": {"message": "private upstream response"}})

    install_transport(monkeypatch, handle)
    assert await generate_tool.execute("shape") == (
        False, {"error": "ImageProviderRejected", "http_status": 503},
    )
    assert len(calls) == 1 and not (tmp_path / "runtime").exists()


@pytest.mark.parametrize("encoded", ["invalid@base64", "bm90IGFuIGltYWdl"])
@pytest.mark.asyncio
async def test_corrupt_response_does_not_publish(generate_tool, tmp_path, monkeypatch, encoded):
    install_transport(
        monkeypatch, lambda _: httpx.Response(200, json={"data": [{"b64_json": encoded}]}),
    )
    success, result = await generate_tool.execute("shape")
    assert not success and result["error"] in {"InvalidImagePayload", "InvalidImageBytes"}
    assert not (tmp_path / "runtime").exists()


def test_schema_only_exposes_image_request_fields():
    schema = GenerateImageTool.to_schema()["function"]
    params = schema["parameters"]
    assert schema["name"] == "generate_image"
    assert set(params["properties"]) == {
        "prompt", "size", "quality", "image_refs", "reference_paths", "audience_ref", "surface_ref",
    }
    assert params["required"] == ["prompt"]
    assert set(params["properties"]["size"]["enum"]) == {"1024x1024", "1536x1024", "1024x1536"}


@pytest.mark.asyncio
async def test_generated_reference_posts_multipart_and_saves_url_result(
    generate_tool, image_bytes, tmp_path, monkeypatch,
):
    source_dir = tmp_path / "runtime" / "generated_images"
    source_dir.mkdir(parents=True)
    source = source_dir / ("a" * 32 + ".png")
    source.write_bytes(image_bytes)

    def edit(request):
        assert request.url.path == "/v1/images/edits"
        assert 'name="image"; filename=' in request.content.decode("latin-1")
        assert b'gpt-image-2.6-sunburst' in request.content
        assert image_bytes in request.content
        return httpx.Response(200, json={"data": [{"url": "https://assets.example.test/out.png"}]})

    def download(request):
        assert request.url.host == "assets.example.test"
        assert "authorization" not in request.headers
        return httpx.Response(200, content=image_bytes)

    install_transport(monkeypatch, edit)
    class DownloadClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            kwargs.setdefault("transport", httpx.MockTransport(download))
            super().__init__(**kwargs)

    monkeypatch.setattr(image_generation.httpx, "AsyncClient", DownloadClient)
    generate_tool.plugin.config.image_generation.download_hosts = ["assets.example.test"]
    ok, result = await generate_tool.execute("edit", reference_paths=[str(source)])
    assert ok and Path(result["path"]).read_bytes() == image_bytes
    assert result["delivery"] == {"status": "not_requested"}


@pytest.mark.asyncio
async def test_unsafe_download_url_does_not_issue_get(generate_tool, monkeypatch):
    url = "https://assets.example.test@unapproved.example.test/out.png"
    install_transport(monkeypatch, lambda _: httpx.Response(200, json={"data": [{"url": url}]}))
    generate_tool.plugin.config.image_generation.download_hosts = ["assets.example.test"]
    assert await generate_tool.execute("image") == (False, {"error": "ImageDownloadHostNotAllowed"})


@pytest.mark.asyncio
async def test_direct_destination_validates_before_generation_and_failure_keeps_image(
    generate_tool, image_bytes, tmp_path, monkeypatch,
):
    calls = []
    payload = {"data": [{"b64_json": base64.b64encode(image_bytes).decode("ascii")}]}

    def handle(request):
        calls.append("generate")
        return httpx.Response(200, json=payload)

    async def prepare(tool, *, audience_ref, surface_ref):
        calls.append("prepare")
        assert tool is generate_tool and surface_ref == "surface:example"
        if audience_ref == "account:invalid":
            raise image_generation.ImageDeliveryUnavailable("ImageDeliveryDestinationUnavailable")
        return "verified"

    async def send(destination, *, path):
        calls.append("send")
        assert destination == "verified" and path.read_bytes() == image_bytes
        return {"status": "unknown"}

    install_transport(monkeypatch, handle)
    monkeypatch.setattr(image_generation, "prepare_image_delivery", prepare)
    monkeypatch.setattr(image_generation, "send_generated_image", send)
    assert await generate_tool.execute("image", audience_ref="account:invalid", surface_ref="surface:example") == (
        False, {"error": "ImageDeliveryDestinationUnavailable"},
    )
    assert calls == ["prepare"] and not (tmp_path / "runtime").exists()
    ok, result = await generate_tool.execute("image", audience_ref="account:example", surface_ref="surface:example")
    assert ok and result["delivery"] == {"status": "unknown"}
    assert calls == ["prepare", "prepare", "generate", "send"]
