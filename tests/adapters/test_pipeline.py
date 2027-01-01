"""capture_web_page 端到端单测：tmp_path 假库根 + 临时 catalog + MockTransport。

覆盖：正常文章全链、五类 200≠正文失败落点、网络错误、HTTP 4xx、半成品
保留不登记、幂等重入（fetch 计数不增）、非 web 平台拒绝、图片全失败
仍 completed + missing 记录。
"""

from __future__ import annotations

import json

import httpx
import pytest

from siftark.adapters.web.extract import extract_article
from siftark.adapters.web.pipeline import capture_web_page
from siftark.identity import ShortLinkUnresolved
from siftark.identity.types import CanonicalIdentity, UrlIdentity
from siftark.jobs import IllegalTransition, JobNotFound, JobState
from siftark.objects.manifest import validate_manifest
from siftark.policy import NetworkGuard

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
IMG1_URL = "https://cdn.example.com/img/pipeline-diagram.png"
IMG2_URL = "https://cdn.example.com/img/package-layout.png"

def _sample_img(fmt: str, color: tuple[int, int, int]) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, format=fmt)
    return buf.getvalue()


PNG_BYTES = _sample_img("PNG", (10, 110, 210))
JPEG_BYTES = _sample_img("JPEG", (210, 80, 40))

GOOD_IMAGES = {
    IMG1_URL: (200, PNG_BYTES, "image/png"),
    IMG2_URL: (200, JPEG_BYTES, "image/jpeg"),
}


def make_transport(
    page_html: str,
    *,
    images: dict | None = None,
    page_mode: str = "ok",
    counter: list | None = None,
    page_url: str = ARTICLE_URL,
) -> httpx.MockTransport:
    """单页 + 若干图片的 MockTransport。page_mode: ok/404/429/network。

    page_url：正文页 URL（默认 ARTICLE_URL；submitted_url 语义测试用别的
    host/path 时复用本工厂）。
    """
    if images is None:
        images = dict(GOOD_IMAGES)

    def handler(request: httpx.Request) -> httpx.Response:
        if counter is not None:
            counter.append(str(request.url))
        url = str(request.url)
        if url == page_url:
            if page_mode == "network":
                raise httpx.ConnectError("connection refused")
            if page_mode == "404":
                return httpx.Response(404, text="gone")
            if page_mode == "429":
                return httpx.Response(429, text="slow down")
            return httpx.Response(
                200, text=page_html, headers={"Content-Type": "text/html; charset=utf-8"}
            )
        if url in images:
            status, body, ctype = images[url]
            return httpx.Response(status, content=body, headers={"Content-Type": ctype})
        return httpx.Response(404, text="unexpected url")

    return httpx.MockTransport(handler)


def run_capture(db, policy_obj, tmp_path, transport, **kwargs):
    conn, queue = db
    result = kwargs.pop("result")
    return capture_web_page(
        conn,
        queue,
        result.job_id,
        library_root=tmp_path,
        policy=policy_obj,
        transport=transport,
        **kwargs,
    )


_COUNT_SQL: dict[str, str] = {
    "resources": "SELECT COUNT(*) AS n FROM resources",
    "captures": "SELECT COUNT(*) AS n FROM captures",
    "artifacts": "SELECT COUNT(*) AS n FROM artifacts",
    "documents": "SELECT COUNT(*) AS n FROM documents",
    "jobs": "SELECT COUNT(*) AS n FROM jobs",
    "relations": "SELECT COUNT(*) AS n FROM relations",
    "user_notes": "SELECT COUNT(*) AS n FROM user_notes",
    "vec_docs": "SELECT COUNT(*) AS n FROM vec_docs",
}


def _count(conn, table: str) -> int:
    # 表名是结构标识不能绑定参数：只查上面的字面 SQL 白名单
    sql = _COUNT_SQL.get(table)
    if sql is None:
        raise ValueError(f"unknown table: {table!r}")
    return int(conn.execute(sql).fetchone()["n"])


