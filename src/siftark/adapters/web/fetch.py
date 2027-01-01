"""HTTP 网页抓取：抓取梯度第一级「直接 HTTP」（任务卡 P1-T7；R02-T02 扩展）。

梯度语义（§2 选型表「网页抓取」行）：直接 HTTP（本模块）→ JS 渲染页走
既有 web-clips 管道 / 无头 Chrome 快照（P1-T10）。本模块**不做正文质量
判断**——200 ≠ 正文（验证码页/登录墙）的识别在 validate；这里只负责
「把页面安全地取回来」或「以脱敏类别如实失败」。

R02-T02 文件闸门与抓取限额（契约 §2.1）：

- **文件直链默认只登记不下载**（铁律 2）。:func:`fetch_document` 是
  路由入口：URL 后缀已知是文件 → HEAD 探测（服务器不支持 HEAD
  （405/501）时改用**流式 GET 取响应头后立即关闭**，绝不迭代文件
  body）；无后缀链接先流式 GET，响应头（MIME/最终 URL 后缀）判定为
  文件 → 同样取头即关。分类规则在
  :func:`siftark.identity.files.classify_file_link`（后缀 ∪ MIME
  联合、无后缀不默认文章）。
- **文章响应流式读取 + 明确上限**：拒绝无界 ``client.get`` 缓冲，
  ``MAX_ARTICLE_BYTES``（默认 8 MiB）超限即截断（``FetchedPage.truncated``
  置位，由编排层记 missing）。测量口径＝应用层 body 迭代（iter_bytes）；
  不宣称网络链路绝对没有传入任何字节。
- **重定向逐跳过闸**：httpx request 事件钩子对每一跳目标重跑同一检查，
  防「公网入口 302 跳内网」绕过（HEAD 与 GET 路径共用同一钩子）。
- **错误脱敏**：非 2xx 与传输异常一律折算成 FETCH_ERROR_CATEGORIES 里的
  类别串，响应体没有任何存留路径（铁律 6 / §3.5 last_error 纪律）。
- transport 可注入：测试用 httpx.MockTransport，零网络。
"""

from __future__ import annotations

import codecs
import re
import socket
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import MappingProxyType
from urllib.parse import urljoin

import httpx

from siftark.adapters.capture import CaptureOutcome, record_capture_failure
from siftark.identity.files import classify_file_link, is_file_link_url
from siftark.jobs import JobQueue, JobState
from siftark.policy.network import FETCH_EXTERNAL, NetworkGuard, make_pinned_client

__all__ = [
    "FETCH_ERROR_CATEGORIES",
    "FetchError",
    "FetchOutcome",
    "FetchedPage",
    "FileHeaders",
    "MAX_ARTICLE_BYTES",
    "MAX_REDIRECTS",
    "USER_AGENT",
    "fetch_document",
    "fetch_page",
    "probe_file_headers",
]

#: 通用浏览器 UA：不少站点对非浏览器 UA 直接返回精简壳页或 403
USER_AGENT: str = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

#: 重定向上限（任务卡：follow_redirects=True，上限 5 跳）
MAX_REDIRECTS = 5

#: 文章正文流式读取上限（R02-T02）：超出即截断，编排层记 missing。
#: 禁止无界 ``client.get`` 缓冲——这是性能预算的硬性不回退项。
MAX_ARTICLE_BYTES: int = 8 * 1024 * 1024

#: 脱敏失败类别全集（§3.5 last_error 语义；不含响应体/原始异常文本）
FETCH_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {"dns_error", "network_error", "timeout", "http_4xx", "http_5xx"}
)

#: HEAD 不可用（不支持该方法）的状态码 → 回退流式 GET 取头
_HEAD_UNSUPPORTED = frozenset({405, 501})


@dataclass(frozen=True, slots=True)
class FetchedPage:
    """一次成功抓取的结果。headers 为不可变快照（原 dict 不再可变）。

    R02-T02 增列：``truncated``（正文超 ``MAX_ARTICLE_BYTES`` 被截断）、
    ``body_bytes``（应用层实际读到的字节数，截断时等于上限）。
    """

    status: int
    html: str
    final_url: str
    headers: Mapping[str, str]
    truncated: bool = False
    body_bytes: int = 0


