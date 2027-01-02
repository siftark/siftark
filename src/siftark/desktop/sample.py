"""Create an explicitly isolated, offline example library. No provider or external requests."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from siftark.application.workspace import Workspace
from siftark.paths import default_library_root, default_sample_root
from siftark.service import ClipService, LibraryConfig, organize, topics
from siftark.service.config import DEFAULT_LIBRARY_ROOT

SAMPLE_MARKER = ".siftark-sample"
_PREPARING_MARKER = ".siftark-sample-preparing"
_LEGACY_SAMPLE_MARKER = ".super-clip-example"
SAMPLE_ROOT = default_sample_root(expand=False)

# Original short texts for the walkthrough. All domains are reserved examples.
_PAGES = (
    (
        "阅读与写作",
        "notes",
        "给重读留下一个入口",
        (
            "我把书签从最后读到的那页挪走了。下次翻开书，最先看见的会是那个还没有想通的问题。",
            "## 合上书之前",
            "把书里的一句原话抄在左边，右边留给自己。过几天再读，一眼就能分清哪些是作者的话，哪些是我的想法。",
            "## 回来时",
            "先看自己的问题，再取掉挡在原文上的纸条。如果答案一直在变，就在旁边添上今天的日期。",
        ),
    ),
    (
        "城市漫步",
        "field",
        "河岸边的第二条路",
        (
            "沿着堤岸走了一年，直到冬天水落下去，我才留意到石阶尽头还藏着一条细窄的小路。",
            "## 路与水位",
            "青苔在石墙上画出一道深色的线。看它离脚下有多远，就能想象夏天的水位。",
            "午后回程，台阶上已经坐满了晒太阳的人。地图上，这里只是一条连续的灰线。",
        ),
    ),
    (
        "产品设计",
        "studio",
        "一张好用的空白页",
        (
            "打开新笔记时，光标已经在第一行等着了。写下第一句话之前，不必决定文件名、图标和归属。",
            "## 等到需要时再出现",
            "给一段文字加上标题后，左边才出现目录。第二次写到同一个地名时，再问要不要把它们放到一起。",
            "## 一次检验",
            "把刚记下的地址收起来。过一天再找，如果一分钟还没找到，就看看到底卡在了哪一步。",
        ),
    ),
    (
        "阅读与写作",
        "paper",
        "纸页边缘的小字",
        (
            "整理旧书时，发现几年前在页边写下的地名。那是当时坐过的车站，也是我现在回忆这本书的起点。",
            "同一句话，写在书页上和写在卡片上，读起来竟然会有不同的语气。",
        ),
    ),
    (
        "城市漫步",
        "field",
        "清晨六点的街角面包店",
        (
            "卷帘门只开到一半，刚出炉的面包已经摆在窗口。第一批客人把自行车斜靠在小巷的砖墙上。",
            "## 等待的地方",
            "门外多了一条木凳。等面包的人坐下来以后，反而给赶路的人留出了一条完整的人行道。",
        ),
    ),
    (
        "产品设计",
        "type",
        "中文界面里的字距与留白",
        (
            "读一段短标题，再去读一整屏正文。前者需要清楚的轮廓，后者需要眼睛顺利找到下一行的起点。",
            "## 从一段正文开始",
            "试排时先放进一段有括号、数字和英文缩写的中文，再缩小窗口，看看标点会落在哪一行。",
            "## 标题和注释",
            "标题与下方正文靠近一点，和前一个段落拉开。注释不必小到难读，换用稍浅的颜色就足够。",
        ),
    ),
    (
        "城市漫步",
        "atlas",
        "在树荫下，重新画一张城市地图",
        (
            "同一段上班的路，我早上走河边，下午却绕去旧街。把两条路线叠在一起，差别刚好落在树影移动的地方。",
            "## 把脚步停下来的地方",
            "在纸上标出会停步的地方。河边有能靠坐的矮墙，旧街有一排香樟，转角处的小店会把椅子摆到檐下。",
            "把路线上的停留点连起来，得到一张由阴影、座椅和风组成的地图。它解释了为什么有人愿意多走一段路。",
            "## 在另一个时刻再走一次",
            "午后沿原路走回来。早上凉爽的河岸晒得发白，旧街的树冠却在这时连成一片。两次观察放在同一张图上，才看得清树荫的变化。",
            "下次，我想请在附近工作的人也来画一张。有人在意遮雨，有人在意台阶，还有人可能只需要一个能放下包的地方。",
        ),
    ),
    (
        "产品设计",
        "studio",
        "让工具安静下来",
        (
            "写作时，真正反复使用的只有纸面、光标和偶尔翻开的资料。把其他东西收起，视线就能留在正在写的那一行。",
            "## 把常用操作留在手边",
            "在阅读窗口里，笔记入口一直可见。选中段落后，摘录和复制才出现在文字旁边。这样可以直接记下一个念头，再回到刚才的位置。",
            "## 让结果留在原处",
            "保存一段摘录后，在原文边上留一个小标记。下次回来时，点一下标记就能看见当时的问题和整段上下文。",
            "## 检查被打断的时刻",
            "请一位读者带着自己的文章来试用。观察他什么时候停下来找按钮、什么时候忘记了上一句，再调整界面的节奏。",
        ),
    ),
)

_EXAMPLES = (
    (
        0,
        "读完一本书，怎样方便下次重读？",
        (
            "合上书时，把书签放在还没想通的问题旁边。[来源1]",
            "在左边抄原话，右边写自己的想法。下次先看问题，再读原文。如果答案有变化，就在旁边写下日期。[来源1]",
        ),
    ),
    (
        6,
        "树荫怎样改变了步行路线？",
        (
            "早上走河边，下午绕去旧街。午后的河岸被太阳晒得发白，旧街的树冠却在那时连成一片。[来源1]",
            "把两次行走画在同一张图上，再标出可以停步、乘凉和靠坐的地方，就能看出人为什么愿意绕路。[来源1]",
        ),
    ),
    (
        7,
        "阅读工具怎样减少打扰？",
        (
            "把阅读和记笔记放在同一处，让人写完一个念头就能接着读。[来源1]",
            "## 哪些操作应该常驻？",
            "笔记入口一直可见，摘录和复制在选中段落后才出现。[来源1]",
            "## 怎么找回当时的想法？",
            "保存摘录后，在原文边上留一个小标记。再点开它，当时的问题和周围的文字就能一起出现。[来源1]",
        ),
    ),
)


def _reading_example(service: ClipService, rid: str, cid: str) -> None:
    """Publish an editorial example, using anchors resolved from this exact capture."""
    from siftark.summarize.artifacts import persist_summary
    from siftark.summarize.citations import CitationCheck

    with service.catalog_connection() as db:
        docs = db.execute(
            "SELECT doc_id,ord,text FROM documents WHERE capture_id=? ORDER BY ord", (cid,)
        ).fetchall()
        lines = [
            "## 内容概述",
            "写作工具可以把常用的操作留在原处，让人记下一个想法后，立刻回到刚才那句话。",
            "",
            "## 关键要点",
        ]
        for phrase, detail in [
            ("笔记入口", "笔记入口常驻，摘录和复制随选区出现。"),
            ("保存一段摘录", "原文旁的小标记把批注和上下文连在一起。"),
            ("停下来找按钮", "试用时观察读者在哪里停下、在哪里忘了上文。"),
        ]:
            source = next(r for r in docs if phrase in r["text"])
            lines.append(f"- {detail} [第 {source['ord'] + 1} 段](#rd-{source['doc_id']})")
        lines.extend(
            [
                "",
                "## 重读提示",
                "想一想，上次你记下一段话以后，花了多久才找回原来的位置？",
                "",
                "## 整理范围",
                "这是体验库内的手写示例。点击段落可以回到对应原文。",
            ]
        )
        saved = persist_summary(
            db,
            service.cfg.library_root,
            resource_id=rid,
            capture_id=cid,
            summary_text="\n".join(lines),
            model_revision="editorial-example",
            check=CitationCheck(True, 3, 3, (), ()),
            prompt_version=1,
            dropped_points=(),
            number_warnings=(),
        )
        if not saved.ok:
            raise RuntimeError("无法保存示例摘要。")


def _clear_dir_contents(directory: Path) -> None:
    for entry in list(directory.iterdir()):
        if entry.is_symlink() or not entry.is_dir():
            entry.unlink()
        else:
            shutil.rmtree(entry)


def prepare_sample(path: Path, *, reset_partial: bool = False) -> None:
    """Only initialise an empty or demonstrably partial sample destination.

    Never overwrite or remove an existing real library containing ``catalog.sqlite``.
    """
    raw = path.expanduser()
    if raw.is_symlink():
        raise ValueError("体验库目录不能是符号链接。")
    root = raw.resolve()
    protected_roots = {
        DEFAULT_LIBRARY_ROOT.expanduser().resolve(),
        default_library_root().resolve(),
    }
    if any(root == real or root.is_relative_to(real) for real in protected_roots):
        raise ValueError("体验库需要独立目录。")
    marker = root / SAMPLE_MARKER
    preparing = root / _PREPARING_MARKER
    legacy_marker = root / _LEGACY_SAMPLE_MARKER
    if (marker.is_file() or legacy_marker.is_file()) and (root / "catalog.sqlite").is_file():
        return
    if root.exists() and any(root.iterdir()):
        has_catalog = (root / "catalog.sqlite").exists()
        is_default_sample = root in {
            SAMPLE_ROOT.expanduser().resolve(),
            default_sample_root().resolve(),
        }
        if (preparing.is_file() and (not has_catalog or is_default_sample)) or (
            reset_partial and is_default_sample and not has_catalog
        ):
            _clear_dir_contents(root)
        elif has_catalog:
            raise ValueError("体验库目录已有其他内容。")
        else:
            raise ValueError("体验库目录已有未完成的内容，可在重试时重置该目录。")
    root.mkdir(parents=True, exist_ok=True)
    preparing.write_text("preparing\n", encoding="utf-8")
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    from siftark.agent import store

    async def scripted(messages, info):
        # Exercise the SDK with fixed local content. Never attached to the interactive workspace.
        if not info.output_tools:
            return ModelResponse(parts=[TextPart(json.dumps({"valid": True, "issues": []}))])
        tool = info.output_tools[0]
        payload = (
            {"valid": True, "issues": []}
            if "valid" in tool.parameters_json_schema.get("properties", {})
            else {"answer_md": "\n\n".join(_answer)}
        )
        return ModelResponse(parts=[ToolCallPart(tool.name, payload)])

    service = ClipService(LibraryConfig(root))
    workspace = Workspace(service, agent_model=FunctionModel(scripted))
    sections: dict[str, str] = {}
    captures: list[str] = []
    try:
        with TemporaryDirectory() as directory:
            for index, (name, host, title, paragraphs) in enumerate(_PAGES):
                file = Path(directory) / (title + ".md")
                file.write_text("\n\n".join(paragraphs), encoding="utf-8")
                result = service.import_manual_file(file, f"https://{host}.example/{index}")
                rid = result.resource_id
                with service.catalog_connection() as db, db:
                    captures.append(
                        db.execute(
                            "SELECT capture_id FROM captures WHERE resource_id=?", (rid,)
                        ).fetchone()[0]
                    )
                    if name not in sections:
                        sections[name] = topics.create_topic(db, title=name).topic_id
                    topics.add_member(db, sections[name], rid)
                    organize.set_title_override(db, rid, title)
                    if index in (6, 7):
                        organize.set_pinned(db, rid, True)
                    if index in (0, 1, 3, 5):
                        organize.set_read_status(db, rid, "read")
        _reading_example(service, rid, captures[-1])
        # Synthetic notes belong to new demos only. Never seed a returning user's library.
        with service.catalog_connection() as db, db:
            for idx, body in [(1, None), (3, None), (0, "下次打开一本书，我想先看到什么？")]:
                passage = db.execute(
                    """SELECT resource_id,doc_id,text FROM documents JOIN captures USING(capture_id)
                       WHERE capture_id=? AND kind IS NOT 'heading' ORDER BY ord LIMIT 1""",
                    (captures[idx],),
                ).fetchone()
                topics.annotate(
                    db,
                    resource_id=passage["resource_id"],
                    capture_id=captures[idx],
                    doc_id=passage["doc_id"],
                    body=body or passage["text"],
                )
        events = workspace.runner.subscribe()
        for index, question, _answer in _EXAMPLES:
            run = workspace.agent.submit(
                scope={"capture": captures[index]},
                scope_label=_PAGES[index][2],
                web_research=False,
                question=question,
                request_id=f"example-{index}",
            )
            if events.get(timeout=15).get("run_id") != run["run_id"]:
                raise RuntimeError("准备本地示例超时。")
            with service.catalog_connection() as db:
                saved = store.run(db, run["run_id"])
                if saved["state"] != "completed":
                    raise RuntimeError(f"准备本地示例失败 {saved['error_category']}")
        marker.write_text("offline-example-v1\n", encoding="utf-8")
        preparing.unlink(missing_ok=True)
    finally:
        workspace.close()
