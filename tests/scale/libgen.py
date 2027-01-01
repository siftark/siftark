"""R03-T23 规模代表库构造器（固定随机种子，全离线，零网络零真实库根）。

设计（任务简报第 1 条）：

- ``build_scale_library(root, n)``：seed=20261006 的确定性构造器，在
  tmp 假库根生成 ``n`` 资源的代表库。内容混入计划要求的全部形态：

  - **长文**：每 50 个资源 1 篇 560 段（500+ 段）长文；
  - **中文两字词**：固定词表（索引/检索/并发/…）散布段落与标题——
    trigram FTS 对两字词静默 0 命中、引擎程序化降级 LIKE 的规模面；
  - **代码块**：kind=code_block + meta.language；
  - **表格**：kind=table_row + meta.headers（连续行同表）；
  - **笔记**（user_notes note/tag 两类）、**历史版本**（每 5 个资源
    1 个写两代差分——gen2 改 10% 段、删 2 段、增 2 段，经 write_blocks
    翻转派生集合）、**软移除 ~5%**（resource_user_state.removed_at）；
- documents 一律走 :func:`siftark.service.indexing.write_blocks`
  （任务简报指定「批量造 documents 的正道」）：结构块携带 kind/origin/
  section/meta，FTS 由 v2 触发器自动同步，派生集合 revision 语义与生产
  路径一致。**构造期批事务**（每 25 资源一 commit）控制建库耗时；
- 向量侧 ``populate_vectors``：fixture 直插 vec_docs（FakeEmbeddingProvider
  确定性向量，1024 维匹配表列）——是**造数捷径不是生产行为**；生产路径
  ``index_capture_vector`` 的逐 capture 孤儿清理成本在 measure.py 单独
  抽样测量（2000 库逐 capture 全量清理不现实，如实分开记录）；
- ``LibraryStats`` 如实记录每档资源数/captures/documents/user_notes 行数
  与库字节规模（catalog + objects 实测，不编造）。

SQL 纪律：单行字面量 + ``?`` 绑定（Mimosa 闸门形态）；本模块只写
tmp 假库根，绝不触碰真实库/真实 ~/.secrets（tests/conftest.py 的
autouse 守卫另有一层）。
"""

from __future__ import annotations

import random
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import sqlite_vec

from siftark.catalog import connect as catalog_connect
from siftark.contracts import ContentBlock
from siftark.jobs import new_ulid
from siftark.search.embeddings import FakeEmbeddingProvider
from siftark.search.vecindex import open_vec
from siftark.service import LibraryConfig
from siftark.service.indexing import write_blocks
from siftark.service.library import init_library

__all__ = [
    "SEED",
    "TWO_CHAR_WORDS",
    "TAGS",
    "LibraryStats",
    "build_scale_library",
    "long_article_resource_index",
    "populate_vectors",
    "scale_token",
    "two_gen_resource_index",
]

#: 固定随机种子（任务简报指定；同种子同库内容）
SEED = 20261006

#: 两字词表（trigram MATCH 静默 0 命中 → LIKE 程序化降级的检验面）
TWO_CHAR_WORDS: tuple[str, ...] = (
    "索引",
    "检索",
    "并发",
    "快照",
    "导出",
    "专题",
    "向量",
    "备份",
    "租约",
    "游标",
    "分页",
    "队列",
)

#: 标签词表（user_notes kind='tag'）
TAGS: tuple[str, ...] = ("规模", "测量", "样例库", "性能", "回归")

_PLATFORMS: tuple[str, ...] = ("web", "bilibili", "youtube", "douyin")


def scale_token(i: int) -> str:
    """资源 i 的唯一可检 token（建库与断言共用同一口径）。"""
    return f"sc{i:05d}"


def long_article_resource_index(i: int) -> bool:
    """资源 i 是否长文（每 50 个 1 篇，含 560 段）。"""
    return i % 50 == 7


def two_gen_resource_index(i: int) -> bool:
    """资源 i 是否写两代差分（每 5 个 1 个）。"""
    return i % 5 == 3


