from __future__ import annotations

# ruff: noqa: RUF001
import ipaddress
import socket
from urllib.parse import urlparse

from django.conf import settings
from rest_framework import serializers


def validate_ai_endpoint(url: str, *, provider: str) -> str:
    try:
        parsed = urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise serializers.ValidationError("模型地址或端口格式无效。") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise serializers.ValidationError("模型地址必须是合法的 HTTP/HTTPS 地址，且不能包含账号密码。")
    host = parsed.hostname.lower().rstrip(".")
    private_allowlist = {str(item).lower().rstrip(".") for item in settings.ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST}
    try:
        addresses = {item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)}
    except socket.gaierror as exc:
        raise serializers.ValidationError("模型地址无法完成 DNS 解析。") from exc
    blocked = [address for address in addresses if not ipaddress.ip_address(address).is_global]
    if blocked and host not in private_allowlist:
        if provider == "ollama":
            raise serializers.ValidationError(
                f"本地 Ollama 地址 {host} 未授权。请将主机名或 IP 加入后端 "
                "ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST（逗号分隔，不含端口），重启后端后重试。"
            )
        raise serializers.ValidationError("模型地址指向未授权的内网或本机服务，已拒绝访问。")
    return url.rstrip("/")
