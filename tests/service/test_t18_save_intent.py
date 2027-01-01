"""R03-T18：保存意图（save_intent 四值封闭集）服务层全链。

覆盖契约 §2.3：默认推断（普通 URL→page、文件直链→file_register）、
显式选择存储为准（report/site_entry 落库）、用户可改（set_save_intent）、
读侧统一推断出口（effective_save_intent）、GOAT 型入口/报告双收藏不重复
制造相同原件（同身份=同资源，意图与快照版本分离）。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from siftark.contracts import SaveIntent, effective_save_intent
from siftark.service import ClipService, LibraryConfig

_ARTICLE_HTML = (
    "<html><head><title>意图页</title></head><body><article><h1>标题甲</h1>"
    "<p>正文第一段意图锚点乙丙。</p>"
    + "<p>正文填充段：保存意图测试用正文，重复以满足可读性阈值。</p>" * 45
    + "</article></body></html>"
)

#: 最小 zip 本体（合法 local file header 魔数即可满足登记路径——
#: 文件闸门只看分类与响应头，不解压内容）
_ZIP_BYTES = b"PK\x03\x04" + b"\x00" * 60


def _handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.endswith(".zip"):
        return httpx.Response(
            200,
            content=_ZIP_BYTES,
            headers={"content-type": "application/zip"},
        )
    return httpx.Response(
        200, text=_ARTICLE_HTML, headers={"content-type": "text/html; charset=utf-8"}
    )


@pytest.fixture
def service(tmp_path: Path) -> ClipService:
    return ClipService(
        LibraryConfig(tmp_path / "t18"), transport=httpx.MockTransport(_handler)
    )


def _intent_of(svc: ClipService, rid: str) -> str | None:
    with svc.catalog_connection() as conn:
        row = conn.execute(
            "SELECT save_intent FROM resources WHERE resource_id=?", (rid,)
        ).fetchone()
    return row["save_intent"] if row is not None else None


# --------------------------------------------------------------- 读侧推断


@pytest.mark.parametrize(
    ("stored", "content_type", "expected"),
    [
        (None, "article", "page"),
        (None, "video", "page"),
        (None, "site", "site_entry"),
        (None, "file", "file_register"),
        (None, None, "page"),
        ("report", "article", "report"),  # 显式值原样返回（用户选择为准）
        ("page", "file", "page"),  # 显式 page 不被类型推断覆盖
    ],
)
def test_effective_save_intent_inference(stored, content_type, expected):
    assert effective_save_intent(stored, content_type) == expected
    if stored is not None:
        SaveIntent.value_of(stored)  # 存储值必须在封闭集（写入侧已校验）


# ------------------------------------------------------------ 写路径落库


def test_capture_default_leaves_null_and_report_is_stored(service):
    """普通收藏不落显式意图（读侧推断 page）；report 显式落库。"""
    r1 = service.capture_url("https://93.184.216.34/plain")
    assert _intent_of(service, r1.resource_id) is None
    r2 = service.capture_url(
        "https://93.184.216.34/report-page", requested_level="report"
    )
    assert _intent_of(service, r2.resource_id) == "report"


def test_report_resubmit_does_not_overwrite_explicit_choice(service):
    """重复提交（duplicate）不覆盖既有显式意图；自动提交也不覆盖。"""
    r = service.capture_url(
        "https://93.184.216.34/report-page", requested_level="report"
    )
    assert _intent_of(service, r.resource_id) == "report"  # 首提或既有均落 report
    # 之后同 URL 普通提交（自动路径）→ 显式 report 不被覆盖
    service.capture_url("https://93.184.216.34/report-page")
    assert _intent_of(service, r.resource_id) == "report"


def test_file_link_registers_file_register_intent(service):
    """文件直链：content_type=file + save_intent=file_register（铁律 2 只登记）。"""
    result = service.capture_url("https://93.184.216.34/pack/data.zip")
    with service.catalog_connection() as conn:
        row = conn.execute(
            "SELECT content_type, save_intent FROM resources WHERE resource_id=?",
            (result.resource_id,),
        ).fetchone()
    assert row["content_type"] == "file"
    assert row["save_intent"] == "file_register"
    assert effective_save_intent(row["save_intent"], row["content_type"]) == "file_register"


def test_save_site_writes_site_entry_and_latest_choice_wins(service):
    """网站入口：新建落 site_entry；再存入口 reused 且幂等；显式动作间
    **最新选择为准**（report 资源再走入口登记 → site_entry）。"""
    saved = service.save_site("https://93.184.216.34/plain", note="入口备注")
    assert saved.reused is False
    assert _intent_of(service, saved.resource_id) == "site_entry"
    # 同 URL 再存入口：reused 且意图保持
    again = service.save_site("https://93.184.216.34/plain")
    assert again.reused is True
    assert _intent_of(service, again.resource_id) == "site_entry"
    # 显式 report 资源再走入口登记 → 最新显式动作（入口）获胜
    r = service.capture_url(
        "https://93.184.216.34/report-page", requested_level="report"
    )
    mixed = service.save_site("https://93.184.216.34/report-page")
    assert mixed.reused is True
    assert _intent_of(service, r.resource_id) == "site_entry"


def test_goat_entry_then_report_same_resource_no_duplicate(service):
    """GOAT 双入口收藏：入口登记 → 显式改存时点报告 → refetch 出新快照，
    全程同一资源（不重复造原件）；意图与快照版本分离可辨。"""
    entry = service.save_site("https://93.184.216.34/goat/stats")
    # 同 URL 显式按报告提交：命中同一资源（幂等不建 capture），意图更新
    report = service.capture_url(
        "https://93.184.216.34/goat/stats", requested_level="report"
    )
    assert report.resource_id == entry.resource_id, "同身份必须命中同一资源"
    assert _intent_of(service, entry.resource_id) == "report"
    # 新快照=显式 refetch（capture_url 幂等不重抓；报告刷新语义即此）
    fetched = service.refetch(entry.resource_id)
    assert fetched.ok, f"refetch 应成功: {fetched.message}"
    with service.catalog_connection() as conn:
        n = conn.execute(
            "SELECT COUNT(*) FROM captures WHERE resource_id=?",
            (entry.resource_id,),
        ).fetchone()[0]
    assert n >= 2, "入口登记 capture + 报告快照 capture 各自保留"


# ------------------------------------------------------------- set/get API


def test_set_save_intent_user_choice_wins(service):
    r = service.capture_url("https://93.184.216.34/plain")
    assert service.set_save_intent(r.resource_id, "report") == "report"
    assert _intent_of(service, r.resource_id) == "report"
    assert service.set_save_intent(r.resource_id, "page") == "page"


def test_set_save_intent_validation(service):
    r = service.capture_url("https://93.184.216.34/plain")
    with pytest.raises(ValueError, match="封闭集"):
        service.set_save_intent(r.resource_id, "whole_site")
    with pytest.raises(LookupError):
        service.set_save_intent("01NOPE0000000000000000A", "page")
    assert _intent_of(service, r.resource_id) is None, "失败调用零副作用"