@dataclass(frozen=True, slots=True)
class FileHeaders:
    """文件直链「仅登记」所需的响应头快照（无 body）。

    ``method`` 记录取得方式：``head``（HEAD 探测）或 ``get_headers``
    （HEAD 不可用/无后缀链接的流式 GET 取头即关）——与 catalog v4
    ``link_checks.method`` 的取值词汇一致。**不携带任何 body 字节**。
    """

    status: int
    final_url: str
    headers: Mapping[str, str]
    method: str


@dataclass(frozen=True, slots=True)
class FetchOutcome:
    """:func:`fetch_document` 的路由结果：文章页或文件直链（二选一）。

    - 文件：``file_headers`` 有值（供仅登记），``page`` 为 None；
    - 文章：``page`` 有值（流式+上限读取的正文），``file_headers`` 为 None；
    - ``classification``：判定依据（label/matched_by），供登记与观测。
    """

    page: FetchedPage | None
    file_headers: FileHeaders | None
    classification: object

    @property
    def is_file(self) -> bool:
        return self.file_headers is not None

    @classmethod
    def article(cls, page: FetchedPage, classification: object) -> FetchOutcome:
        return cls(page=page, file_headers=None, classification=classification)

    @classmethod
    def file(cls, file_headers: FileHeaders, classification: object) -> FetchOutcome:
        return cls(page=None, file_headers=file_headers, classification=classification)


class FetchError(Exception):
    """抓取失败。category ∈ FETCH_ERROR_CATEGORIES；status 仅 HTTP 层失败携带。

    消息只含类别串，绝不携带响应体或原始异常文本（脱敏纪律）。
    """

    def __init__(self, category: str, *, status: int | None = None) -> None:
        if category not in FETCH_ERROR_CATEGORIES:
            raise ValueError(
                f"unknown fetch error category {category!r}; "
                f"expected one of {sorted(FETCH_ERROR_CATEGORIES)}"
            )
        self.category = category
        self.status = status
        super().__init__(f"fetch failed ({category})")


def _redirect_guard_hook(guard: NetworkGuard):
    """重定向逐跳闸门：每一跳请求发出前重跑网络检查（302 跳内网即拒）。"""

    def hook(request: httpx.Request) -> None:
        guard.check_url(str(request.url), FETCH_EXTERNAL)

    return hook


