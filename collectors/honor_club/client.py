"""单并发、低频、无 Cookie 持久化的荣耀俱乐部公开 HTML 客户端。"""

from __future__ import annotations

import ipaddress
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from collectors.base import CollectorError

HONOR_HOST = "club.honor.com"
# Request the desktop HTML representation; this does not change access or rate-limit policy.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_ALLOWED_PATH_PATTERN = re.compile(r"^/cn/(?:threadtopic-\d+-\d+|thread-\d+-\d+-\d+)\.html$")
FORUM_PATH_PATTERN = re.compile(r"^/cn/forum-(5268|4508)-(\d+)\.html$")
_FORUM_QUERIES = {"", "filter=dateline", "filter=lastpost"}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 3
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_CHALLENGE_MARKERS = (
    "请输入验证码",
    "安全验证",
    "访问过于频繁",
    "请求过于频繁",
    "captcha",
)


class HonorAccessLimit(CollectorError):
    def __init__(self, status: int, retry_after: str) -> None:
        super().__init__(f"荣耀俱乐部拒绝公开页面请求 (HTTP {status})", code=f"HTTP_{status}")
        self.retry_after = retry_after


@dataclass(frozen=True)
class HonorHttpResponse:
    text: str
    url: str
    status_code: int
    elapsed_ms: int


def validate_honor_url(url: str) -> tuple[bool, str]:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False, "目标 URL 无法解析"

    try:
        hostname = (parsed.hostname or "").lower()
        has_custom_port = parsed.port is not None
    except ValueError:
        return False, "目标 URL 的主机或端口无效"

    if parsed.scheme != "https":
        return False, "只允许 https URL"
    if parsed.username or parsed.password or has_custom_port:
        return False, "目标 URL 不允许认证信息或自定义端口"
    if hostname != HONOR_HOST:
        return False, "只允许 club.honor.com 域名"
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        return False, "不允许 IP 地址目标"
    if FORUM_PATH_PATTERN.fullmatch(parsed.path):
        if parsed.query not in _FORUM_QUERIES or parsed.fragment:
            return False, "版块 URL 包含未验证的参数"
        return True, ""
    if not _ALLOWED_PATH_PATTERN.fullmatch(parsed.path):
        return False, "只允许荣耀话题页或帖子详情页"
    if parsed.query or parsed.fragment:
        return False, "目标 URL 不允许查询参数或片段"
    return True, ""


def _safe_redirect_url(url: str) -> tuple[str, str]:
    """校验站内跳转，并将已观察到的移动版 URL 归一为公开 canonical URL。"""
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise CollectorError("荣耀俱乐部返回无效跳转地址", code="UNEXPECTED_REDIRECT") from exc

    path = parsed.path
    if FORUM_PATH_PATTERN.fullmatch(path):
        if not validate_honor_url(url)[0]:
            raise CollectorError("荣耀俱乐部发生异常版块跳转", code="UNEXPECTED_REDIRECT")
        return url, url
    if path.startswith("/cn/cn/thread-"):
        path = path.removeprefix("/cn")
    if parsed.fragment or parsed.query not in {"", "mobile=2"}:
        raise CollectorError("荣耀俱乐部发生异常跳转, 已停止采集", code="UNEXPECTED_REDIRECT")

    canonical_url = parsed._replace(path=path, query="", fragment="").geturl()
    is_valid, _ = validate_honor_url(canonical_url)
    if not is_valid:
        raise CollectorError("荣耀俱乐部发生异常跳转, 已停止采集", code="UNEXPECTED_REDIRECT")
    request_url = parsed._replace(path=path, fragment="").geturl()
    return request_url, canonical_url