class TestHappyPath:
    def test_full_chain(self, db, policy_obj, tmp_path, load_fixture, fixture_path, submit_web):
        result = submit_web()
        conn, queue = db
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_transport(load_fixture("article.html")),
            result=result,
        )
        rid, cid = result.resource_id, outcome.capture_id
        assert outcome.state is JobState.COMPLETED
        assert cid
        assert outcome.coverage_mode == "full_text"

        # 资料包：resource 级 manifest 存在且过 schema 校验，coverage=full_text
        manifest_path = tmp_path / "objects" / rid / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        validate_manifest(manifest)
        assert manifest["coverage"] == {"mode": "full_text", "complete": True, "missing": []}
        assert manifest["content_type"] == "article"
        assert manifest["published_at"] == "2026-09-01T08:00:00+08:00"
        assert manifest["provenance"]["adapter"] == "web"
        assert manifest["provenance"]["method"] == "direct_http"

        # catalog 三表
        assert _count(conn, "captures") == 1
        assert _count(conn, "artifacts") == 4  # source_html + source_text + 2 图
        cap = conn.execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
        assert cap["access_state"] == "public"
        assert cap["coverage_mode"] == "full_text"
        assert cap["coverage_complete"] == 1
        assert cap["dir"] == f"objects/{rid}/captures/{cid}"
        assert cap["published_at"] == "2026-09-01T08:00:00+08:00"
        kinds = {
            row["kind"]
            for row in conn.execute("SELECT kind FROM artifacts WHERE capture_id=?", (cid,))
        }
        assert kinds == {"source_html", "source_text", "image"}

        # P3-1 documents 检索单元：行数==段落数（标题不进）、ord 从 0 连续、
        # 文章无时间轴 start_ms/end_ms=NULL；文本与提取器 paragraphs 一致
        article = extract_article(load_fixture("article.html"), ARTICLE_URL)
        expected_paragraphs = [p for p in article.paragraphs if p]
        assert expected_paragraphs  # 夹具腐烂保护：段落数为 0 时本断言无意义
        docs = conn.execute(
            "SELECT ord, start_ms, end_ms, text, kind FROM documents "
            "WHERE capture_id=? ORDER BY ord",
            (cid,),
        ).fetchall()
        # R03-T04（V04 语义）：documents 是结构块集合（标题/列表/代码/表格
        # 行全进），段落数不再是总行数——改按「段落块文本逐字在集合中」断言
        doc_texts = [d["text"] for d in docs]
        for para in expected_paragraphs:
            assert para in doc_texts
        assert [d["ord"] for d in docs] == list(range(len(docs)))  # ord 连续 0 基
        assert all(d["start_ms"] is None and d["end_ms"] is None for d in docs)
        assert any(d["kind"] == "heading" for d in docs)  # 结构块确实进来了
        probe = expected_paragraphs[0][:3].replace('"', '""')
        hits = conn.execute(
            "SELECT COUNT(*) FROM docs_fts WHERE docs_fts MATCH ?", (f'"{probe}"',)
        ).fetchone()[0]
        assert hits >= 1

        # resources 回填
        res = conn.execute("SELECT * FROM resources WHERE resource_id=?", (rid,)).fetchone()
        assert res["title"] == "构建本地优先收藏库：动机、架构与第一步"
        assert res["author"] == "张三"
        assert res["content_type"] == "article"
        # R03-T04：标题作为 heading 块进 documents（kind 标注；V04 语义
        # 取代 P3-1 的「标题只走 resources 通道」——结构检索需要标题块）
        heading_texts = [d["text"] for d in docs if d["kind"] == "heading"]
        assert res["title"] in heading_texts

        # job 终态与 capture_id
        job = queue.get(result.job_id)
        assert job.state is JobState.COMPLETED
        assert job.capture_id == cid

        # source.html 字节 == fixture 字节
        capture_dir = tmp_path / "objects" / rid / "captures" / cid
        fixture_bytes = fixture_path("article.html").read_bytes()
        assert (capture_dir / "source.html").read_bytes() == fixture_bytes

        # source-text.md：frontmatter + 图片相对路径重写
        source_text = (capture_dir / "source-text.md").read_text(encoding="utf-8")
        assert source_text.startswith("---\n")
        for line in (
            'title: "构建本地优先收藏库：动机、架构与第一步"',
            'author: "张三"',
            'published_at: "2026-09-01T08:00:00+08:00"',
            f'source_url: "{ARTICLE_URL}"',
        ):
            assert line in source_text
        assert "archived_at: \"" in source_text
        assert f"](captures/{cid}/assets/" in source_text
        assert IMG1_URL not in source_text and IMG2_URL not in source_text
        assert "```python" in source_text  # 全文结构保留

    def test_single_readability_and_single_source_parse(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        import lxml.html
        import readability

        import siftark.adapters.web.extract as web_extract
        import siftark.adapters.web.pipeline as web_pipeline
        import siftark.extract.html as html_extract

        html = load_fixture("article.html")
        readability_calls = 0
        source_parse_calls = 0
        orig_doc = readability.Document
        orig_fromstring = lxml.html.fromstring

        class CountingDoc(orig_doc):
            def __init__(self, *args, **kwargs):
                nonlocal readability_calls
                readability_calls += 1
                super().__init__(*args, **kwargs)

        def counting_fromstring(payload, *args, **kwargs):
            nonlocal source_parse_calls
            if isinstance(payload, str) and payload == html:
                source_parse_calls += 1
            return orig_fromstring(payload, *args, **kwargs)

        monkeypatch.setattr(web_extract, "Document", CountingDoc)
        monkeypatch.setattr(html_extract, "Document", CountingDoc)
        monkeypatch.setattr(web_pipeline.lxml.html, "fromstring", counting_fromstring)
        monkeypatch.setattr(web_extract.lxml.html, "fromstring", counting_fromstring)
        monkeypatch.setattr(html_extract.lxml.html, "fromstring", counting_fromstring)

        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(html), result=result
        )
        assert outcome.state is JobState.COMPLETED
        assert readability_calls == 1
        assert source_parse_calls == 1
        conn, _ = db
        blocks = conn.execute(
            "SELECT text FROM documents WHERE capture_id=?", (outcome.capture_id,)
        ).fetchall()
        assert blocks

    def test_existing_content_type_not_overwritten(
        self, db, policy_obj, tmp_path, load_fixture, submit_web
    ):
        result = submit_web()
        conn, _ = db
        conn.execute(
            "UPDATE resources SET content_type='file', title='手工已填' WHERE resource_id=?",
            (result.resource_id,),
        )
        conn.commit()
        run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")), result=result
        )
        row = conn.execute(
            "SELECT content_type, title FROM resources WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
        assert row["content_type"] == "file"
        assert row["title"] == "手工已填"


class TestIdempotentRerun:
    def test_completed_job_returns_without_refetching(
        self, db, policy_obj, tmp_path, load_fixture, submit_web
    ):
        result = submit_web()
        counter: list[str] = []
        transport = make_transport(load_fixture("article.html"), counter=counter)
        first = run_capture(db, policy_obj, tmp_path, transport, result=result)
        assert first.state is JobState.COMPLETED
        calls_after_first = len(counter)
        assert calls_after_first == 3  # 页面 1 + 图片 2

        second = run_capture(db, policy_obj, tmp_path, transport, result=result)
        assert second.state is JobState.COMPLETED
        assert second.capture_id == first.capture_id
        assert len(counter) == calls_after_first  # 零重抓
        _, queue = db
        assert queue.get(result.job_id).state is JobState.COMPLETED


class TestSubmittedUrl:
    """submitted_url 原串语义（§3.2「用户提交的原始URL」+ §3.6 四档分立）。

    submitted 原样存档（不做追踪参数清洗）/ resolved 展开 / canonical 清洗，
    三档分立；抓取本身永远走规范化 fetch_url（resources.native_id）。
    """

    def test_original_string_archived_verbatim(
        self, db, policy_obj, tmp_path, load_fixture, submit_web
    ):
        """原串含会被清洗的 utm 参数：两处存档用原串，抓取走规范化 URL。"""
        original = "https://example.com/post/?utm_source=x&utm_medium=y"
        canonical = "https://example.com/post"  # 去尾斜杠 + 剥 utm 后的 native_id
        result = submit_web(canonical)
        conn, _ = db
        counter: list[str] = []
        transport = make_transport(
            load_fixture("article.html"), counter=counter, page_url=canonical
        )
        outcome = run_capture(
            db, policy_obj, tmp_path, transport, result=result, submitted_url=original
        )
        assert outcome.state is JobState.COMPLETED

        rid, cid = result.resource_id, outcome.capture_id
        manifest = json.loads(
            (tmp_path / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
        )
        validate_manifest(manifest)
        # manifest：submitted 原样（utm 参数不剥）；canonical 仍是清洗后形态
        assert manifest["submitted_url"] == original
        assert manifest["canonical_identity"]["native_id"] == canonical
        # catalog：captures.submitted_url 同样原样
        cap = conn.execute(
            "SELECT submitted_url FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
        assert cap["submitted_url"] == original
        # 抓取收到的是规范化 URL：首个请求即正文页，host/path 无 utm 无尾斜杠
        assert counter[0] == canonical
        assert all("utm_" not in url for url in counter)

    def test_default_falls_back_to_native_id(
        self, db, policy_obj, tmp_path, load_fixture, submit_web
    ):
        """不传 submitted_url：向后兼容，两处存档仍用 native_id（规范化 URL）。"""
        result = submit_web()
        conn, _ = db
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_transport(load_fixture("article.html")),
            result=result,
        )
        assert outcome.state is JobState.COMPLETED
        rid, cid = result.resource_id, outcome.capture_id
        manifest = json.loads(
            (tmp_path / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["submitted_url"] == ARTICLE_URL
        cap = conn.execute(
            "SELECT submitted_url FROM captures WHERE capture_id=?", (cid,)
        ).fetchone()
        assert cap["submitted_url"] == ARTICLE_URL


class TestVerdictFailures:
    """200≠正文的五类失败：不落盘假资料包，不建 captures 行。"""

    def _assert_no_package(self, tmp_path, db, outcome, job_id, state, category):
        assert outcome.state is state
        assert outcome.capture_id is None
        assert outcome.coverage_mode is None
        _, queue = db
        job = queue.get(job_id)
        assert job.state is state
        assert job.last_error == category
        assert not (tmp_path / "objects").exists()
        assert _count(db[0], "captures") == 0
        assert _count(db[0], "artifacts") == 0

    def test_captcha_page(self, db, policy_obj, tmp_path, load_fixture, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("captcha.html")), result=result
        )
        self._assert_no_package(
            tmp_path, db, outcome, result.job_id, JobState.RETRYABLE_FAILURE, "captcha_detected"
        )

    def test_login_wall(self, db, policy_obj, tmp_path, load_fixture, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("login_wall.html")),
            result=result,
        )
        self._assert_no_package(
            tmp_path, db, outcome, result.job_id, JobState.NEEDS_LOGIN, "needs_login"
        )

    def test_empty_shell_needs_client(self, db, policy_obj, tmp_path, load_fixture, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("shell.html")), result=result
        )
        self._assert_no_package(
            tmp_path, db, outcome, result.job_id, JobState.NEEDS_CLIENT, "needs_client"
        )

    def test_preview_page(self, db, policy_obj, tmp_path, load_fixture, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("preview.html")), result=result
        )
        self._assert_no_package(
            tmp_path, db, outcome, result.job_id, JobState.RETRYABLE_FAILURE, "template_changed"
        )

    def test_too_short_partial(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web()
        tiny = "<html><body><article><p>太短</p></article></body></html>"
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(tiny), result=result
        )
        # partial 需经 metadata_saved（§3.5 白名单），但同样不落盘
        self._assert_no_package(
            tmp_path, db, outcome, result.job_id, JobState.PARTIAL, "decode_error"
        )


