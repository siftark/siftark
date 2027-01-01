"""capture_web_page 文件直链仅登记与抓取限额单测（R02-T02，对应 R01-1）。

口径（任务卡原文）：测量的是**应用层未消费 body**（CountingStream 只在
被迭代时计数）与**文件落盘次数**（capture 目录不得创建、artifacts 0 行），
不宣称网络链路绝对没有传入任何字节。
"""

from __future__ import annotations

import json

import httpx

from siftark.adapters.web.pipeline import capture_web_page
from siftark.jobs import JobState
from siftark.objects.manifest import validate_manifest
from siftark.policy import NetworkGuard

PDF_URL = "https://example.com/report.pdf"
ENTRY_URL = "https://example.com/entry"
FINAL_PDF_URL = "https://example.com/final.pdf"
NOSUFFIX_URL = "https://example.com/download/abc"

PDF_MIME = "application/pdf"
PDF_TOTAL = 9 + 16384 * 2  # R01 probes.json offline_binary 的 32777 字节形态


class CountingStream(httpx.SyncByteStream):
    """计数流（复刻 R01 probes.json 的 BinaryStream）。"""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.consumed_chunks = 0
        self.consumed_bytes = 0

    def __iter__(self):
        for chunk in self._chunks:
            self.consumed_chunks += 1
            self.consumed_bytes += len(chunk)
            yield chunk


def pdf_body() -> CountingStream:
    return CountingStream([b"%PDF-1.7\n", b"x" * 16384, b"x" * 16384])


def make_file_transport(
    methods: list[str],
    stream: CountingStream,
    *,
    head_status: int = 200,
    final_mime: str = PDF_MIME,
    redirect_to: str | None = None,
) -> httpx.MockTransport:
    """文件直链 MockTransport：HEAD 可配状态码；GET 才挂计数流。"""

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(f"{request.method} {request.url.path}")
        if redirect_to is not None and request.url.path == "/entry":
            return httpx.Response(302, headers={"Location": redirect_to}, text="")
        if request.method == "HEAD":
            return httpx.Response(
                head_status,
                headers={"Content-Type": final_mime, "Content-Length": str(PDF_TOTAL)},
            )
        return httpx.Response(200, headers={"Content-Type": final_mime}, stream=stream)

    return httpx.MockTransport(handler)


def run_capture(db, policy_obj, tmp_path, transport, result, **kwargs):
    conn, queue = db
    return capture_web_page(
        conn,
        queue,
        result.job_id,
        library_root=tmp_path,
        policy=policy_obj,
        transport=transport,
        **kwargs,
    )


_TABLES = ("captures", "artifacts", "documents")

#: _TABLES 字面映射 → 字面计数语句（Mimosa 闸：不拼 SQL）
_TABLE_COUNT_SQL = {
    "resources": "SELECT COUNT(*) FROM resources",
    "captures": "SELECT COUNT(*) FROM captures",
    "artifacts": "SELECT COUNT(*) FROM artifacts",
    "documents": "SELECT COUNT(*) FROM documents",
    "user_notes": "SELECT COUNT(*) FROM user_notes",
}


def _counts(conn) -> dict[str, int]:
    # 表名是结构标识：仅查 _TABLES 字面白名单（字面语句映射）
    return {
        table: int(conn.execute(sql).fetchone()[0])
        for table, sql in _TABLE_COUNT_SQL.items()
    }


def assert_registered_file_only(
    db, tmp_path, outcome, result, *, provenance_method: str
) -> None:
    """R01-1 验收断言集：类型=file、仅登记、零 body、零落盘。"""
    conn, queue = db
    rid, cid = result.resource_id, outcome.capture_id

    assert outcome.state is JobState.COMPLETED
    assert outcome.coverage_mode == "metadata_only"
    assert outcome.error_category is None

    # 资源类型与标题（文件名兜底）
    res = conn.execute(
        "SELECT content_type, title FROM resources WHERE resource_id=?", (rid,)
    ).fetchone()
    assert res["content_type"] == "file"
    assert res["title"]

    # capture：仅登记口径
    cap = conn.execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
    assert cap["coverage_mode"] == "metadata_only"
    assert cap["coverage_complete"] == 1
    assert json.loads(cap["missing"]) == []
    assert cap["adapter"] == "web"

    # 落盘 0：无 artifacts、无 documents、capture 目录不存在
    # （全键比对：_TABLE_COUNT_SQL 五表——8d8a5b2 扩表时漏改本断言，
    # S01/S02 各自独立按原意图补齐 resources/user_notes 两键）
    counts = _counts(conn)
    assert counts == {
        "resources": 1,
        "captures": 1,
        "artifacts": 0,
        "documents": 0,
        "user_notes": 0,
    }
    assert not (tmp_path / "objects" / rid / "captures" / cid).exists()

    # resource 级 manifest（零 artifact 资料包）仍过 schema 校验
    manifest = json.loads((tmp_path / "objects" / rid / "manifest.json").read_text("utf-8"))
    validate_manifest(manifest)
    assert manifest["content_type"] == "file"
    assert manifest["coverage"] == {"mode": "metadata_only", "complete": True, "missing": []}
    assert manifest["artifacts"] == []
    assert manifest["provenance"]["method"] == provenance_method

    # job 终态干净
    job = queue.get(result.job_id)
    assert job.state is JobState.COMPLETED
    assert job.capture_id == cid
    assert job.last_error is None


