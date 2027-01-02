"""统一图片展示准入（R14-T01，独立复核 C1/REV01）。

所有图片消费面（阅读 ``/api/assets``、详情页「本页图片」、卡片缩略图、
后续 banner 候选）共用本模块——一张图要么可证明属于 (rid, cid)，要么不伺服：

1. **登记分支**：``artifacts`` 行 ``capture_id = cid`` 且 ``path`` 与请求路径
   一致、``kind ∈ {image, screenshot}``（backfill 网页快照 kind=screenshot，
   是合法已保存图片，按同 capture 行核对后伺服——不能因类别名误拒）。
   SVG 走本分支且仅以 attachment 伺服（渲染层不内联的既有策略不变）。
2. **legacy 引用分支**：路径未登记（backfill 旧库根 ``assets/<slug>/…`` 形态），
   仅当**该 capture 已登记的 source_text 原件**中有对该图的明确 markdown
   引用时准入：引用相对 source_text 自身目录解析（``articles/a.md`` 引用
   ``../assets/a/x.webp`` → 库根 ``assets/a/x.webp``），解析结果必须落在
   允许的库内子树——库根 ``assets/`` 下，或 ``objects/<rid>/captures/<本cid>/
   assets/`` 下（现代 capture 子树；引用**另一个**现代 capture 的路径仍拒）。

两分支的路径识别都收敛到库内已验证的绝对位置（登记行按 ``resolve_artifact_path``
双语义解析；引用分支按 source_text 所在目录解析并限许可子树，``../`` 原始
引用串也接受——逐字匹配已登记 source_text 的引用）。拒绝任意库根路径、
同资源跨 capture、跨资源、穿越/软链、外链——这些不是"可显示的已收藏图片"。

不迁移、不搬移、不改动任何原件字节。全部 SQL 为参数化占位符查询。
"""

from __future__ import annotations

import json
import os.path
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from siftark.objects.layout import UnsafePathError, reject_symlinked_ancestors
from siftark.objects.reader import read_limited
from siftark.service.capture_select import resolve_artifact_path

__all__ = [
    "DISPLAY_IMAGE_SUFFIXES",
    "AdmittedImage",
    "ImageAdmissionError",
    "admit_displayable_image",
    "batch_capture_display_images",
    "capture_display_images",
]

#: 可内联显示的后缀（与阅读端点 MIME 白名单一致；.svg 仅登记分支可伺服，
#: 端点以 attachment 返回——由调用方决定，本函数放行并标注 svg=True）
DISPLAY_IMAGE_SUFFIXES: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
_SERVABLE_SUFFIXES: frozenset[str] = DISPLAY_IMAGE_SUFFIXES | {".svg"}

_REGISTERED_KINDS: tuple[str, ...] = ("image", "screenshot", "video_cover")

#: markdown 图片引用 ``![alt](target)``——target 不含空白/括号（与 reader
#: 的 _MD_IMAGE_RE 同族口径，独立实现避免私有导入）
_MD_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\(\s*(<[^>]+>|[^)\s]+)")

#: source_text 单文件读取上限（**字节**，REV04：有限读取边界；引用提取只需
#: 正文开头，超限原文不整读——截断处半个多字节字符由 errors="replace" 替换）
_SOURCE_TEXT_READ_CAP = 2 * 1024 * 1024