_META_CHARSET_RE = re.compile(
    rb"""<meta\b[^>]{0,512}?\bcharset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)
_META_HTTP_EQUIV_RE = re.compile(
    rb"""<meta\b[^>]{0,512}?\bhttp-equiv\s*=\s*["']?\s*content-type\b[^>]{0,512}?\bcontent\s*=\s*["'][^"']*charset\s*=\s*([A-Za-z0-9._-]+)""",
    re.IGNORECASE,
)
_HEADER_CHARSET_RE = re.compile(r"""charset\s*=\s*["']?\s*([A-Za-z0-9._-]+)""", re.IGNORECASE)
_CHARSET_ALIASES = {"gb2312": "gb18030", "gbk": "gb18030", "gb_2312-80": "gb18030"}
_COMPRESSED_ENCODINGS = frozenset({"gzip", "x-gzip", "deflate"})


def _normalize_encoding(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = name.strip().strip("\"'").lower()
    if not cleaned:
        return None
    cleaned = _CHARSET_ALIASES.get(cleaned, cleaned)
    try:
        return codecs.lookup(cleaned).name
    except LookupError:
        return None


def _decode_html_bytes(raw: bytes, headers: Mapping[str, str]) -> str:
    content_type = headers.get("content-type", "")
    header_match = _HEADER_CHARSET_RE.search(content_type)
    if header_match:
        enc = _normalize_encoding(header_match.group(1))
        if enc:
            return raw.decode(enc, errors="replace")
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        return raw.decode("utf-32", errors="replace")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16", errors="replace")
    head = raw[:4096]
    meta_match = _META_CHARSET_RE.search(head) or _META_HTTP_EQUIV_RE.search(head)
    if meta_match:
        enc = _normalize_encoding(meta_match.group(1).decode("ascii", errors="ignore"))
        if enc:
            return raw.decode(enc, errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes

        best = from_bytes(raw[:65536]).best()
        if best is not None and best.encoding:
            enc = _normalize_encoding(best.encoding)
            if enc:
                return raw.decode(enc, errors="replace")
    except Exception:
        pass
    return raw.decode("utf-8", errors="replace")


def _make_client(
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None,
    timeout: float,
) -> httpx.Client:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Encoding": "gzip, identity",
    }
    if transport is None:
        return make_pinned_client(
            guard,
            timeout=timeout,
            headers=headers,
            follow_redirects=False,
        )
    return httpx.Client(
        transport=transport,
        trust_env=False,
        follow_redirects=False,
        timeout=timeout,
        headers=headers,
        event_hooks={"request": [_redirect_guard_hook(guard)]},
    )


@contextmanager
def _stream_with_redirects(
    client: httpx.Client,
    method: str,
    url: str,
    guard: NetworkGuard,
    *,
    follow_redirects: bool = True,
) -> Iterator[httpx.Response]:
    current = url
    max_hops = MAX_REDIRECTS if follow_redirects else 0
    for hop in range(max_hops + 1):
        guard.check_url(str(httpx.URL(current)), FETCH_EXTERNAL)
        with client.stream(method, current, follow_redirects=False) as response:
            location = response.headers.get("location")
            if follow_redirects and response.is_redirect and location:
                if hop >= max_hops:
                    raise FetchError("network_error", status=response.status_code)
                current = urljoin(str(response.url), location)
                continue
            yield response
            return
    raise FetchError("network_error")


def _translate_transport_error(exc: Exception) -> FetchError:
    """httpx 传输异常 → 脱敏 FetchError（超时/DNS/其余网络错误）。"""
    if isinstance(exc, httpx.TimeoutException):
        return FetchError("timeout")
    if isinstance(exc, httpx.ConnectError):
        cause = exc.__cause__
        if isinstance(cause, socket.gaierror):
            return FetchError("dns_error")
        return FetchError("network_error")
    return FetchError("network_error")


def _status_fetch_error(status: int) -> FetchError:
    """非 2xx 状态码 → 脱敏 FetchError（4xx/5xx/残留 1xx·3xx）。"""
    if 400 <= status < 500:
        return FetchError("http_4xx", status=status)
    if 500 <= status < 600:
        return FetchError("http_5xx", status=status)
    # 1xx/残留 3xx（正常应已被 follow_redirects 消化）：按传输异常归类
    return FetchError("network_error", status=status)


def _content_length(headers: Mapping[str, str]) -> int | None:
    raw = headers.get("content-length")
    if not raw:
        return None
    try:
        return int(str(raw).split(",")[0].strip())
    except ValueError:
        return None


def _read_bounded_compressed(
    response: httpx.Response, max_bytes: int, encoding: str
) -> tuple[bytes, bool]:
    is_gzip = encoding in ("gzip", "x-gzip")
    wbits = 16 + zlib.MAX_WBITS if is_gzip else zlib.MAX_WBITS
    decompressor = zlib.decompressobj(wbits)
    raw_seen = 0
    out = bytearray()
    truncated = False
    at_member_boundary = False

    def _feed(data: bytes) -> None:
        nonlocal decompressor, truncated, at_member_boundary
        pending = data
        while pending and not truncated:
            at_member_boundary = False
            piece = decompressor.decompress(pending, max_bytes - len(out) + 1)
            if len(out) + len(piece) > max_bytes:
                out.extend(piece[: max_bytes - len(out)])
                truncated = True
                return
            out.extend(piece)
            if decompressor.unconsumed_tail:
                truncated = True
                return
            if is_gzip and decompressor.eof:
                pending = decompressor.unused_data
                decompressor = zlib.decompressobj(wbits)
                at_member_boundary = True
            else:
                pending = b""

    for chunk in response.iter_raw():
        raw_seen += len(chunk)
        if raw_seen > max_bytes:
            remaining_raw = max_bytes - (raw_seen - len(chunk))
            if remaining_raw > 0:
                _feed(chunk[:remaining_raw])
            truncated = True
            break
        _feed(chunk)
        if truncated:
            break
    if not truncated and not at_member_boundary:
        tail = decompressor.flush(max_bytes - len(out) + 1)
        if len(out) + len(tail) > max_bytes:
            out.extend(tail[: max_bytes - len(out)])
            truncated = True
        else:
            out.extend(tail)
        if is_gzip and not truncated and not decompressor.eof:
            raise zlib.error("truncated gzip stream")
    return bytes(out), truncated


def _read_article_response(response: httpx.Response, max_bytes: int) -> FetchedPage:
    """流式读取文章正文，至多保留 ``max_bytes`` 字节，超限截断。

    - 迭代 ``iter_bytes``（identity）或 ``iter_raw`` + 有界解压（gzip/deflate）；
    - 保留字节**永不**超过上限；
    - 非 2xx 在读 body 之前 raise（错误响应体不进内存）。
    """
    status = response.status_code
    if not 200 <= status < 300:
        raise _status_fetch_error(status)
    content_encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if content_encoding in ("", "identity"):
        declared = _content_length(response.headers)
        data = bytearray()
        truncated = False
        iterator = response.iter_bytes()
        for chunk in iterator:
            remaining = max_bytes - len(data)
            if len(chunk) > remaining:
                data += chunk[:remaining]
                truncated = True
                break
            data += chunk
            if len(data) == max_bytes:
                if declared is not None:
                    truncated = declared > max_bytes
                    break
                if next(iterator, None) is not None:
                    truncated = True
                break
        raw_bytes = bytes(data)
    elif content_encoding in _COMPRESSED_ENCODINGS:
        try:
            raw_bytes, truncated = _read_bounded_compressed(
                response, max_bytes, content_encoding
            )
        except zlib.error:
            raise FetchError("network_error") from None
    else:
        raise FetchError("network_error")
    headers_snap = MappingProxyType(dict(response.headers))
    html = _decode_html_bytes(raw_bytes, headers_snap)
    return FetchedPage(
        status=status,
        html=html,
        final_url=str(response.url),
        headers=headers_snap,
        truncated=truncated,
        body_bytes=len(raw_bytes),
    )


def fetch_page(
    url: str,
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 20.0,
    max_article_bytes: int | None = None,
    follow_redirects: bool = True,
) -> FetchedPage:
    """直接 HTTP 抓取一个文章页（流式读取 + 大小上限；follow_redirects=True）。

    - ``guard.check_url(url, "fetch_external")`` 先行：内网/回环/非 http(s)
      目标 raise NetworkForbidden（不折算成 FetchError——政策拒绝不是传输
      失败，调用方需要区别对待）；
    - 传输异常按类别折算：超时 → timeout；DNS 解析失败（socket.gaierror
      根因）→ dns_error；其余（连接拒绝、重定向超限等）→ network_error；
    - 非 2xx → FetchError(http_4xx / http_5xx)，响应体不存留；
    - 超过 ``max_article_bytes``（默认 ``MAX_ARTICLE_BYTES``，8 MiB）截断，
      ``truncated=True``；
    - ``transport`` 注入供测试（httpx.MockTransport），生产缺省走真实网络。

    本函数不做文件闸门（调用方应使用 :func:`fetch_document` 路由）；
    保留给明确只要文章路径的既有调用。

    :raises NetworkForbidden: 目标被政策闸门拒绝（含重定向跳向禁止目标）
    :raises FetchError: 传输失败或非 2xx（category 脱敏）
    """
    cap = MAX_ARTICLE_BYTES if max_article_bytes is None else max_article_bytes
    guard.check_url(url, FETCH_EXTERNAL)
    with _make_client(guard, transport, timeout) as client:
        try:
            with _stream_with_redirects(
                client, "GET", url, guard, follow_redirects=follow_redirects
            ) as response:
                return _read_article_response(response, cap)
        except FetchError:
            raise
        except httpx.HTTPError as exc:
            raise _translate_transport_error(exc) from None


def probe_file_headers(
    url: str,
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 20.0,
) -> FileHeaders:
    """文件直链元数据探测：HEAD 优先，HEAD 不可用时流式 GET 取头即关。

    - **绝不迭代 body**：HEAD 无 body；GET 回退时响应头到手立即随上下文
      退出关闭流（应用层 body 消费为零，文件字节不落盘——铁律 2）；
    - 非 2xx（探测本身失败）按既有类别折算 FetchError；
    - 重定向逐跳过 NetworkGuard（与文章路径同一 request 事件钩子）。

    :raises NetworkForbidden: 目标被政策闸门拒绝（含重定向跳向禁止目标）
    :raises FetchError: 传输失败或非 2xx（category 脱敏）
    """
    guard.check_url(url, FETCH_EXTERNAL)
    with _make_client(guard, transport, timeout) as client:
        try:
            with _stream_with_redirects(client, "HEAD", url, guard) as response:
                if response.status_code not in _HEAD_UNSUPPORTED:
                    if not 200 <= response.status_code < 300:
                        raise _status_fetch_error(response.status_code)
                    return FileHeaders(
                        status=response.status_code,
                        final_url=str(response.url),
                        headers=MappingProxyType(dict(response.headers)),
                        method="head",
                    )
        except FetchError:
            raise
        except httpx.HTTPError as exc:
            raise _translate_transport_error(exc) from None
        # HEAD 不被支持（405/501）：流式 GET 只取响应头，退出 with 即关闭，
        # 不迭代 body（任务卡允许的回退路径）
        try:
            with _stream_with_redirects(client, "GET", url, guard) as streamed:
                if not 200 <= streamed.status_code < 300:
                    raise _status_fetch_error(streamed.status_code)
                return FileHeaders(
                    status=streamed.status_code,
                    final_url=str(streamed.url),
                    headers=MappingProxyType(dict(streamed.headers)),
                    method="get_headers",
                )
        except FetchError:
            raise
        except httpx.HTTPError as exc:
            raise _translate_transport_error(exc) from None


def fetch_document(
    url: str,
    *,
    guard: NetworkGuard,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 20.0,
    max_article_bytes: int | None = None,
) -> FetchOutcome:
    """抓取路由入口（R02-T02）：文件直链 → 仅登记元数据；文章页 → 正文。

    路由规则（:func:`siftark.identity.files.classify_file_link`）：

    1. URL 后缀已知是文件 → :func:`probe_file_headers`（HEAD 优先，
       不可用则流式 GET 取头即关），**不发正文 GET，不迭代 body**；
    2. 其余（含无后缀）→ 流式 GET：响应头到手先判文件（最终 URL 后缀 ∪
       MIME），是文件 → 关流返回 ``FileHeaders``（body 零迭代）；是文章
       → 继续流式读取正文至 ``max_article_bytes``（默认 8 MiB，超限截断）。

    重定向两种路径都逐跳过 NetworkGuard；非 2xx/传输失败沿用
    FetchError 脱敏类别；政策拒绝 NetworkForbidden 原样上抛（调用方
    需要区别对待）。

    :raises NetworkForbidden: 目标被政策闸门拒绝（含重定向跳向禁止目标）
    :raises FetchError: 传输失败或非 2xx（category 脱敏）
    """
    cap = MAX_ARTICLE_BYTES if max_article_bytes is None else max_article_bytes
    guard.check_url(url, FETCH_EXTERNAL)

    # 1. 已知文件后缀：直接走探测路径（HEAD/GET 取头，零 body 消费）
    if is_file_link_url(url):
        file_headers = probe_file_headers(
            url, guard=guard, transport=transport, timeout=timeout
        )
        verdict = classify_file_link(
            file_headers.final_url,
            file_headers.headers.get("content-type"),
            _content_length(file_headers.headers),
        )
        return FetchOutcome.file(file_headers, verdict)

    # 2. 文章候选：流式 GET，先看响应头（重定向已逐跳过闸后到手）
    with _make_client(guard, transport, timeout) as client:
        try:
            with _stream_with_redirects(client, "GET", url, guard) as response:
                # 非 2xx 在分类与读体之前如实失败（错误体不进内存）
                if not 200 <= response.status_code < 300:
                    raise _status_fetch_error(response.status_code)
                headers_snapshot = MappingProxyType(dict(response.headers))
                verdict = classify_file_link(
                    str(response.url),
                    response.headers.get("content-type"),
                    _content_length(response.headers),
                )
                if verdict.is_file:
                    # 文件直链：取头即关（退出 with 关流，body 零迭代）
                    return FetchOutcome.file(
                        FileHeaders(
                            status=response.status_code,
                            final_url=str(response.url),
                            headers=headers_snapshot,
                            method="get_headers",
                        ),
                        verdict,
                    )
                page = _read_article_response(response, cap)
        except FetchError:
            raise
        except httpx.HTTPError as exc:
            raise _translate_transport_error(exc) from None
    return FetchOutcome.article(page, verdict)


def record_fetch_error(
    queue: JobQueue, job_id: str, exc: FetchError, *, resource_id: str
) -> CaptureOutcome:
    if exc.category == "http_4xx":
        if exc.status == 401:
            state, category = JobState.NEEDS_LOGIN, "needs_login"
        elif exc.status == 403:
            state, category = JobState.NEEDS_CLIENT, "needs_client"
        elif exc.status == 429:
            state, category = JobState.RETRYABLE_FAILURE, "rate_limited"
        else:
            state, category = JobState.UNAVAILABLE, "upstream_gone"
    else:
        # dns_error / network_error / timeout / http_5xx：重试可能修复
        state, category = JobState.RETRYABLE_FAILURE, "network_error"
    return record_capture_failure(
        queue, job_id, state, category, resource_id=resource_id, capture_dir=None
    )