class TestR01RegressionPdfFixture:
    """R01-1 反例复现：PDF 直链旧行为（GET 全量 32777 字节 + 误判文章）。"""

    def test_pdf_registered_only_zero_body_zero_disk(
        self, db, policy_obj, tmp_path, submit_web
    ):
        result = submit_web(PDF_URL)
        methods: list[str] = []
        stream = pdf_body()
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport(methods, stream),
            result=result,
        )
        assert_registered_file_only(
            db, tmp_path, outcome, result, provenance_method="head"
        )
        # 应用层 body 迭代 = 0；且已知后缀路径根本不发 GET
        assert stream.consumed_chunks == 0
        assert stream.consumed_bytes == 0
        assert methods == ["HEAD /report.pdf"]

    def test_completed_file_job_idempotent_rerun(
        self, db, policy_obj, tmp_path, submit_web
    ):
        result = submit_web(PDF_URL)
        methods: list[str] = []
        transport = make_file_transport(methods, pdf_body())
        first = run_capture(db, policy_obj, tmp_path, transport, result=result)
        second = run_capture(db, policy_obj, tmp_path, transport, result=result)
        assert second.capture_id == first.capture_id
        assert second.state is JobState.COMPLETED
        assert methods == ["HEAD /report.pdf"], "幂等重入不得重复探测"

    def test_manual_content_type_not_overwritten(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web(PDF_URL)
        conn, _ = db
        conn.execute(
            "UPDATE resources SET content_type='video', title='手工已填' WHERE resource_id=?",
            (result.resource_id,),
        )
        conn.commit()
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport([], pdf_body()),
            result=result,
        )
        assert outcome.state is JobState.COMPLETED
        row = conn.execute(
            "SELECT content_type, title FROM resources WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
        assert row["content_type"] == "video"
        assert row["title"] == "手工已填"


class TestHeadUnsupported:
    def test_head_405_get_headers_fallback(self, db, policy_obj, tmp_path, submit_web):
        """HEAD 405：流式 GET 取头即关——body 迭代仍为 0。"""
        result = submit_web(PDF_URL)
        methods: list[str] = []
        stream = pdf_body()
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport(methods, stream, head_status=405),
            result=result,
        )
        assert_registered_file_only(
            db, tmp_path, outcome, result, provenance_method="get_headers"
        )
        assert stream.consumed_chunks == 0
        assert methods == ["HEAD /report.pdf", "GET /report.pdf"]

    def test_head_501_get_headers_fallback(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web(PDF_URL)
        methods: list[str] = []
        stream = pdf_body()
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport(methods, stream, head_status=501),
            result=result,
        )
        assert outcome.coverage_mode == "metadata_only"
        assert stream.consumed_chunks == 0
        assert methods == ["HEAD /report.pdf", "GET /report.pdf"]

    def test_head_404_lands_upstream_gone(self, db, policy_obj, tmp_path, submit_web):
        """探测本身失败按既有类别折算，不造资料包。"""
        result = submit_web(PDF_URL)
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport([], pdf_body(), head_status=404),
            result=result,
        )
        assert outcome.state is JobState.UNAVAILABLE
        _, queue = db
        assert queue.get(result.job_id).last_error == "upstream_gone"
        assert _counts(db[0])["captures"] == 0
        assert not (tmp_path / "objects").exists()


class TestNoSuffixFile:
    def test_octet_stream_registered_from_response_mime(
        self, db, policy_obj, tmp_path, submit_web
    ):
        """无后缀文件：响应 MIME application/octet-stream → 仅登记。"""
        result = submit_web(NOSUFFIX_URL)
        methods: list[str] = []
        stream = pdf_body()

        def handler(request: httpx.Request) -> httpx.Response:
            methods.append(f"{request.method} {request.url.path}")
            return httpx.Response(
                200, headers={"Content-Type": "application/octet-stream"}, stream=stream
            )

        outcome = run_capture(
            db, policy_obj, tmp_path, httpx.MockTransport(handler), result=result
        )
        assert_registered_file_only(
            db, tmp_path, outcome, result, provenance_method="get_headers"
        )
        assert stream.consumed_chunks == 0
        assert methods == ["GET /download/abc"]


