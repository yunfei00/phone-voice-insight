import base64
import socket
from typing import Any

import httpx
import pytest
from ai.providers.base import AIProviderError
from ai.providers.ollama import OllamaProvider
from ai.providers.openai_compatible import OpenAICompatibleProvider
from ai.schemas.review_analysis import ReviewAnalysisInput, VisionImage
from django.test import override_settings

from apps.analysis.services import vision_input


def _request(*, with_images: bool = True) -> ReviewAnalysisInput:
    return ReviewAnalysisInput(
        review_id="1",
        product_model="test",
        content="test content",
        source="honor",
        record_type="THREAD",
        author_role="USER",
        images=[VisionImage(mime_type="image/png", data_base64="aW1hZ2U=")] if with_images else [],
    )


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("with_images", [False, True])
def test_provider_image_request_format(monkeypatch: pytest.MonkeyPatch, native: bool, with_images: bool) -> None:
    captured: dict[str, Any] = {}

    def post(url: str, **kwargs: Any) -> httpx.Response:
        captured.update(url=url, **kwargs)
        if native:
            return httpx.Response(200, json={"done": True, "message": {"content": "{}"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setattr(httpx, "post", post)
    cls = OllamaProvider if native else OpenAICompatibleProvider
    provider = cls(
        base_url="http://localhost:11434/v1",
        api_key="",
        model="test",
        timeout_seconds=60,
        temperature=0,
        max_output_tokens=100,
        supports_vision=True,
    )
    request = _request(with_images=with_images)
    assert "aW1hZ2U=" not in request.model_dump_json()
    response = provider.analyze_review(request, prompt="test")
    assert response.content == "{}"
    user = captured["json"]["messages"][1]
    if native:
        assert captured["url"].endswith("/api/chat")
        assert isinstance(user["content"], str)
        if with_images:
            assert user["images"] == ["aW1hZ2U="]
        else:
            assert "images" not in user
    elif with_images:
        assert user["content"][0]["type"] == "text"
        assert user["content"][1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,aW1hZ2U="}}
    else:
        assert isinstance(user["content"], str)


def test_text_model_refuses_image_payload() -> None:
    provider = OpenAICompatibleProvider(
        base_url="http://localhost:11434/v1",
        api_key="",
        model="test",
        timeout_seconds=60,
        temperature=0,
        max_output_tokens=100,
    )
    with pytest.raises(AIProviderError) as error:
        provider.analyze_review(_request(), prompt="test")
    assert error.value.code == "AI_VISION_NOT_SUPPORTED"


@override_settings(AI_VISION_IMAGE_HOSTS=["example.com"])
@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a.png",
        "https://example.com.evil.test/a.png",
        "https://127.0.0.1/a.png",
        "https://example.com:1234/a.png",
        "https://user@example.com/a.png",
        "https://example.com/a.png?token=secret",
    ],
)
def test_reject_unsafe_image_reference(url: str) -> None:
    with pytest.raises(ValueError):
        vision_input._validated_url(url)


@override_settings(AI_VISION_IMAGE_HOSTS=["example.com"])
def test_allowlisted_image_reference() -> None:
    assert vision_input._validated_url("https://cdn.example.com/a.png") == ("cdn.example.com", "/a.png")


def test_reject_private_dns_result(monkeypatch: pytest.MonkeyPatch) -> None:
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: addresses)
    with pytest.raises(ValueError):
        vision_input._public_ips("cdn.example.com")


def test_reject_nonimage_content() -> None:
    with pytest.raises(ValueError):
        vision_input._image_type(b"<html>login</html>", "image/png")
    with pytest.raises(ValueError):
        vision_input._image_type(b"\x89PNG\r\n\x1a\n", "text/html")


def test_load_image_limits_and_partial_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    data = {
        "attachment_parse_version": "honor-attachments-v1",
        "has_image": True,
        "image_count": 4,
        "image_attachments": [{"url": f"https://example.com/{i}.png"} for i in range(4)],
    }
    png = b"\x89PNG\r\n\x1a\n"
    urls = []

    def download(url: str, *, deadline: float, byte_limit: int) -> tuple[bytes, str]:
        assert deadline > 0
        assert byte_limit <= vision_input.MAX_IMAGE_BYTES
        urls.append(url)
        return png, "image/png"

    monkeypatch.setattr(vision_input, "_download_image", download)
    images, reason = vision_input.load_vision_images(data)
    assert len(urls) == len(images) == vision_input.MAX_IMAGES
    assert reason == "PARTIAL_IMAGES"
    assert base64.b64decode(images[0].data_base64) == png
    assert vision_input.attachment_urls({"image_attachments": data["image_attachments"]}) == []


@override_settings(
    AI_VISION_IMAGE_HOSTS=["example.com"],
    SSRF_ALLOWED_HOSTS=["cdn.example.com"],
    SSRF_ALLOWED_PRIVATE_IPS=["172.31.0.12", "127.0.0.1", "169.254.169.254"],
)
def test_image_dns_exact_private_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("172.31.0.12", 443))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: addresses)
    assert vision_input._public_ips("cdn.example.com") == ["172.31.0.12"]
    with pytest.raises(ValueError):
        vision_input._public_ips("other.example.com")
    with override_settings(AI_VISION_IMAGE_HOSTS=["other.com"]), pytest.raises(ValueError):
        vision_input._public_ips("cdn.example.com")
    for blocked in ("172.31.0.13", "127.0.0.1", "169.254.169.254"):
        addresses.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (blocked, 443)))
        with pytest.raises(ValueError):
            vision_input._public_ips("cdn.example.com")
        addresses.pop()