class ImageAdmissionError(Exception):
    """准入失败；str(exc) 为脱敏类别。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class AdmittedImage:
    """一张通过准入的图片。"""

    #: 登记相对路径（请求原样；端点按双语义解析）
    rel_path: str
    #: 解析后的库内绝对路径（已过防穿越/软链）
    abs_path: Path
    #: "registered"（登记行）| "source_text_ref"（legacy 原件引用）
    source: str
    kind: str
    is_svg: bool


def admit_displayable_image(
    conn: sqlite3.Connection,
    library_root: str | Path,
    resource_id: str,
    capture_id: str,
    rel_path: str,
) -> AdmittedImage:
    """判定 rel_path 是否可作为 (resource_id, capture_id) 的图片伺服。

    请求路径按两种坐标之一识别（任一命中即准入，abs 取原件真实位置）：

    1. 库根/对象坐标：``resolve_artifact_path`` 双语义解析（``captures/``
       前缀相对 objects/<rid>/，其余相对库根——backfill 原文里 ``../assets/
       …`` 形态在这种坐标下必然越界，属正常，由坐标 2 兜住）；
    2. 原件目录坐标：rel_path 与该 capture 已登记 source_text 中的图片引用
       **逐字相同**，按该原件所在目录解析。

    两坐标的结果都必须落在许可集合内（登记行解析位置，或 source_text
    引用解析位置——后者已限许可子树）。

    :raises ImageAdmissionError: 脱敏类别（unsafe_path/unknown_capture/
        not_admitted/unsupported_type）——调用方映射 404/403/415，绝不包装成功。
    """
    belongs_sql = "SELECT 1 FROM captures WHERE capture_id = ? AND resource_id = ?"
    belongs = conn.execute(belongs_sql, (capture_id, resource_id)).fetchone()
    if belongs is None:
        raise ImageAdmissionError("unknown_capture")

    suffix = Path(rel_path).suffix.lower()
    if not suffix:
        # 无扩展名（典型为穿越探测）按"无可伺服图片"404，与旧端点可观测行为一致
        raise ImageAdmissionError("not_admitted: no image suffix")
    if suffix not in _SERVABLE_SUFFIXES:
        raise ImageAdmissionError(f"unsupported_type: {suffix or 'none'}")

    root = Path(library_root).resolve()
    try:
        requested_abs = resolve_artifact_path(root, resource_id, rel_path)
    except ValueError:
        requested_abs = None  # ../ 形态等：库根坐标不可解析，只能靠原件坐标

    # 登记分支：capture 绑定 + path 精确一致 + R2-01 同套归属/软链纪律
    registered_sql = "SELECT kind FROM artifacts WHERE capture_id = ? AND path = ? ORDER BY created_at, artifact_id LIMIT 1"  # noqa: E501
    row = conn.execute(registered_sql, (capture_id, rel_path)).fetchone()
    if row is not None:
        if row["kind"] not in _REGISTERED_KINDS:
            raise ImageAdmissionError(f"not_admitted: kind={row['kind']}")
        # R2-01：登记行只证明"该 capture 声明过这张图"，磁盘位置仍须过
        # 完整归属/软链纪律（读取图片字节之前）——此前只复用
        # resolve_artifact_path，登记路径的文件被软链替换为同资源另一
        # capture 的图片时 resolve 仍落在 resource 根内，即被放行读取。
        lexical = _registered_lexical_path(root, resource_id, capture_id, rel_path)
        if lexical is None:  # 词法越界/绝对路径/归他人 capture 的 captures/ 前缀
            raise ImageAdmissionError("unsafe_path: registered path unresolved")
        try:
            reject_symlinked_ancestors(root, lexical)
        except UnsafePathError:
            # 登记文件自身或其任一组件是软链：读取前拒绝（跨 capture/跨
            # 资源重定向、库外目标一视同仁）
            raise ImageAdmissionError(
                "unsafe_path: symlink component on registered image path"
            ) from None
        return AdmittedImage(rel_path, lexical, "registered", row["kind"], suffix == ".svg")

    # legacy 引用分支：同 capture 已登记 source_text 中的明确图片引用
    for ref, candidate in _source_ref_entries(conn, root, resource_id, capture_id):
        if ref == rel_path or (requested_abs is not None and requested_abs == candidate):
            return AdmittedImage(
                rel_path, candidate, "source_text_ref", "source_ref", suffix == ".svg"
            )

    if requested_abs is None:
        raise ImageAdmissionError("unsafe_path: path unresolvable from library root")
    if requested_abs == root:
        raise ImageAdmissionError("unsafe_path: library root itself")
    raise ImageAdmissionError("not_admitted: no registered artifact or source_text reference")


def _registered_lexical_path(
    root: Path, resource_id: str, capture_id: str, rel_path: str
) -> Path | None:
    """登记路径 → **词法**绝对路径（normpath，不跟随软链）；不可归属 → None。

    R2-01：与 :func:`resolve_artifact_path` 同一双语义（``captures/`` 前缀
    相对 ``objects/<rid>/``，其余相对库根），但**不做 resolve**——返回的
    路径供调用方逐组件校验软链，防止登记文件被软链替换后 resolve 把
    位置"洗"进许可范围。归属纪律：

    - ``captures/`` 前缀：第二段必须等于本 capture_id（登记行属于本
      capture，磁盘位置不得指向同资源另一 capture 的子树，也不得词法
      越出 ``objects/<rid>/``）；
    - 库根坐标（backfill 快照 ``assets/<slug>/…`` 等合法形态）：DB 行的
      capture 绑定即归属证明，位置只要求词法落在库根内（软链组件由
      调用方另查）。
    """
    rel = Path(os.path.normpath(rel_path))
    rel_str = rel.as_posix()
    if rel.is_absolute() or rel_str == "." or rel_str.startswith("../"):
        return None
    if rel_path.startswith("captures/"):
        mine_prefix = f"captures/{capture_id}/"
        if not rel_str.startswith(mine_prefix):
            # 第二段不是本 capture_id，或 ``..`` 折叠把前缀洗掉
            # （captures/cid/../../other-cid/… 形态）——归他人 capture 即拒
            return None
        allowed = root / "objects" / resource_id
        base = allowed / rel
        if not _within(base, allowed):
            return None
        return base
    base = root / rel
    if not _within(base, root):
        return None
    return base


def safe_registered_artifact_path(
    library_root: Path,
    resource_id: str,
    capture_id: str,
    rel_path: str,
    *,
    require_capture_subtree: bool = False,
) -> Path | None:
    """Resolve a registered artifact path with lexical confinement and symlink rejection."""
    from siftark.objects.layout import UnsafePathError, reject_symlinked_ancestors

    if not isinstance(rel_path, str) or not rel_path:
        return None
    if require_capture_subtree and not rel_path.startswith("captures/"):
        return None
    lexical = _registered_lexical_path(library_root, resource_id, capture_id, rel_path)
    if lexical is None:
        return None
    try:
        reject_symlinked_ancestors(library_root, lexical)
        if lexical.is_symlink() or not lexical.is_file():
            return None
    except (OSError, UnsafePathError):
        return None
    return lexical


def _allowed_subtree_bases(
    root: Path,
    resource_id: str,
    capture_id: str,
    *,
    root_assets_base: Path | None = None,
    root_assets_checked: bool = False,
) -> list[Path]:
    """许可子树（**字面路径**，不跟随软链）；任一期望子树含软链组件 → 不可用。

    REV01：许可根 resolve 后必须仍在库根内（整目录软链指向库外时原串引用
    不得读出库外图片）。R1-01：仅"仍在库根内"不够——``<root>/assets`` 被软链
    重定向到**库内**另一 resource/capture 的 assets 时，resolve 结果虽在库根内，
    但那已不是"本 capture 子树 / 库根 assets"这一棵许可树。按对象路径既定纪律
    （:func:`reject_symlinked_ancestors`，与 CaptureWriter 写路径同族）要求
    期望子树自身及其全部组件为真实目录，许可根取字面路径。拒绝发生在任何
    目标内容读取之前（本函数与 candidate 判定都不读图片字节）。
    """
    allowed: list[Path] = []
    cap_assets = root / "objects" / resource_id / "captures" / capture_id / "assets"
    try:
        reject_symlinked_ancestors(root, cap_assets)
    except UnsafePathError:
        pass
    else:
        if cap_assets.is_dir():
            allowed.append(cap_assets)

    if root_assets_checked:
        if root_assets_base is not None:
            allowed.append(root_assets_base)
    else:
        root_assets = root / "assets"
        try:
            reject_symlinked_ancestors(root, root_assets)
        except UnsafePathError:
            pass
        else:
            if root_assets.is_dir():
                allowed.append(root_assets)
    return allowed


def _validated_root_assets_base(root: Path) -> Path | None:
    root_assets = root / "assets"
    try:
        reject_symlinked_ancestors(root, root_assets)
    except UnsafePathError:
        return None
    return root_assets if root_assets.is_dir() else None


def _source_ref_entries_from_paths(
    root: Path,
    resource_id: str,
    source_paths: Sequence[str],
    allowed_bases: Sequence[Path],
) -> list[tuple[str, Path]]:
    if not allowed_bases or not source_paths:
        return []
    out: list[tuple[str, Path]] = []
    for rel_path in source_paths:
        try:
            base = resolve_artifact_path(root, resource_id, rel_path)
        except ValueError:
            continue
        try:
            raw = read_limited(base, _SOURCE_TEXT_READ_CAP)
        except OSError:
            continue
        text = raw.decode(encoding="utf-8", errors="replace")
        for match in _MD_IMAGE_REF_RE.finditer(text):
            ref = match.group(1).strip("<>")
            if "://" in ref or ref.startswith(("data:", "#", "/")):
                continue
            candidate = Path(os.path.normpath(base.parent / ref))
            if not _within(candidate, root):  # 防御：词法规范化后必在库根内
                continue
            if not any(_within(candidate, allowed) for allowed in allowed_bases):
                continue
            try:
                reject_symlinked_ancestors(root, candidate)
            except UnsafePathError:
                continue  # 软链组件（目录或文件）在读取目标字节前拒绝
            out.append((ref, candidate))
    return out


def _source_ref_entries(
    conn: sqlite3.Connection,
    root: Path,
    resource_id: str,
    capture_id: str,
) -> list[tuple[str, Path]]:
    """该 capture 已登记 source_text 引用的全部本地图片 (ref 原串, 绝对路径)。

    只收解析后落在许可子树（库根 assets/ 或本 capture 的现代 assets 子树）
    的引用；外链/内联/绝对路径/许可子树外引用一律跳过。R1-01：候选路径按
    **词法规范化**解析（normpath 不跟随软链）且 root→文件全部组件不得为
    软链（:func:`reject_symlinked_ancestors`，含最终文件自身）——库内软链
    把 legacy 引用重定向到另一 resource/capture 的图片在**读取其字节前**
    拒绝。原文按字节上限有限读取（超限截断处的半个多字节字符由
    errors="replace" 如实替换，不视为失败）。
    """
    allowed_bases = _allowed_subtree_bases(root, resource_id, capture_id)
    if not allowed_bases:
        return []
    source_sql = "SELECT path FROM artifacts WHERE capture_id = ? AND kind = 'source_text' ORDER BY created_at, artifact_id"  # noqa: E501
    source_paths = [row["path"] for row in conn.execute(source_sql, (capture_id,)).fetchall()]
    return _source_ref_entries_from_paths(root, resource_id, source_paths, allowed_bases)


def _within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _admit_registered_candidate(
    root: Path,
    resource_id: str,
    capture_id: str,
    rel_path: str,
    kind: str,
) -> AdmittedImage | None:
    if kind not in _REGISTERED_KINDS:
        return None
    suffix = Path(rel_path).suffix.lower()
    if suffix not in _SERVABLE_SUFFIXES:
        return None
    lexical = _registered_lexical_path(root, resource_id, capture_id, rel_path)
    if lexical is None:
        return None
    try:
        reject_symlinked_ancestors(root, lexical)
    except UnsafePathError:
        return None
    return AdmittedImage(rel_path, lexical, "registered", kind, suffix == ".svg")


def _admit_capture_from_rows(
    root: Path,
    resource_id: str,
    capture_id: str,
    image_rows: Sequence[tuple[str, str]],
    source_paths: Sequence[str],
    *,
    include_screenshots: bool,
    limit: int,
    root_assets_base: Path | None,
    root_assets_checked: bool,
) -> list[AdmittedImage]:
    out: list[AdmittedImage] = []
    seen_abs: set[Path] = set()
    first_kind_by_path: dict[str, str] = {}
    for rel, kind in image_rows:
        if rel not in first_kind_by_path:
            first_kind_by_path[rel] = kind
        if kind == "screenshot" and not include_screenshots:
            continue
        if len(out) >= limit:
            return out
        admitted = _admit_registered_candidate(
            root, resource_id, capture_id, rel, first_kind_by_path[rel]
        )
        if admitted is None or admitted.abs_path in seen_abs:
            continue
        seen_abs.add(admitted.abs_path)
        out.append(admitted)

    if len(out) >= limit or not source_paths:
        return out

    allowed_bases = _allowed_subtree_bases(
        root,
        resource_id,
        capture_id,
        root_assets_base=root_assets_base,
        root_assets_checked=root_assets_checked,
    )
    if not allowed_bases:
        return out

    for ref, cand_abs in _source_ref_entries_from_paths(
        root, resource_id, source_paths, allowed_bases
    ):
        if len(out) >= limit:
            break
        try:
            rel = cand_abs.relative_to(root).as_posix()
        except ValueError:  # 防御：_source_ref_entries_from_paths 已限根内子树
            rel = ref
        suffix = Path(rel).suffix.lower()
        if suffix not in _SERVABLE_SUFFIXES:
            continue
        reg_kind = first_kind_by_path.get(rel)
        if reg_kind is not None:
            admitted = _admit_registered_candidate(root, resource_id, capture_id, rel, reg_kind)
            if admitted is None:
                continue
        else:
            admitted = AdmittedImage(
                rel, cand_abs, "source_text_ref", "source_ref", suffix == ".svg"
            )
        if admitted.abs_path in seen_abs:
            continue
        seen_abs.add(admitted.abs_path)
        out.append(admitted)
    return out


_BATCH_DISPLAY_SQL = """
SELECT c.capture_id, c.resource_id, a.path, a.kind
FROM captures c
LEFT JOIN artifacts a
  ON a.capture_id = c.capture_id
 AND a.kind IN ('image', 'screenshot', 'video_cover', 'source_text')
