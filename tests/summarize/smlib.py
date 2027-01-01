"""tests/summarize 共用基建（模块名唯一，避免 conftest 名字冲突）。

全离线：零网络、零真实 LLM、零真实库根（library_root 一律 tmp_path 下）。
播种形态对齐深读后（P2-A3 run_deep_read 收口）的资源：capture +
local_transcript/full_text 覆盖度 + documents 逐段 span + completed job。

R02-T09 起：seed 命名空间带 ``doc_ids``（结构化输出夹具需要真实
doc_id）；新增文章资源播种（无时间码段落）与结构化输出构造器。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace

from siftark.catalog import init_db
from siftark.jobs import JobQueue, JobState
from siftark.jobs.ulid import new_ulid
from siftark.objects.writer import CaptureWriter
from siftark.policy.default import DEFAULT_POLICY_DICT
from siftark.policy.engine import Policy, PolicyEngine
from siftark.summarize.llm import LlmCaps

#: 测试 key 值：断言它「只出现在请求头」、绝不进异常/返回/打印的哨兵
TEST_KEY = "test-llm-key-MUST-NOT-LEAK"

ASR_ENDPOINT = "http://127.0.0.1:8000/v1/audio/transcriptions"
CHAT_ENDPOINT = "http://127.0.0.1:8000/v1/chat/completions"
MODELS_URL = "http://127.0.0.1:8000/v1/models"
ALLOWLIST = ("http://127.0.0.1:8000",)

#: 播种 span（时间戳含边界重叠口径；数字 2.5/2.25/3 供比对）
SPANS: tuple[tuple[int, int, str], ...] = (
    (0, 60_000, "上半年我们讨论了货币政策的三个工具，利率从 2.5% 降到 2.25%。"),
    (60_000, 120_000, "下半场话题转到财政赤字，规模达到 3 万亿。"),
    (120_000, 180_000, "最后用五分钟总结今天的核心结论。"),
)

#: 文章段落（无时间码；日期/版本号供比对）
ARTICLE_PARAGRAPHS: tuple[str, ...] = (
    "本教程发布于 2026 年 5 月 21 日，面向初学者与运维人员。",
    "组件版本清单：SQLite FTS5 取 release 分支；Caddy v2.11.3；两套配置互不依赖。",
    "部署完成后即可访问面板并创建首个用户。",
)

#: 旧格式自由文本摘要（v4 管道产物形态；v5 下不可解析 → 作废路径用）
VALID_SUMMARY = """\
## 一句话摘要
本期讨论货币政策工具与财政赤字。

## 关键要点
- 利率工具调整 [[00:10]]
  > 利率从 2.5% 降到 2.25%
- 财政赤字规模 [[01:10]]

## 时间定位
- 货币政策 [[00:00]] 至 [[01:00]]
- 财政与总结 [[01:00]] 至 [[02:00]]

## 覆盖程度
覆盖全部三个转写段。
"""

#: 带非法引用的假摘要（时间码超范围 + 编造引文块 → Q05 作废）
FABRICATED_SUMMARY = """\
## 一句话摘要
讨论了根本不存在的量子货币理论。

## 关键要点
- 外部专家观点 [[88:00]]
  > 这段话在任何转写段里都不存在，纯属编造