@dataclass(frozen=True, slots=True)
class LibraryStats:
    """一档代表库的实测规模（如实记录，不编造）。"""

    size: int
    resources: int
    captures: int
    documents: int
    user_notes: int
    tags: int
    removed: int
    two_gen_resources: int
    long_articles: int
    derived_sets: int
    vec_rows: int
    catalog_bytes: int
    objects_bytes: int
    build_seconds: float
    vec_seconds: float = 0.0
    notes: tuple[str, ...] = field(default=())

    def as_dict(self) -> dict:
        return {
            "size": self.size,
            "resources": self.resources,
            "captures": self.captures,
            "documents": self.documents,
            "user_notes": self.user_notes,
            "tags": self.tags,
            "removed": self.removed,
            "two_gen_resources": self.two_gen_resources,
            "long_articles": self.long_articles,
            "derived_sets": self.derived_sets,
            "vec_rows": self.vec_rows,
            "catalog_bytes": self.catalog_bytes,
            "objects_bytes": self.objects_bytes,
            "build_seconds": round(self.build_seconds, 3),
            "vec_seconds": round(self.vec_seconds, 3),
        }


def _dir_size(root: Path) -> int:
    total = 0
    if not root.exists():
        return 0
    for item in root.rglob("*"):
        if item.is_file():
            total += item.stat().st_size
    return total


def _make_blocks(i: int, rng: random.Random, *, long_article: bool) -> list[ContentBlock]:
    """资源 i 的结构块序列（heading/段落/代码/表格/列表 + 章节路径）。"""
    token = scale_token(i)
    word = TWO_CHAR_WORDS[i % len(TWO_CHAR_WORDS)]
    blocks: list[ContentBlock] = [
        ContentBlock(
            text=f"规模样本第{i}篇：{word}实践记录 {token}",
            kind="heading",
            origin="source",
            section=(),
            anchor=f"h-{token}",
            ord=0,
        )
    ]
    ord_ = 1
    n_para = 560 if long_article else rng.randint(12, 40)
    for p in range(n_para):
        if p == n_para // 2:
            text = f"本篇唯一锚点段落 {token}：关于{word}的规模测量样本，段序 {p}。"
        else:
            other = TWO_CHAR_WORDS[(i + p) % len(TWO_CHAR_WORDS)]
            text = f"第{p}段：这是{other}主题的确定性生成正文，序号 {i}-{p}，种子 {SEED}。"
        section: tuple[str, ...] = ()
        if long_article:
            section = (f"章节{p // 40 + 1}",)
            if p % 40 == 0:
                blocks.append(
                    ContentBlock(
                        text=f"章节{p // 40 + 1}：{word}长文分章",
                        kind="heading",
                        origin="source",
                        section=section,
                        anchor=f"h-{token}-{p // 40 + 1}",
                        ord=ord_,
                    )
                )
                ord_ += 1
        blocks.append(
            ContentBlock(
                text=text,
                kind="paragraph",
                origin="source",
                section=section,
                anchor=f"p-{token}-{p}",
                ord=ord_,
            )
        )
        ord_ += 1
    blocks.append(
        ContentBlock(
            text=f"def scale_probe_{i}():\n    return '{token}'  # {word}探针\n",
            kind="code_block",
            origin="source",
            section=("附录",),
            anchor=f"code-{token}",
            ord=ord_,
            meta={"language": "python"},
        )
    )
    ord_ += 1
    for r in range(3):
        blocks.append(
            ContentBlock(
                text=f"指标{r}=数值{i * 10 + r} | 基准={word} | 批次={scale_token(i)}",
                kind="table_row",
                origin="source",
                section=("数据表",),
                anchor=f"row-{token}-{r}",
                ord=ord_,
                meta={"headers": ["指标", "数值", "基准", "批次"]},
            )
        )
        ord_ += 1
    for li in range(2):
        blocks.append(
            ContentBlock(
                text=f"列表项{li}：{TWO_CHAR_WORDS[(i + li) % len(TWO_CHAR_WORDS)]}核对点",
                kind="list_item",
                origin="source",
                section=("清单",),
                anchor=f"li-{token}-{li}",
                ord=ord_,
            )
        )
        ord_ += 1
    return blocks


