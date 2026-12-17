"""Bounded, opt-in HTTPS image input for structured analysis; no image persistence."""

from __future__ import annotations

import base64
import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urlsplit

from ai.schemas.review_analysis import VisionImage
from django.conf import settings

MAX_IMAGES = 3
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_FETCH_SECONDS = 15


def attachment_urls(raw_data: object) -> list[str]:
    """Only use the versioned references collected from attachment DOM elements."""
    if not isinstance(raw_data, dict) or raw_data.get("attachment_parse_version") != "honor-attachments-v1":
        return []
    entries = raw_data.get("image_attachments")
    if not isinstance(entries, list):
        return []
    urls = []
    for entry in entries:
        if isinstance(entry, dict):
            url = entry.get("url")
            if isinstance(url, str) and url.startswith("https://") and url not in urls:
                urls.append(url)
    return urls


def has_image(raw_data: object) -> bool:
    return isinstance(raw_data, dict) and (raw_data.get("has_image") is True or bool(attachment_urls(raw_data)))


def _allowed_host(host: str) -> bool:
    return any(
        "." in suffix and (host == suffix or host.endswith("." + suffix)) for suffix in settings.AI_VISION_IMAGE_HOSTS
    )


def _validated_url(url: str) -> tuple[str, str]:
    if len(url) > 2048 or any(char.isspace() for char in url) or "\\" in url:
        raise ValueError("Invalid image reference")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or not host
        or not _allowed_host(host)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or parsed.query
        or parsed.fragment
        or not parsed.path.startswith("/")
    ):
        raise ValueError("Image reference not allowed")
    return host, parsed.path


_PRIVATE_RANGES = tuple(
    ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def _private_node(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip.version == network.version and ip in network for network in _PRIVATE_RANGES)


def _public_ips(host: str) -> list[str]:
    addresses = list(
        dict.fromkeys(str(result[4][0]) for result in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
    )
    if not addresses:
        raise ValueError("Missing image address")
    hosts = {name.lower().rstrip(".") for name in settings.SSRF_ALLOWED_HOSTS}
    pins = set(settings.SSRF_ALLOWED_PRIVATE_IPS)
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if ip.is_global and not ip.is_multicast and not ip.is_reserved:
            continue
        if not (_allowed_host(host) and host in hosts and str(ip) in pins and _private_node(ip)):
            raise ValueError("Non-public image address")
    return addresses


def _image_type(content: bytes, content_type: str) -> str:
    kind = (
        "image/png"
        if content.startswith(b"\x89PNG\r\n\x1a\n")
        else "image/jpeg"
        if content.startswith(b"\xff\xd8\xff")
        else "image/webp"
        if content.startswith(b"RIFF") and content[8:12] == b"WEBP"
        else ""
    )
    if not kind or content_type not in {kind, "application/octet-stream"}:
        raise ValueError("Unsupported image type")
    return kind


def _download_image(url: str, *, deadline: float, byte_limit: int) -> tuple[bytes, str]:
    host, path = _validated_url(url)
    addresses = _public_ips(host)
    timeout = min(5.0, deadline - time.monotonic())
    if timeout <= 0:
        raise TimeoutError("Image fetch deadline exceeded")
    # Pin the actual TCP connection to a checked IP; verify TLS/SNI
    # against the original allowlisted hostname. No redirects, proxies or cookies.
    context = ssl.create_default_context()
    conn = http.client.HTTPSConnection(host, timeout=timeout, context=context)
    raw_socket = socket.create_connection((addresses[0], 443), timeout=timeout)
    response: http.client.HTTPResponse | None = None
    try:
        tls_socket = context.wrap_socket(raw_socket, server_hostname=host)
        conn.sock = tls_socket
        conn.request(
            "GET",
            path,
            headers={
                "Accept": "image/png,image/jpeg,image/webp",
                "Accept-Encoding": "identity",
                "Referer": "https://club.honor.com/",
                "User-Agent": "PhoneVoiceInsight/1.0",
            },
        )
        response = conn.getresponse()
        if response.status != 200 or response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("Image response unavailable")
        length = response.getheader("Content-Length")
        if length is not None and (not length.isdigit() or int(length) > byte_limit):
            raise ValueError("Image too large")
        data = bytearray()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Image fetch deadline exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(min(5.0, remaining))
            chunk = response.read1(min(65536, byte_limit + 1 - len(data)))
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > byte_limit:
                raise ValueError("Image too large")
        content = bytes(data)
        mime_type = _image_type(content, response.getheader("Content-Type", "").split(";", 1)[0].strip().lower())
        return content, mime_type
    finally:
        if response is not None:
            response.close()
        conn.close()
        raw_socket.close()


def load_vision_images(raw_data: dict[str, object]) -> tuple[list[VisionImage], str]:
    """Return actual verified-format bytes in memory and a safe coverage reason."""
    urls = attachment_urls(raw_data)
    images: list[VisionImage] = []
    if not urls:
        return images, "IMAGE_REFERENCE_MISSING"
    deadline = time.monotonic() + MAX_FETCH_SECONDS
    used_bytes = 0
    for url in urls[:MAX_IMAGES]:
        remaining = min(MAX_IMAGE_BYTES, MAX_TOTAL_BYTES - used_bytes)
        if remaining <= 0 or time.monotonic() >= deadline:
            break
        try:
            content, mime_type = _download_image(url, deadline=deadline, byte_limit=remaining)
            image = VisionImage.model_validate(
                {"mime_type": mime_type, "data_base64": base64.b64encode(content).decode("ascii")}
            )
        except (ValueError, OSError, http.client.HTTPException):
            continue
        images.append(image)
        used_bytes += len(content)
    if not images:
        return images, "IMAGE_UNAVAILABLE"
    count = raw_data.get("image_count")
    expected = max(len(urls), count if isinstance(count, int) else 0)
    return images, "PARTIAL_IMAGES" if len(images) < expected else ""
