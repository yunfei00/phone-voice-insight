"""Extract user-authored text and image references from a single Honor post."""

from __future__ import annotations

import ipaddress
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup, Tag

# These nodes never belong to the current author's post, including quoted images.
_NON_POST = (
    "script, style, noscript, .comment_box, .comment-item, .nested-comment, [data-comment-id], .moreList, "
    ".hbt-au, .hbt-binf, .ui-control, .protalTag, .ordinary_eye_num, .ordinary_last_text, "
    ".grey.quote, blockquote, .avatar, .author-avatar, .author-role, .post-meta, .hbt-pltime"
)
_ATTACHMENT_BOX = (
    ".imagebox, .preview_img_box, .pattl, .t_attachlist, .attachment, .attachment-box, .attach-box, "
    ".image-attachment, .imgbox, .attachlist"
)
_ATTACHMENT_META = (
    ".attnm, .aimg_tip, [id^='aimg_tip_'], .attach-info, .attachment-info, .attachment-meta, "
    ".attachment-name, .attachment-size, .image-info, .img-info, .imginfo, .download-count"
)
_UI_TEXT = {"举报", "评论", "点赞", "赞", "评论图片", "图片下载", "收藏", "分享"}
_ATTACHMENT_UI = {"下载附件", "点击下载", "点击查看大图", "查看大图", "点击图片查看大图", "保存图片"}
_IMAGE_EXT = r"(?:jpe?g|png|gif|webp|bmp|heic|heif|avif)"
_IMAGE_FILE = re.compile(rf"^[^\s():/\\]{{1,180}}\.{_IMAGE_EXT}$", re.IGNORECASE)
_IMAGE_PATH = re.compile(rf"\.{_IMAGE_EXT}$", re.IGNORECASE)
_SIZE = r"\d+(?:\.\d+)?\s*(?:bytes?|[kmgt]?b|字节)"
_FILE_STATS = re.compile(
    rf"^(?:[^()\n]{{1,180}}\.{_IMAGE_EXT}\s*)?\(\s*{_SIZE}"
    r"(?:\s*,\s*(?:下载次数|下载)\s*:?\s*\d+\s*(?:次)?)?\s*\)$",
    re.IGNORECASE,
)
_DOWNLOAD_COUNT = re.compile(r"^(?:下载次数|下载)\s*:\s*\d+\s*(?:次)?$")
_UPLOAD_TIME = re.compile(
    r"^(?:上传于|上传时间\s*:?|上传)\s*\d{1,4}[-/]\d{1,2}(?:[-/]\d{1,2})?"
    r"(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?$"
)
_IMAGE_PLACEHOLDER = re.compile(
    r"(?:^|/)(?:loading|lazyload|spacer|blank|transparent|placeholder)(?:[._-][^/]*)?$", re.I
)


@dataclass(frozen=True)
class PostContent:
    text: str = ""
    image_urls: tuple[str, ...] = ()

    @property
    def image_count(self) -> int:
        return len(self.image_urls)

    def metadata(self, *, text: str) -> dict[str, object]:
        # Empty URLs deliberately represent observed images whose public reference
        # could not be recovered. Do not infer image contents from filenames.
        return {
            "attachment_parse_version": "honor-attachments-v1",
            "has_image": bool(self.image_urls),
            "image_count": self.image_count,
            "image_attachments": [{"url": url} for url in self.image_urls],
            "has_analyzable_text": bool(text.strip()),
            "parsed_text_source": "body" if self.text else "title" if text else "none",
        }


def _public_image_url(value: str, page_url: str) -> str:
    """Keep a reference only; never fetch images or retain URL credentials/query secrets."""
    if not value or value.startswith(("#", "?")) or any(char.isspace() for char in value):
        return ""
    try:
        parsed = urlsplit(urljoin(page_url, value))
        host = parsed.hostname or ""
        if (
            parsed.scheme not in {"http", "https"}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in {None, 80, 443}
            or "." not in host
            or host.lower().rstrip(".").endswith((".localhost", ".local", ".internal"))
            or not parsed.path
            or (parsed.query and not _IMAGE_PATH.search(parsed.path))
            or _IMAGE_PLACEHOLDER.search(parsed.path)
        ):
            return ""
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return ""
        # Only the public reference path is kept. Query-dependent links may need
        # refreshing from the source page in a later image acquisition stage.
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    except ValueError:
        return ""


def _image_link(node: Tag, page_url: str) -> str:
    url = _public_image_url(str(node.get("href") or ""), page_url)
    return url if url and _IMAGE_PATH.search(urlsplit(url).path) else ""


def _class_names(node: Tag) -> set[str]:
    classes = node.get("class")
    if isinstance(classes, list):
        return set(classes)
    return set(classes.split()) if isinstance(classes, str) else set()


def _is_decorative_image(node: Tag) -> bool:
    source = str(node.get("src") or "").lower()
    return bool(
        _class_names(node) & {"avatar", "emoji", "smilie", "smiley", "emoticon", "icon"}
        or "/smiley/" in source
        or "/smilies/" in source
        or "/emoji/" in source
    )