class TestNetworkAndHttpFailures:
    def test_network_error(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport("", page_mode="network"), result=result
        )
        assert outcome.state is JobState.RETRYABLE_FAILURE
        _, queue = db
        assert queue.get(result.job_id).last_error == "network_error"
        assert _count(db[0], "captures") == 0

    def test_http_404_unavailable(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport("", page_mode="404"), result=result
        )
        assert outcome.state is JobState.UNAVAILABLE
        _, queue = db
        assert queue.get(result.job_id).last_error == "upstream_gone"

    def test_http_429_rate_limited(self, db, policy_obj, tmp_path, submit_web):
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport("", page_mode="429"), result=result
        )
        assert outcome.state is JobState.RETRYABLE_FAILURE
        _, queue = db
        assert queue.get(result.job_id).last_error == "rate_limited"

    def test_network_guard_refusal_policy_refused(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """NetworkGuard 政策拒绝 → unavailable(policy_refused) 专用类别。

        解析器注入内网地址（10/8），闸门 fetch_external 前置检查即拒；
        不冒充 internal_error（政策拒绝不是内部错误）。
        """
        result = submit_web()

        def _factory(policy):
            return NetworkGuard(policy, resolver=lambda host: ["10.0.0.1"])

        monkeypatch.setattr("siftark.adapters.web.pipeline.NetworkGuard", _factory)
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")),
            result=result,
        )
        assert outcome.state is JobState.UNAVAILABLE
        assert outcome.error_category == "policy_refused"
        _, queue = db
        assert queue.get(result.job_id).last_error == "policy_refused"
        assert _count(db[0], "captures") == 0

    def test_short_link_unresolved(
        self, db, policy_obj, tmp_path, submit_web, monkeypatch
    ):
        """短链无法展开 → retryable_failure(network_error)（任务卡 b 项决策）。"""
        result = submit_web()

        def boom(url, expander=None):
            raise ShortLinkUnresolved(url)

        monkeypatch.setattr(
            "siftark.adapters.web.pipeline.parse_identity", boom
        )
        outcome = run_capture(db, policy_obj, tmp_path, make_transport(""), result=result)
        assert outcome.state is JobState.RETRYABLE_FAILURE
        _, queue = db
        assert queue.get(result.job_id).last_error == "network_error"