"""


def make_policy(
    *,
    endpoint: str = ASR_ENDPOINT,
    allowlist: tuple[str, ...] = ALLOWLIST,
    key_ref: str | None = None,
    llm: dict | None = None,
    cloud_processing: bool = False,
) -> Policy:
    """离线假 Policy（默认 policy 深拷贝改写；key_ref 缺省指真实不存在的路径）。

    llm：传 dict 即写入 policy.llm 块（云端 DeepSeek 路径）；缺省不写。
    cloud_processing：permissions_default 覆写（云端授权用例）。
    """
    doc = copy.deepcopy(DEFAULT_POLICY_DICT)
    doc["asr"]["endpoint"] = endpoint
    doc["network"]["local_service_allowlist"] = list(allowlist)
    doc["permissions_default"]["cloud_processing"] = cloud_processing
    if key_ref is not None:
        doc["asr"]["key_ref"] = key_ref
    if llm is not None:
        doc["llm"] = copy.deepcopy(llm)
    return Policy.from_dict(doc)


#: 云端 DeepSeek 测试配置（base_url 指公网域名；key_ref 由用例指到假 secrets）
DEEPSEEK_LLM_BLOCK = {
    "provider": "deepseek",
    "base_url": "https://api.deepseek.com/v1",
    "model": "deepseek-flash",
    "key_ref": "~/.secrets/deepseek_api_key",
}


class FakeLlmProvider:
    """离线假 LLM：脚本化按序返回；多余调用即 AssertionError；调用留档。

    responses 为空列表 = 「缓存命中下不应有任何调用」的哨兵用法。

    R03-T10 语义复核感知：system 提示为 ``SYSTEM_SEMANTIC_REVIEW`` 时不
    消耗脚本化 responses，直接按「脚本化放行（faithful=yes）」应答——
    既有两段链用例（responses 只编提取+整合）无需逐个补复核应答；要脚本
    化复核判定（no/不可解析）的用例注入 ``review_responses``（按序消费，
    优先于默认放行）。复核调用留档进 ``review_calls``（断言零云调用/
    复核触发时机用）。
    """

    provider_name = "fake"

    def __init__(
        self,
        responses: list[str],
        *,
        model_id: str | None = "fake-llm-1",
        review_responses: list[str] | None = None,
    ) -> None:
        self.model_id = model_id
        self.responses = list(responses)
        self.review_responses = list(review_responses) if review_responses else []
        self.calls: list[tuple[str, str]] = []
        self.review_calls: list[str] = []

    def _review_answer(self, user: str) -> str | None:
        """复核调用的脚本化应答（None=无脚本，交给 responses 流程报错）。"""
        if self.review_responses:
            return self.review_responses.pop(0)
        import json as _json

        from siftark.summarize.evidence import semantic_review_keys

        items = [
            {"key": key, "faithful": "yes", "reason": "脚本化放行"}
            for key in semantic_review_keys(user)
        ]
        return _json.dumps({"items": items}, ensure_ascii=False)

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        from siftark.summarize.evidence import SYSTEM_SEMANTIC_REVIEW

        if system == SYSTEM_SEMANTIC_REVIEW:
            self.calls.append((system, user))
            self.review_calls.append(user)
            answer = self._review_answer(user)
            if answer is None:
                raise AssertionError("unexpected review call (no scripted answer)")
            return answer
        self.calls.append((system, user))
        if not self.responses:
            raise AssertionError("unexpected LLM call (responses exhausted)")
        return self.responses.pop(0)

    def caps(self) -> LlmCaps:
        return LlmCaps(
            provider_name=self.provider_name, endpoint="fake://local", model_id=self.model_id
        )


class LlmErrorProvider(FakeLlmProvider):
    """每次 complete 都抛脱敏 LlmError 的假 provider。"""

    def __init__(self, category: str, status: int | None = None) -> None:
        super().__init__([])
        from siftark.summarize.llm import LlmError

        self._exc = LlmError(category, status=status)

    def complete(self, system: str, user: str, *, timeout_s: float = 600) -> str:
        self.calls.append((system, user))
        raise self._exc


# ---------------------------------------------------------------------------
# 结构化输出构造器（doc_id 依赖播种库 → 由用例传真实 id）
# ---------------------------------------------------------------------------


def points_payload(
    one_line: str | None = None, points: Sequence[dict] | None = None
) -> str:
    """构造模型结构化输出 JSON 文本（带 ```json 围栏，贴近真实输出形态）。"""
    doc: dict = {"points": list(points) if points is not None else []}
    if one_line is not None:
        doc["one_line"] = one_line
    return "```json\n" + json.dumps(doc, ensure_ascii=False) + "\n```"


def valid_video_points(doc_ids: Sequence[str]) -> str:
    """对 SPANS 全部合法的结构化输出（数字/引文/绑定全过）。"""
    return points_payload(
        one_line="本期讨论货币政策工具与财政赤字。",
        points=[
            {
                "point": "利率从 2.5% 降到 2.25%。",
                "doc_id": doc_ids[0],
                "quote": "利率从 2.5% 降到 2.25%",
            },
            {
                "point": "财政赤字规模达到 3 万亿。",
                "doc_id": doc_ids[1],
                "quote": "规模达到 3 万亿",
            },
        ],
    )


def valid_article_points(doc_ids: Sequence[str]) -> str:
    """对 ARTICLE_PARAGRAPHS 全部合法的结构化输出（文章模板）。"""
    return points_payload(
        one_line="教程与组件版本清单。",
        points=[
            {
                "point": "教程发布于 2026-05-21。",
                "doc_id": doc_ids[0],
                "quote": "发布于 2026 年 5 月 21 日",
            },
            {
                "point": "Caddy 版本 v2.11.3。",
                "doc_id": doc_ids[1],
                "quote": "Caddy v2.11.3",
            },
        ],
    )


# ---------------------------------------------------------------------------
# 播种
# ---------------------------------------------------------------------------


def _seed_resource(
    tmp_path: Path,
    *,
    spans: Sequence,
    timed: bool,
    policy: Policy | None,
    job_completed: bool,
    capture_at: str = "2026-10-04T00:00:00Z",
) -> SimpleNamespace:
    """播种一个深读后资源（共用骨架）。

    timed=True：spans 为 (start_ms, end_ms, text)；timed=False：spans 为
    段落文本（ord 定位，无时间码）。返回命名空间含 doc_ids（R02-T09
    结构化输出夹具用）。
    """
    policy = policy or make_policy()
    library_root = tmp_path / "lib"
    library_root.mkdir(parents=True, exist_ok=True)
    conn = init_db(library_root / "catalog.sqlite")
    queue = JobQueue(conn, PolicyEngine(policy))

    resource_id = new_ulid()
    capture_id = new_ulid()

    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type) "
        "VALUES (?, ?, ?, NULL, ?)",
        (
            resource_id,
            "weixin_channels" if timed else "web",
            f"finder-share-{capture_id[:6]}",
            "video" if timed else "article",
        ),
    )

    coverage_mode = "local_transcript" if timed else "full_text"
    writer = CaptureWriter(library_root, resource_id, capture_id)
    writer.write_manifest(
        {
            "schema_version": 1,
            "resource_id": resource_id,
            "capture_id": capture_id,
            "submitted_url": f"https://example.com/{capture_id}",
            "resolved_page_url": None,
            "canonical_identity": {
                "platform": "weixin_channels" if timed else "web",
                "native_id": f"finder-share-{capture_id[:6]}",
                "part_id": None,
            },
            "content_type": "video" if timed else "article",
            "access_state": "client_required" if timed else "public",
            "captured_at": capture_at,
            "published_at": None,
            "provenance": {
                "adapter": "manual_import",
                "adapter_revision": "manual",
                "method": "file_import",
            },
            "coverage": {"mode": coverage_mode, "complete": True, "missing": []},
            "permissions": {"asr": True, "vision": False, "cloud_processing": False},
            "artifacts": [],
            "relations": [],
        }
    )
    writer.finish()

    conn.execute(
        "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, "
        "captured_at, access_state, adapter, adapter_revision, coverage_mode, "
        "coverage_complete, missing, published_at, dir) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            capture_id,
            resource_id,
            f"https://example.com/{capture_id}",
            None,
            capture_at,
            "client_required" if timed else "public",
            "manual_import",
            "manual",
            coverage_mode,
            1,
            "[]",
            None,
            f"objects/{resource_id}/captures/{capture_id}",
        ),
    )
    doc_ids: list[str] = []
    for order, item in enumerate(spans):
        doc_id = new_ulid()
        doc_ids.append(doc_id)
        if timed:
            start_ms, end_ms, text = item
        else:
            start_ms, end_ms, text = None, None, item
        conn.execute(
            "INSERT INTO documents (doc_id, capture_id, ord, start_ms, end_ms, text) "
            "VALUES (?,?,?,?,?,?)",
            (doc_id, capture_id, order, start_ms, end_ms, text),
        )
    conn.commit()

    job_id = queue.new_job(resource_id)
    queue.transition(job_id, JobState.PROBING)
    queue.transition(job_id, JobState.METADATA_SAVED)
    queue.transition(job_id, JobState.CONTENT_SAVED)
    if job_completed:
        queue.transition(job_id, JobState.COMPLETED)

    return SimpleNamespace(
        conn=conn,
        queue=queue,
        policy=policy,
        library_root=library_root,
        resource_id=resource_id,
        capture_id=capture_id,
        job_id=job_id,
        doc_ids=doc_ids,
        capture_dir=library_root / "objects" / resource_id / "captures" / capture_id,
    )


def seed_transcript_resource(
    tmp_path: Path,
    *,
    spans: tuple[tuple[int, int, str], ...] = SPANS,
    policy: Policy | None = None,
    job_completed: bool = True,
) -> SimpleNamespace:
    """播种一个深读后视频资源：capture + documents span + completed job。"""
    return _seed_resource(
        tmp_path,
        spans=spans,
        timed=True,
        policy=policy,
        job_completed=job_completed,
    )


def seed_article_resource(
    tmp_path: Path,
    *,
    paragraphs: tuple[str, ...] = ARTICLE_PARAGRAPHS,
    policy: Policy | None = None,
    job_completed: bool = True,
) -> SimpleNamespace:
    """播种一个深读后文章资源（无时间码段落，ord 定位）。"""
    return _seed_resource(
        tmp_path,
        spans=paragraphs,
        timed=False,
        policy=policy,
        job_completed=job_completed,
    )