class TestRedirectToFile:
    def test_public_entry_redirects_to_pdf(self, db, policy_obj, tmp_path, submit_web):
        """无后缀入口 302 跳 .pdf：逐跳过闸后按最终响应登记文件。"""
        result = submit_web(ENTRY_URL)
        methods: list[str] = []
        stream = pdf_body()
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport(methods, stream, redirect_to=FINAL_PDF_URL),
            result=result,
        )
        assert_registered_file_only(
            db, tmp_path, outcome, result, provenance_method="get_headers"
        )
        assert stream.consumed_chunks == 0
        assert methods == ["GET /entry", "GET /final.pdf"]
        # 展开后的最终 URL 如实登记
        cap = db[0].execute(
            "SELECT resolved_page_url FROM captures WHERE capture_id=?",
            (outcome.capture_id,),
        ).fetchone()
        assert cap["resolved_page_url"] == FINAL_PDF_URL

    def test_file_never_enters_article_extraction_fallback(
        self, db, policy_obj, tmp_path, submit_web, monkeypatch
    ):
        """已识别文件不得进入文章提取/正文校验兜底（JS 渲染梯度前置闸门）。"""
        result = submit_web(PDF_URL)

        def explode(*args, **kwargs):  # pragma: no cover - 断言即失败信息
            raise AssertionError("文件直链不得进入文章提取/校验管道")

        monkeypatch.setattr(
            "siftark.adapters.web.pipeline.classify_page", explode
        )
        monkeypatch.setattr(
            "siftark.adapters.web.pipeline.extract_article", explode
        )
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_file_transport([], pdf_body()),
            result=result,
        )
        assert outcome.state is JobState.COMPLETED
        assert outcome.coverage_mode == "metadata_only"


class TestOversizeHtml:
    def test_truncated_body_records_missing(
        self, db, policy_obj, tmp_path, submit_web, monkeypatch
    ):
        """超大 HTML：截断到上限 + missing 记录（complete=0），仍可检索。"""
        from siftark.adapters.web import fetch as fetch_mod

        cap = 4096
        monkeypatch.setattr(fetch_mod, "MAX_ARTICLE_BYTES", cap)
        paragraphs = "".join(
            f"<p>正文段落编号{i}的内容补充</p>\n" for i in range(800)
        )
        html = (
            "<html><head><title>大文章</title></head><body><article>"
            f"{paragraphs}</article></body></html>"
        )
        stream = CountingStream([html.encode("utf-8")])

        url = "https://blog.example.com/posts/huge"
        result = submit_web(url)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={
                    "Content-Type": "text/html; charset=utf-8",
                    "Content-Length": str(len(html.encode("utf-8"))),
                },
                stream=stream,
            )

        outcome = run_capture(
            db, policy_obj, tmp_path, httpx.MockTransport(handler), result=result
        )
        conn, queue = db
        rid, cid = result.resource_id, outcome.capture_id

        assert outcome.state is JobState.COMPLETED
        assert outcome.coverage_mode == "full_text"
        assert queue.get(result.job_id).state is JobState.COMPLETED
        # 单一整块流：块粒度决定单次拉取量（无法部分拉取一块）；
        # 应用层**保留**的字节仍严格等于上限（source.html 断言见下）
        total = len(html.encode("utf-8"))
        assert total > cap
        assert stream.consumed_bytes == total

        cap_row = conn.execute(
            "SELECT coverage_complete, missing FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
        assert cap_row["coverage_complete"] == 0
        assert json.loads(cap_row["missing"]) == [f"body_truncated:{cap}"]

        manifest = json.loads(
            (tmp_path / "objects" / rid / "manifest.json").read_text("utf-8")
        )
        validate_manifest(manifest)
        assert manifest["coverage"]["complete"] is False
        assert manifest["coverage"]["missing"] == [f"body_truncated:{cap}"]

        # 截断正文仍入检索（documents>0），source.html 只存截断后内容
        docs = int(
            conn.execute(
                "SELECT COUNT(*) FROM documents WHERE capture_id=?", (cid,)
            ).fetchone()[0]
        )
        assert docs > 0
        source_html = (
            tmp_path / "objects" / rid / "captures" / cid / "source.html"
        ).read_bytes()
        assert len(source_html) == cap


class TestIllegalTarget:
    def test_file_url_guard_refusal_policy_refused(
        self, db, policy_obj, tmp_path, submit_web, monkeypatch
    ):
        """非法目标（解析到内网）：文件路径同样政策拒绝，零请求。"""
        result = submit_web(PDF_URL)
        requests: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            return httpx.Response(200, headers={"Content-Type": PDF_MIME})

        def _factory(policy):
            return NetworkGuard(policy, resolver=lambda host: ["10.0.0.1"])

        monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
        outcome = run_capture(
            db, policy_obj, tmp_path, httpx.MockTransport(handler), result=result
        )
        assert outcome.state is JobState.UNAVAILABLE
        assert outcome.error_category == "policy_refused"
        _, queue = db
        assert queue.get(result.job_id).last_error == "policy_refused"
        assert requests == []
        assert _counts(db[0])["captures"] == 0
