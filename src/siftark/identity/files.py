"""文件直链分类（R02-T02，契约 §2.1）：后缀 ∪ MIME 联合判定。

文件资源默认**只登记不下载**（铁律 2）。本模块回答一个问题：这个链接
是「文件直链」（PDF/压缩包/数据集/octet-stream……）还是「文章页」？
判定规则（联合、保守）：

1. **文件信号优先**：URL 路径后缀命中文件扩展集，或响应 MIME 命中
   文件 MIME 集（含 ``application/x-<…>-tar`` 模式）→ 文件。两类信号
   取并集；与文章信号冲突时（如 ``.pdf`` 后缀 + ``text/html`` MIME，
   或 ``.html`` 后缀 + ``application/pdf`` MIME）仍按文件——宁可只登记，
   不可误下整个二进制；
2. **文章信号**：后缀 ``.html/.htm/.xhtml`` 或 MIME ``text/html`` /
   ``application/xhtml+xml`` → 文章（正常网页绝大多数无后缀，靠 MIME
   识别）；
3. **无后缀不默认文章**：既无文件信号也无文章信号（含 MIME 缺失、
   未知 MIME）→ 按文件登记。扩展名缺失不能成为完整下载的理由。

``content_length`` 参数只是登记元数据的透传通道（Content-Length 头），
不参与判定——超大 HTML 的处理（截断+missing）在抓取层，不在分类层。

:func:`is_file_link_url` 是纯 URL（后缀）判断，供 JS 渲染梯度（浏览器
快照层）在打开页面**之前**共用同一闸门；无后缀形态不在该层拦截，由
HTTP 梯度拿到响应头后走本模块的完整分类。
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

__all__ = [
    "ARTICLE_MIME_TYPES",
    "ARTICLE_SUFFIXES",
    "FILE_MIME_CATEGORIES",
    "FILE_SUFFIX_CATEGORIES",
    "FileClassification",
    "classify_file_link",
    "is_file_link_url",
]

#: 文章后缀（命中即文章；与文件 MIME 冲突时文件优先）
ARTICLE_SUFFIXES: frozenset[str] = frozenset({".html", ".htm", ".xhtml"})

#: 文章 MIME（text/html 及 XHTML 变体）
ARTICLE_MIME_TYPES: frozenset[str] = frozenset({"text/html", "application/xhtml+xml"})

#: 文件后缀 → 粗粒度类别（label 用于登记与展示，不参与路由逻辑）。
#: 刻意从宽：这是「不要完整下载」的保守清单，漏收的形态会落到
#: no_article_signal 仍按文件登记，不会反向造成误下载。
FILE_SUFFIX_CATEGORIES: dict[str, str] = {
    ".pdf": "pdf",
    ".doc": "document",
    ".docx": "document",
    ".ppt": "document",
    ".pptx": "document",
    ".epub": "document",
    ".mobi": "document",
    ".ps": "document",
    ".eps": "document",
    ".zip": "archive",
    ".gz": "archive",
    ".bz2": "archive",
    ".xz": "archive",
    ".zst": "archive",
    ".7z": "archive",
    ".rar": "archive",
    ".tar": "archive",
    ".tgz": "archive",
    ".tbz2": "archive",
    ".txz": "archive",
    ".tzst": "archive",
    ".jar": "archive",
    ".deb": "archive",
    ".rpm": "archive",
    ".csv": "dataset",
    ".tsv": "dataset",
    ".parquet": "dataset",
    ".arrow": "dataset",
    ".feather": "dataset",
    ".hdf5": "dataset",
    ".h5": "dataset",
    ".npy": "dataset",
    ".npz": "dataset",
    ".pkl": "dataset",
    ".pickle": "dataset",
    ".pt": "dataset",
    ".pth": "dataset",
    ".onnx": "dataset",
    ".gguf": "dataset",
    ".safetensors": "dataset",
    ".exe": "binary",
    ".msi": "binary",
    ".dmg": "binary",
    ".pkg": "binary",
    ".iso": "binary",
    ".apk": "binary",
    ".bin": "binary",
    ".dat": "binary",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".gif": "image",
    ".webp": "image",
    ".svg": "image",
    ".ico": "image",
    ".bmp": "image",
    ".tiff": "image",
    ".mp3": "media",
    ".wav": "media",
    ".flac": "media",
    ".aac": "media",
    ".ogg": "media",
    ".m4a": "media",
    ".mp4": "media",
    ".mkv": "media",
    ".mov": "media",
    ".avi": "media",
    ".webm": "media",
}

#: 文件 MIME（精确命中）→ 类别。参数（``; charset=…``）先剥再比对。
FILE_MIME_CATEGORIES: dict[str, str] = {
    "application/pdf": "pdf",
    "application/zip": "archive",
    "application/x-zip-compressed": "archive",
    "application/x-7z-compressed": "archive",
    "application/x-rar-compressed": "archive",
    "application/vnd.rar": "archive",
    "application/gzip": "archive",
    "application/x-gzip": "archive",
    "application/x-bzip2": "archive",
    "application/x-xz": "archive",
    "application/zstd": "archive",
    "application/x-zstd": "archive",
    "application/x-tar": "archive",
    "application/x-gtar": "archive",
    "application/java-archive": "archive",
    "application/x-debian-package": "archive",
    "application/x-rpm": "archive",
    "application/octet-stream": "binary",
    "application/x-msdownload": "binary",
    "application/x-msdos-program": "binary",
    "application/x-apple-diskimage": "binary",
    "application/vnd.android.package-archive": "binary",
    "text/csv": "dataset",
    "application/csv": "dataset",
    "application/parquet": "dataset",
    "application/x-parquet": "dataset",
    "application/vnd.apache.parquet": "dataset",
    "application/msword": "document",
    "application/vnd.ms-excel": "dataset",
    "application/vnd.ms-powerpoint": "document",
    "application/epub+zip": "document",
    "image/png": "image",
    "image/jpeg": "image",
    "image/gif": "image",
    "image/webp": "image",
    "image/svg+xml": "image",
    "image/bmp": "image",
    "image/x-icon": "image",
    "image/tiff": "image",
    "audio/mpeg": "media",
    "audio/mp4": "media",
    "audio/wav": "media",
    "audio/x-wav": "media",
    "audio/flac": "media",
    "audio/aac": "media",
    "audio/ogg": "media",
    "video/mp4": "media",
    "video/x-matroska": "media",
    "video/webm": "media",
    "video/quicktime": "media",
}

#: 文件 MIME 前缀（OOXML 系共享长前缀）
_FILE_MIME_PREFIXES: tuple[tuple[str, str], ...] = (
    ("application/vnd.openxmlformats-officedocument", "document"),
)

_TAR_MIME_SUFFIX = "-tar"
_X_MIME_PREFIX = "application/x-"


@dataclass(frozen=True, slots=True)
class FileClassification:
    """一次联合分类的结果。

    - ``is_file``：True=文件直链（只登记不下载）；False=文章页；
    - ``label``：粗粒度类别（article/pdf/archive/dataset/document/
      image/media/binary），仅用于登记展示与观测；
    - ``matched_by``：判据来源——``url_suffix`` / ``response_mime`` /
      ``article_suffix`` / ``article_mime`` / ``no_article_signal``
      （后者=无任何文章信号，按铁律不默认文章）；
    - ``content_length``：调用方透传的 Content-Length（登记元数据，
      缺失为 None；不参与判定）。
    """

    is_file: bool
    label: str
    matched_by: str
    content_length: int | None


def _url_suffix(url: str) -> str:
    """URL 路径末段的后缀（小写、含点）；无有效后缀返回空串。

    只看路径（查询串/fragment 剥离），末段做百分号解码后取最后一个
    ``.`` 之后的非空扩展；目录形态（末段为空）与尾点形态都返回空串。
    """
    path = urlsplit(url).path
    last = path.rsplit("/", 1)[-1]
    if not last:
        return ""
    decoded = unquote(last)
    dot = decoded.rfind(".")
    if dot <= 0 or dot == len(decoded) - 1:
        return ""
    return decoded[dot:].lower()


def _normalize_mime(response_mime: str | None) -> str:
    """剥参数（``; charset=…`` / ``; name=…``）并小写；None/空 → 空串。"""
    if not response_mime:
        return ""
    return response_mime.split(";", 1)[0].strip().lower()


def _mime_category(mime: str) -> str | None:
    """MIME → 文件类别；非文件 MIME 返回 None（tar 模式单独认）。"""
    category = FILE_MIME_CATEGORIES.get(mime)
    if category is not None:
        return category
    for prefix, label in _FILE_MIME_PREFIXES:
        if mime.startswith(prefix):
            return label
    # 契约点名的 application/x-<…>-tar 模式（x-gtar 等已精确命中，
    # 这里兜底其余变体，如 application/x-compressed-tar）
    if mime.startswith(_X_MIME_PREFIX) and mime.endswith(_TAR_MIME_SUFFIX):
        return "archive"
    return None


def classify_file_link(
    url: str,
    response_mime: str | None = None,
    content_length: int | None = None,
) -> FileClassification:
    """后缀 ∪ MIME 联合分类一个链接是否文件直链（见模块 docstring 规则）。

    :param url: 待分类 URL（只取路径后缀；预检时可只传 URL——MIME 缺失
        时按「无文章信号」处理）
    :param response_mime: 响应 Content-Type（可带参数；None=尚无响应头）
    :param content_length: 响应 Content-Length（登记元数据透传，不参与判定）
    """
    suffix = _url_suffix(url)
    mime = _normalize_mime(response_mime)

    # 1. 文件信号优先（并集；与文章信号冲突时仍按文件——保守不下载）
    suffix_category = FILE_SUFFIX_CATEGORIES.get(suffix)
    if suffix_category is not None:
        return FileClassification(True, suffix_category, "url_suffix", content_length)
    mime_category = _mime_category(mime) if mime else None
    if mime_category is not None:
        return FileClassification(True, mime_category, "response_mime", content_length)

    # 2. 文章信号
    if suffix in ARTICLE_SUFFIXES:
        return FileClassification(False, "article", "article_suffix", content_length)
    if mime in ARTICLE_MIME_TYPES:
        return FileClassification(False, "article", "article_mime", content_length)

    # 3. 无后缀不默认文章：无任何文章信号 → 按文件登记
    return FileClassification(True, "binary", "no_article_signal", content_length)


def is_file_link_url(url: str) -> bool:
    """纯 URL（后缀）文件判定：浏览器快照/JS 渲染梯度共用的打开前闸门。

    只认已知文件后缀；无后缀**不在该层拦**（正常网页大多无后缀），
    该形态由 HTTP 梯度取得响应头后走 :func:`classify_file_link` 完整分类。
    """
    return _url_suffix(url) in FILE_SUFFIX_CATEGORIES