class TestPartialWriteDiscipline:
    def test_half_written_dir_kept_but_not_registered(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """中途异常：半成品目录保留（不删）但不登记 capture 行。"""
        result = submit_web()

        def exploding_localize(*args, **kwargs):
            raise RuntimeError("disk exploded mid-capture")

        monkeypatch.setattr(
            "siftark.adapters.web.pipeline.localize_images", exploding_localize
        )
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")),
            result=result,
        )
        assert outcome.state is JobState.RETRYABLE_FAILURE
        _, queue = db
        assert queue.get(result.job_id).last_error == "internal_error"
        # 半成品目录：source.html 已写、manifest 未写、无 captures 行
        assert outcome.capture_dir is not None
        assert (outcome.capture_dir / "source.html").exists()
        assert not (outcome.capture_dir.parent.parent / "manifest.json").exists()
        assert _count(db[0], "captures") == 0

    def test_failed_refetch_db_commit_restores_previous_manifest(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """CDX-BUG-04: failed DB registration on web refetch restores prior manifest.json."""
        result = submit_web()
        conn, queue = db
        first = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")), result=result
        )
        assert first.state is JobState.COMPLETED
        manifest_path = tmp_path / "objects" / result.resource_id / "manifest.json"
        old_bytes = manifest_path.read_bytes()

        j2 = queue.new_job(result.resource_id)
        monkeypatch.setattr(
            "siftark.adapters.web.pipeline.register_article_capture",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db fail")),
        )
        second = capture_web_page(
            conn,
            queue,
            j2,
            library_root=tmp_path,
            policy=policy_obj,
            transport=make_transport(load_fixture("article.html")),
        )
        assert second.state is JobState.RETRYABLE_FAILURE
        assert manifest_path.read_bytes() == old_bytes

    def test_second_service_cannot_delete_inflight_publish_originals(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """Codex #3: capture_publish_lock blocks concurrent recovery until DB commit."""
        import threading

        from siftark.adapters.web import pipeline as web_pipeline
        from siftark.service import ClipService, LibraryConfig

        recovery_done = threading.Event()
        recovery_errors: list[BaseException] = []
        blocked_while_inflight: list[bool] = []
        orig_register = web_pipeline.register_article_capture
        t_rec_holder: list[threading.Thread] = []

        def run_second_service_recovery():
            try:
                other = ClipService(LibraryConfig(tmp_path))
                other.recover_pending_browser_x(lock=True, strict=True)
            except BaseException as exc:  # pragma: no cover
                recovery_errors.append(exc)
            finally:
                recovery_done.set()

        def paused_register(*args, **kwargs):
            t_rec = threading.Thread(target=run_second_service_recovery)
            t_rec_holder.append(t_rec)
            t_rec.start()
            # Recovery must stay blocked on capture_publish_lock while publish is uncommitted
            blocked_while_inflight.append(not recovery_done.wait(timeout=0.25))
            writer = kwargs["writer"]
            assert (writer.capture_dir / "source.html").is_file()
            return orig_register(*args, **kwargs)

        monkeypatch.setattr(web_pipeline, "register_article_capture", paused_register)
        result = submit_web()
        conn, _queue = db
        outcome = run_capture(
            db,
            policy_obj,
            tmp_path,
            make_transport(load_fixture("article.html")),
            result=result,
        )
        assert len(t_rec_holder) == 1
        t_rec_holder[0].join(timeout=5.0)

        assert blocked_while_inflight == [True]
        assert recovery_errors == []
        assert recovery_done.is_set()
        assert outcome.state is JobState.COMPLETED
        cap_dir = outcome.capture_dir
        assert cap_dir is not None and (cap_dir / "source.html").is_file()
        assert (cap_dir / "source-text.md").is_file()
        assert _count(conn, "captures") == 1

    def test_failed_rollback_preserves_pending_journal_and_holds_lock(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """B4: failed manifest rollback keeps pending journal on disk and holds lock."""
        from contextlib import contextmanager

        from siftark.adapters.web import pipeline as web_pipeline
        from siftark.adapters.web.fetch import FileHeaders
        from siftark.objects import writer as writer_mod
        from siftark.service import capture_journal as cj_mod

        # Case 1: article refetch rollback failure preserves pending journal
        result = submit_web()
        conn, queue = db
        first = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")), result=result
        )
        assert first.state is JobState.COMPLETED
        j2 = queue.new_job(result.resource_id)
        pending_dir = tmp_path / cj_mod.ARTICLE_PUBLISH_PENDING_DIR
        before = set(pending_dir.iterdir()) if pending_dir.exists() else set()

        orig_atomic = writer_mod.atomic_write_bytes
        manifest_writes = [0]

        def failing_atomic(path, data):
            if path.name == "manifest.json":
                manifest_writes[0] += 1
                if manifest_writes[0] >= 2:
                    raise OSError("disk full during rollback")
            return orig_atomic(path, data)

        monkeypatch.setattr(
            web_pipeline,
            "register_article_capture",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("db fail")),
        )
        monkeypatch.setattr(writer_mod, "atomic_write_bytes", failing_atomic)
        second = capture_web_page(
            conn,
            queue,
            j2,
            library_root=tmp_path,
            policy=policy_obj,
            transport=make_transport(load_fixture("article.html")),
        )
        assert second.state is JobState.RETRYABLE_FAILURE
        assert manifest_writes[0] == 2
        after = set(pending_dir.iterdir()) if pending_dir.exists() else set()
        assert len(after - before) == 1, "pending journal must remain on disk after rollback error"

        # Case 2: file-only registration holds capture_publish_lock through rollback
        lock_events: list[str] = []
        orig_lock = cj_mod.capture_publish_lock

        @contextmanager
        def tracking_lock(root):
            lock_events.append("enter")
            with orig_lock(root):
                try:
                    yield
                finally:
                    lock_events.append("exit")

        orig_restore = web_pipeline._restore_manifest_if_uncommitted

        def tracking_restore(*args, **kwargs):
            lock_events.append("rollback")
            return orig_restore(*args, **kwargs)

        monkeypatch.setattr(cj_mod, "capture_publish_lock", tracking_lock)
        monkeypatch.setattr(web_pipeline, "_restore_manifest_if_uncommitted", tracking_restore)
        monkeypatch.setattr(writer_mod, "atomic_write_bytes", orig_atomic)
        conn.execute(
            "CREATE TEMP TRIGGER fail_file_capture BEFORE INSERT ON captures "
            "WHEN NEW.coverage_mode = 'metadata_only' "
            "BEGIN SELECT RAISE(ABORT, 'file insert fail'); END"
        )
        r_file = submit_web("https://files.example.com/doc.pdf")
        queue.transition(r_file.job_id, JobState.PROBING)
        file_out = web_pipeline._register_file_only_capture(
            conn,
            queue,
            r_file.job_id,
            resource_id=r_file.resource_id,
            library_root=tmp_path,
            submitted_url="https://files.example.com/doc.pdf",
            fetch_url="https://files.example.com/doc.pdf",
            resolved_page_url_fallback=None,
            file_headers=FileHeaders(
                200,
                "https://files.example.com/doc.pdf",
                {"content-type": "application/pdf"},
                "head",
            ),
            permissions_json='{"asr":false,"vision":false,"cloud_processing":false}',
        )
        assert file_out.state is JobState.RETRYABLE_FAILURE
        assert lock_events == ["enter", "rollback", "exit"]

    def test_post_commit_journal_unlink_oserror_keeps_completed(
        self, db, policy_obj, tmp_path, load_fixture, submit_web, monkeypatch
    ):
        """Post-commit pending_file unlink OSError must not misreport a committed capture."""
        from pathlib import Path

        from siftark.service import capture_journal as cj_mod

        orig_unlink = Path.unlink
        pending_dir = (tmp_path / cj_mod.ARTICLE_PUBLISH_PENDING_DIR).resolve()
        blocked = [0]

        def failing_unlink(self, missing_ok=False):
            if self.parent.resolve() == pending_dir and self.suffix == ".json":
                blocked[0] += 1
                raise OSError("EPERM removing journal")
            return orig_unlink(self, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", failing_unlink)
        result = submit_web()
        outcome = run_capture(
            db, policy_obj, tmp_path, make_transport(load_fixture("article.html")), result=result
        )
        assert blocked[0] == 1
        assert outcome.state is JobState.COMPLETED
        assert _count(db[0], "captures") == 1


class TestImageDegradation:
    def test_all_images_failed_still_completed_with_missing(
        self, db, policy_obj, tmp_path, load_fixture, submit_web
    ):
        """图片全失败但正文在：仍 full_text + complete=0 + missing 记录。"""
        result = submit_web()
        broken_images = {url: (403, b"no", "text/html") for url in GOOD_IMAGES}
        outcome = run_capture(
            db, policy_obj, tmp_path,
            make_transport(load_fixture("article.html"), images=broken_images),
            result=result,
        )
        assert outcome.state is JobState.COMPLETED
        assert outcome.coverage_mode == "full_text"

        rid, cid = result.resource_id, outcome.capture_id
        manifest = json.loads(
            (tmp_path / "objects" / rid / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest["coverage"]["mode"] == "full_text"
        assert manifest["coverage"]["complete"] is False
        assert manifest["coverage"]["missing"] == ["image_1:http_error", "image_2:http_error"]
        # 正文里保留原 URL（不静默吞失败）
        source_text = (
            tmp_path / "objects" / rid / "captures" / cid / "source-text.md"
        ).read_text(encoding="utf-8")
        assert IMG1_URL in source_text and IMG2_URL in source_text
        cap = db[0].execute("SELECT * FROM captures WHERE capture_id=?", (cid,)).fetchone()
        assert cap["coverage_complete"] == 0
        assert json.loads(cap["missing"]) == ["image_1:http_error", "image_2:http_error"]
        # 只有 source_html + source_text 两个 artifact
        assert _count(db[0], "artifacts") == 2


class TestRoutingGuards:
    def test_non_web_platform_rejected_before_any_transition(self, db, policy_obj, tmp_path):
        conn, queue = db
        identity = UrlIdentity(
            submitted_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            resolved_page_url=None,
            identity=CanonicalIdentity("youtube", "dQw4w9WgXcQ", None),
        )
        result = queue.submit(identity)
        with pytest.raises(ValueError, match="web adapter"):
            capture_web_page(
                conn, queue, result.job_id, library_root=tmp_path, policy=policy_obj
            )
        assert queue.get(result.job_id).state is JobState.QUEUED  # 状态未被污染

    def test_non_queued_job_rejected(self, db, policy_obj, tmp_path, load_fixture, submit_web):
        result = submit_web()
        run_capture(  # 落 retryable_failure
            db, policy_obj, tmp_path,
            make_transport(load_fixture("captcha.html")), result=result,
        )
        with pytest.raises(IllegalTransition):
            run_capture(
                db, policy_obj, tmp_path, make_transport(load_fixture("article.html")),
                result=result,
            )

    def test_unknown_job(self, db, policy_obj, tmp_path):
        conn, queue = db
        with pytest.raises(JobNotFound):
            capture_web_page(
                conn, queue, "no-such-job", library_root=tmp_path, policy=policy_obj
            )