def _mutate_generation(blocks: list[ContentBlock]) -> list[ContentBlock]:
    """gen1 → gen2 差分：改 ~10% 段落文本、删 2 段、尾部增 2 段（ord 重排）。"""
    mutated: list[ContentBlock] = []
    for idx, block in enumerate(blocks):
        if block.kind == "paragraph" and idx % 10 == 3:
            mutated.append(
                ContentBlock(
                    text=block.text + "（第二版修订）",
                    kind=block.kind,
                    origin=block.origin,
                    section=block.section,
                    anchor=block.anchor,
                    ord=block.ord,
                    meta=dict(block.meta),
                    start_ms=block.start_ms,
                    end_ms=block.end_ms,
                )
            )
        else:
            mutated.append(block)
    # 删除两个正文段（取中段附近，避免动 heading/首段锚点）
    drop = {len(mutated) // 3, len(mutated) // 2}
    mutated = [b for idx, b in enumerate(mutated) if idx not in drop]
    # 尾部新增两段 + 重排 ord（0 基连续，write_blocks 不重排）
    mutated.append(
        ContentBlock(
            text="第二版补充说明：本段为重抓后新增内容，验证派生集合翻转运维路径。",
            kind="paragraph",
            origin="source",
            section=(),
            anchor="p-gen2-extra-1",
            ord=0,
        )
    )
    mutated.append(
        ContentBlock(
            text="第二版补充说明二：历史版本差分样本尾段。",
            kind="paragraph",
            origin="source",
            section=(),
            anchor="p-gen2-extra-2",
            ord=0,
        )
    )
    return [
        ContentBlock(
            text=b.text,
            kind=b.kind,
            origin=b.origin,
            section=b.section,
            anchor=b.anchor,
            ord=idx,
            meta=dict(b.meta),
            start_ms=b.start_ms,
            end_ms=b.end_ms,
        )
        for idx, b in enumerate(mutated)
    ]


def _insert_resource(
    conn: sqlite3.Connection,
    i: int,
    rng: random.Random,
    *,
    build_notes: bool,
) -> list[tuple[str, str]]:
    """写一个资源（资源行 + capture 行 + 块 + 笔记/标签/软移除），返回
    (capture_id, gen) 列表。调用方管事务边界。"""
    resource_id = new_ulid()
    platform = _PLATFORMS[i % len(_PLATFORMS)]
    content_type = "video" if i % 7 == 2 else "article"
    word = TWO_CHAR_WORDS[i % len(TWO_CHAR_WORDS)]
    title = f"{word}样本{i}·{scale_token(i)}"
    conn.execute(
        "INSERT INTO resources (resource_id, platform, native_id, part_id, content_type, title, author, save_intent) VALUES (?, ?, ?, NULL, ?, ?, ?, ?)",  # noqa: E501
        (
            resource_id,
            platform,
            f"https://scale.example.com/{scale_token(i)}",
            content_type,
            title,
            f"作者{rng.randint(1000, 9999)}",
            "report" if i % 11 == 5 else None,
        ),
    )
    captures: list[tuple[str, str]] = []
    long_article = long_article_resource_index(i)
    n_gens = 2 if two_gen_resource_index(i) else 1
    gen1_blocks = _make_blocks(i, rng, long_article=long_article)
    for gen in range(1, n_gens + 1):
        capture_id = new_ulid()
        conn.execute(
            "INSERT INTO captures (capture_id, resource_id, submitted_url, resolved_page_url, captured_at, access_state, adapter, adapter_revision, coverage_mode, coverage_complete, missing, published_at, dir) VALUES (?, ?, ?, NULL, ?, 'public', 'backfill', 'r03-t23', 'full_text', 1, '[]', NULL, 'articles/fake.md')",  # noqa: E501
            (
                capture_id,
                resource_id,
                f"https://scale.example.com/{scale_token(i)}",
                f"2026-10-06T00:{(i % 60):02d}:{(gen * 7 % 60):02d}.{i % 1000:03d}Z",
            ),
        )
        blocks = gen1_blocks if gen == 1 else _mutate_generation(gen1_blocks)
        write_blocks(conn, capture_id, blocks, basis=f"scale-fixture-gen{gen}")
        captures.append((capture_id, f"gen{gen}"))
    if build_notes:
        if i % 5 == 0:
            conn.execute(
                "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) VALUES (?, ?, 'note', ?, 'user', 'active')",  # noqa: E501
                (new_ulid(), resource_id, f"{word}笔记：{scale_token(i)} 的规模测量备注。"),
            )
        if i % 3 == 0:
            for tag in (TAGS[i % len(TAGS)],):
                conn.execute(
                    "INSERT INTO user_notes (note_id, resource_id, kind, body, author, status) VALUES (?, ?, 'tag', ?, 'user', 'active')",  # noqa: E501
                    (new_ulid(), resource_id, tag),
                )
    if i % 20 == 11:  # ~5% 软移除
        conn.execute(
            "INSERT INTO resource_user_state (resource_id, read_status, removed_at) VALUES (?, 'read', '2026-10-06T01:00:00.000Z')",  # noqa: E501
            (resource_id,),
        )
    return captures


def build_scale_library(root: Path, size: int, *, seed: int = SEED) -> LibraryStats:
    """构造 size 资源的代表库（确定性；root 必须是空/新 tmp 目录）。"""
    rng = random.Random(seed)
    started = time.perf_counter()
    cfg = LibraryConfig(library_root=root)
    init_library(cfg)
    conn = catalog_connect(cfg.catalog_path)
    batch = 25
    try:
        conn.execute("BEGIN")
        for i in range(size):
            try:
                _insert_resource(conn, i, rng, build_notes=True)
            except BaseException:
                conn.rollback()
                raise
            if (i + 1) % batch == 0:
                conn.commit()
                conn.execute("BEGIN")
        if conn.in_transaction:
            conn.commit()
        counts = _count_stats(conn, size)
    finally:
        conn.close()
    build_seconds = time.perf_counter() - started
    return LibraryStats(
        size=size,
        **counts,
        catalog_bytes=cfg.catalog_path.stat().st_size,
        objects_bytes=_dir_size(root / "objects"),
        build_seconds=build_seconds,
    )


def _count_stats(conn: sqlite3.Connection, size: int) -> dict:
    """如实统计行数（单行字面 SQL）。"""
    captures = int(conn.execute("SELECT COUNT(*) AS n FROM captures").fetchone()["n"])
    documents = int(conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"])
    user_notes = int(
        conn.execute("SELECT COUNT(*) AS n FROM user_notes WHERE kind='note'").fetchone()["n"]
    )
    tags = int(
        conn.execute("SELECT COUNT(*) AS n FROM user_notes WHERE kind='tag'").fetchone()["n"]
    )
    removed = int(
        conn.execute(
            "SELECT COUNT(*) AS n FROM resource_user_state WHERE removed_at IS NOT NULL"
        ).fetchone()["n"]
    )
    derived_sets = int(
        conn.execute("SELECT COUNT(*) AS n FROM derived_sets").fetchone()["n"]
    )
    two_gen = sum(1 for i in range(size) if two_gen_resource_index(i))
    long_articles = sum(1 for i in range(size) if long_article_resource_index(i))
    return {
        "resources": size,
        "captures": captures,
        "documents": documents,
        "user_notes": user_notes,
        "tags": tags,
        "removed": removed,
        "two_gen_resources": two_gen,
        "long_articles": long_articles,
        "derived_sets": derived_sets,
        "vec_rows": 0,
    }


def populate_vectors(root: Path, *, batch_docs: int = 200) -> int:
    """fixture 造数捷径：当前集合 documents → vec_docs（确定性假向量）。

    与生产 ``index_capture_vector`` 的差别（如实声明）：不走逐 capture 的
    孤儿/历史清理（生产路径的成本在 measure.py 抽样测量），一次性全库
    直插。返回写入向量行数。
    """
    started = time.perf_counter()
    cfg = LibraryConfig(library_root=root)
    conn = catalog_connect(cfg.catalog_path)
    provider = FakeEmbeddingProvider(dim=1024)
    written = 0
    try:
        open_vec(conn)
        sql_ids = "SELECT doc_id, text FROM documents WHERE documents.derivation_id IS NULL OR documents.derivation_id IN (SELECT derivation_id FROM derived_sets WHERE kind='extraction' AND is_current=1) ORDER BY doc_id"  # noqa: E501
        sql_del = "DELETE FROM vec_docs WHERE doc_id = ?"
        sql_ins = "INSERT INTO vec_docs (doc_id, embedding) VALUES (?, ?)"
        rows = conn.execute(sql_ids).fetchall()
        conn.execute("BEGIN")
        try:
            for start in range(0, len(rows), batch_docs):
                chunk = rows[start : start + batch_docs]
                vectors = provider.embed_texts([r["text"] for r in chunk])
                for row, vector in zip(chunk, vectors, strict=True):
                    conn.execute(sql_del, (row["doc_id"],))
                    conn.execute(
                        sql_ins, (row["doc_id"], sqlite_vec.serialize_float32(vector))
                    )
                    written += 1
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    _VEC_TIMINGS[str(root)] = time.perf_counter() - started
    return written


#: populate_vectors 的耗时记录（populate 后由调用方并入库统计）
_VEC_TIMINGS: dict[str, float] = {}