class HonorClubClient:
    def __init__(
        self,
        *,
        timeout_seconds: float = 15.0,
        user_agent: str = DEFAULT_USER_AGENT,
        sleeper: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.user_agent = user_agent
        self._sleeper = sleeper
        self._clock = clock
        self._transport = transport
        self._last_request_started: float | None = None

    @staticmethod
    def _bounded_get(client: httpx.Client, url: str) -> httpx.Response:
        with client.stream("GET", url) as streamed:
            if streamed.status_code in _REDIRECT_STATUSES:
                return httpx.Response(
                    status_code=streamed.status_code,
                    headers=streamed.headers,
                    request=streamed.request,
                )
            content = bytearray()
            for chunk in streamed.iter_bytes():
                content.extend(chunk)
                if len(content) > _MAX_RESPONSE_BYTES:
                    raise CollectorError("荣耀俱乐部响应过大; 已停止读取", code="RESPONSE_TOO_LARGE")
            decoded_headers = {
                key: value
                for key, value in streamed.headers.items()
                if key.casefold() not in {"content-encoding", "content-length"}
            }
            return httpx.Response(
                status_code=streamed.status_code,
                headers=decoded_headers,
                content=bytes(content),
                request=streamed.request,
            )

    def get_html(self, url: str, *, request_interval_seconds: float) -> HonorHttpResponse:
        is_valid, error = validate_honor_url(url)
        if not is_valid:
            raise CollectorError(error, code="INVALID_TARGET")

        interval = max(3.0, request_interval_seconds)
        if self._last_request_started is not None:
            remaining = interval - (self._clock() - self._last_request_started)
            if remaining > 0:
                self._sleeper(remaining)

        started = self._clock()
        self._last_request_started = started
        try:
            # 每次请求使用独立 client, 响应 Cookie 不会进入下一次请求。
            with httpx.Client(
                timeout=httpx.Timeout(self.timeout_seconds),
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
                headers={
                    "User-Agent": self.user_agent,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "zh-CN,zh;q=0.9",
                },
            ) as client:
                request_url = url
                canonical_url = url
                for _ in range(_MAX_REDIRECTS + 1):
                    response = self._bounded_get(client, request_url)
                    if response.status_code not in _REDIRECT_STATUSES:
                        break
                    location = response.headers.get("location", "")
                    if not location:
                        raise CollectorError("荣耀俱乐部跳转缺少地址", code="UNEXPECTED_REDIRECT")
                    request_url, canonical_url = _safe_redirect_url(urljoin(str(response.url), location))
                    if canonical_url != url:
                        raise CollectorError(
                            "荣耀俱乐部跳转到其他页面, 已停止采集",
                            code="UNEXPECTED_REDIRECT",
                        )
                else:
                    raise CollectorError("荣耀俱乐部跳转次数过多", code="UNEXPECTED_REDIRECT")
        except httpx.HTTPError as exc:
            raise CollectorError("荣耀俱乐部网络请求失败", code="HTTP_ERROR", retryable=True) from exc

        elapsed_ms = int((self._clock() - started) * 1000)
        if response.status_code in {403, 429}:
            raise HonorAccessLimit(response.status_code, response.headers.get("Retry-After", ""))
        if response.status_code >= 500:
            raise CollectorError(
                f"荣耀俱乐部服务异常 (HTTP {response.status_code})",
                code="HTTP_5XX",
                retryable=True,
            )
        if response.status_code != 200:
            raise CollectorError(
                f"荣耀俱乐部返回非预期状态 (HTTP {response.status_code})",
                code="HTTP_STATUS",
            )

        _, final_url = _safe_redirect_url(str(response.url))
        if canonical_url != url:
            final_url = canonical_url

        content_type = response.headers.get("content-type", "").lower()
        if "html" not in content_type:
            raise CollectorError("荣耀俱乐部未返回 HTML", code="INVALID_CONTENT_TYPE")

        lower_text = response.text.casefold()
        if any(marker.casefold() in lower_text for marker in _CHALLENGE_MARKERS):
            raise CollectorError("荣耀俱乐部出现验证码或访问限制页面", code="CHALLENGE_PAGE")
        if "<title>登录" in response.text and "threadlist" not in response.text:
            raise CollectorError("荣耀俱乐部出现登录墙", code="LOGIN_WALL")
        if "<title>提示信息" in response.text or 'id="messagetext"' in response.text:
            permission_markers = (
                "没有权限",
                "无权访问",
                "无访问权限",
                "权限不足",
                "需要登录",
                "请先登录",
                "登录后",
                "无权查看",
                "无法访问该帖子",
            )
            if any(marker in response.text for marker in permission_markers):
                raise CollectorError("荣耀俱乐部帖子需要登录或无访问权限", code="BLOCKED_PERMISSION_PAGE")
            raise CollectorError("荣耀俱乐部返回提示/阻断页面", code="BLOCKED_INFO_PAGE", retryable=True)

        return HonorHttpResponse(
            text=response.text,
            url=final_url,
            status_code=response.status_code,
            elapsed_ms=elapsed_ms,
        )