WHERE c.capture_id IN (SELECT value FROM json_each(?))
ORDER BY a.created_at, a.artifact_id
"""


def batch_capture_display_images(
    conn: sqlite3.Connection,
    library_root: str | Path,
    capture_ids: Sequence[str],
    *,
    include_screenshots: bool = True,
    limit: int = 24,
) -> dict[str, list[AdmittedImage]]:
    """Batch-list admitted display images for multiple captures in 1 SQL query.

    Avoids per-capture N+1 queries and O(K^2) ``source-text.md`` re-reads while
    enforcing the exact same lexical/symlink admission rules as
    :func:`capture_display_images`.
    """
    unique_ids = list(dict.fromkeys(cid for cid in capture_ids if cid))
    result: dict[str, list[AdmittedImage]] = {cid: [] for cid in unique_ids}
    if not unique_ids or limit <= 0:
        return result

    root = Path(library_root).resolve()
    root_assets_base = _validated_root_assets_base(root)
    rows = conn.execute(
        _BATCH_DISPLAY_SQL,
        (json.dumps(unique_ids, separators=(",", ":")),),
    ).fetchall()

    cap_resource: dict[str, str] = {}
    image_rows_by_cid: dict[str, list[tuple[str, str]]] = {}
    source_paths_by_cid: dict[str, list[str]] = {}
    for row in rows:
        cid = str(row["capture_id"])
        cap_resource[cid] = str(row["resource_id"])
        path = row["path"]
        kind = row["kind"]
        if path is None or kind is None:
            continue
        if kind == "source_text":
            source_paths_by_cid.setdefault(cid, []).append(str(path))
        else:
            image_rows_by_cid.setdefault(cid, []).append((str(path), str(kind)))

    for cid, rid in cap_resource.items():
        result[cid] = _admit_capture_from_rows(
            root,
            rid,
            cid,
            image_rows_by_cid.get(cid, ()),
            source_paths_by_cid.get(cid, ()),
            include_screenshots=include_screenshots,
            limit=limit,
            root_assets_base=root_assets_base,
            root_assets_checked=True,
        )
    return result


def capture_display_images(
    conn: sqlite3.Connection,
    library_root: str | Path,
    resource_id: str,
    capture_id: str,
    *,
    include_screenshots: bool = True,
    limit: int = 24,
) -> list[AdmittedImage]:
    """列出 (rid, cid) 可显示的图片：登记行（含 backfill screenshot）+
    该 capture source_text 明确引用的 legacy 图，按解析后绝对路径去重。

    供详情页「本页图片」、卡片缩略图、T02 banner 候选共用；banner 候选
    以 ``include_screenshots=False`` 调用（视频过程截图不作为「已收藏图片」，
    但 legacy 引用图仍算——它们是被正文明确引用的收藏内容）。
    """
    if limit <= 0:
        return []
    belongs = conn.execute(
        "SELECT 1 FROM captures WHERE capture_id = ? AND resource_id = ?",
        (capture_id, resource_id),
    ).fetchone()
    if belongs is None:
        return []
    root = Path(library_root).resolve()
    list_sql = (
        "SELECT path, kind FROM artifacts "
        "WHERE capture_id = ? AND kind IN ('image', 'screenshot', 'video_cover', 'source_text') "
        "ORDER BY created_at, artifact_id"
    )
    image_rows: list[tuple[str, str]] = []
    source_paths: list[str] = []
    for row in conn.execute(list_sql, (capture_id,)).fetchall():
        kind = str(row["kind"])
        path = str(row["path"])
        if kind == "source_text":
            source_paths.append(path)
        else:
            image_rows.append((path, kind))
    return _admit_capture_from_rows(
        root,
        resource_id,
        capture_id,
        image_rows,
        source_paths,
        include_screenshots=include_screenshots,
        limit=limit,
        root_assets_base=None,
        root_assets_checked=False,
    )