def _image_urls(clone: Tag, page_url: str) -> tuple[str, ...]:
    urls: list[str] = []
    seen: set[str] = set()

    def add(url: str) -> None:
        if url and url in seen:
            return
        if url:
            seen.add(url)
        urls.append(url)

    for image in clone.find_all("img"):
        if _is_decorative_image(image):
            continue
        parent = image.find_parent("a", href=True)
        linked = _image_link(parent, page_url) if isinstance(parent, Tag) else ""
        candidate = linked or next(
            (
                url
                for attr in (
                    "data-original",
                    "data-src",
                    "data-lazy-src",
                    "data-original-src",
                    "data-url",
                    "file",
                    "src",
                )
                if (url := _public_image_url(str(image.get(attr) or ""), page_url))
            ),
            "",
        )
        add(candidate)
    # Some attachment blocks expose a direct file link without an img element.
    seen_links: set[int] = set()
    known_names = {unquote(urlsplit(url).path.rsplit("/", 1)[-1]) for url in seen}
    for box in clone.select(_ATTACHMENT_BOX):
        for link in box.find_all("a", href=True):
            if id(link) in seen_links or link.find("img") is not None:
                continue
            seen_links.add(id(link))
            if url := _image_link(link, page_url):
                add(url)
                known_names.add(unquote(urlsplit(url).path.rsplit("/", 1)[-1]))
            else:
                filename = " ".join(link.get_text(" ", strip=True).split())
                if _IMAGE_FILE.fullmatch(filename) and filename not in known_names:
                    add("")
                    known_names.add(filename)
    return tuple(urls)


def _attachment_line(value: str, filenames: set[str], *, inside_attachment: bool) -> bool:
    if value in _ATTACHMENT_UI or value in filenames:
        return True
    # Normalize punctuation for metadata matching only; preserve authored text.
    value = unicodedata.normalize("NFKC", value)
    if _FILE_STATS.fullmatch(value) and (inside_attachment or "下载" in value or not value.startswith("(")):
        return True
    if value.startswith("下载次数") and _DOWNLOAD_COUNT.fullmatch(value):
        return True
    if value.startswith(("上传于", "上传时间")) and _UPLOAD_TIME.fullmatch(value):
        return True
    return inside_attachment and bool(
        _IMAGE_FILE.fullmatch(value) or _DOWNLOAD_COUNT.fullmatch(value) or _UPLOAD_TIME.fullmatch(value)
    )


def is_legacy_attachment_placeholder(content: str, *, image_hint: bool = False) -> bool:
    """Recognize attachment-only legacy bodies; never strip mixed author text."""
    lines = [unicodedata.normalize("NFKC", " ".join(line.split())) for line in content.splitlines() if line.strip()]
    if not lines:
        return False
    file_seen = metadata_seen = False
    for line in lines:
        if _IMAGE_FILE.fullmatch(line):
            file_seen = True
        elif _FILE_STATS.fullmatch(line):
            file_seen = file_seen or not line.startswith("(")
            metadata_seen = True
        elif _DOWNLOAD_COUNT.fullmatch(line) or _UPLOAD_TIME.fullmatch(line):
            metadata_seen = True
        elif line not in _ATTACHMENT_UI and line not in _UI_TEXT:
            return False
    return (file_seen and metadata_seen) or (image_hint and (file_seen or metadata_seen))


def extract_post_content(node: Tag | None, *, page_url: str) -> PostContent:
    if node is None:
        return PostContent()
    clone = BeautifulSoup(str(node), "html.parser").find()
    if not isinstance(clone, Tag):
        return PostContent()

    # Desktop layouts may put the attachment list next to the postmessage node.
    # Only include consecutive, explicitly marked sibling attachment blocks.
    if str(node.get("id", "")).startswith("postmessage_"):
        attachment_classes = {selector.strip().removeprefix(".") for selector in _ATTACHMENT_BOX.split(",")}
        for sibling in node.find_next_siblings():
            if not isinstance(sibling, Tag) or not attachment_classes.intersection(_class_names(sibling)):
                break
            extra = BeautifulSoup(str(sibling), "html.parser").find()
            if isinstance(extra, Tag):
                clone.append(extra)

    for unwanted in clone.select(_NON_POST):
        unwanted.decompose()
    for profile_link in clone.find_all("a", href=True):
        if "mod=space" in str(profile_link.get("href", "")) and profile_link.get_text(" ", strip=True).startswith("@"):
            profile_link.decompose()

    urls = _image_urls(clone, page_url)
    filenames = {
        unquote(path.rsplit("/", 1)[-1]) for url in urls if url and _IMAGE_PATH.search(path := urlsplit(url).path)
    }
    # Strip only known platform attachment metadata, not the whole image container:
    # authors may put real comments and captions beside their pictures.
    for metadata in clone.select(_ATTACHMENT_META):
        metadata.decompose()
    for box in clone.select(_ATTACHMENT_BOX):
        for metadata in box.select(".file-name, .file-size, .upload-time"):
            metadata.decompose()
        for part in box.find_all(string=True):
            lines = str(part).splitlines(keepends=True)
            kept = [
                line
                for line in lines
                if not _attachment_line(" ".join(line.split()), filenames, inside_attachment=True)
            ]
            if kept != lines:
                part.replace_with("".join(kept))

    for unwanted in clone.select(".preview_img_box, img"):
        unwanted.decompose()
    lines = []
    for value in clone.get_text("\n").splitlines():
        normalized = " ".join(value.split())
        if not normalized or normalized in _UI_TEXT:
            continue
        if urls and _attachment_line(normalized, filenames, inside_attachment=False):
            continue
        lines.append(normalized)
    return PostContent("\n".join(lines).strip(), urls)
