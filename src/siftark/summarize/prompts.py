"""结构化提取 prompt 模板（R02-T09 v5）：文章/视频分模板 + 两段链。

v5 相对 v1-v4 的结构性变化（契约 §2.5）：

- 模型不再产出自由文本摘要，而是输出**结构化要点**
  ``{"one_line": …, "points": [{point, doc_id, quote}]}``；
- **模型不自写时间码**——定位（时间码/段落号）由程序从 doc 元数据生成，
  模型输出里的任何 ``[[mm:ss]]`` 都会导致该要点被删除（校验层拦截）；
- 文章与视频分模板：span 行格式与定位说明不同（视频=按播放顺序的转写
  段；文章=按行文顺序的段落），校验与渲染共享同一结构化输出契约；
- 纠名与逐字引文两层分离保持（v4 第 6 条语义）：叙述层（point）用标准
  写法纠正专有名词，引文层（quote）逐字保真——校验只对引文层负责。

纪律（沿承 P2-S1）：

- 纯函数：模板只嵌入调用方给定的文本，不掺任何业务数据、外部事实、
  系统状态；同输入必同输出（可测试）；
- 每段模板都明确指示：只用给定文本、不得补充外部事实/常识/换算；
- ``PROMPT_VERSION`` 随模板语义变更递增（v5），入库 artifacts.prompt_version
  且参与摘要缓存键——旧缓存键自动失效。
"""

from __future__ import annotations

from collections.abc import Sequence

__all__ = [
    "ARTICLE_EXTRACT_SYSTEM",
    "INTEGRATE_SYSTEM",
    "PROMPT_VERSION",
    "TEMPLATE_ARTICLE",
    "TEMPLATE_VIDEO",
    "VIDEO_EXTRACT_SYSTEM",
    "integrate_prompt",
    "segment_extract_prompt",
]

#: prompt 模板版本（语义变更时递增；入库与缓存键都用它）。
#: v5（R02-T09）：三段自由文本链 → 两段结构化链；文章/视频分模板；
#: 模型不自写时间码；引文必须绑定 doc_id。
PROMPT_VERSION = 5

#: 模板标识（与 summarize.evidence.TEMPLATE_* 锁步；本模块不 import
#: evidence 以保持纯模板无校验依赖，tests 钉住两个常量一致）
TEMPLATE_VIDEO = "video"
TEMPLATE_ARTICLE = "article"

#: 两段共用的忠实性铁律（逐字嵌入每个 system 提示）。
#: v5 收紧：要点必须绑定 doc_id；时间码由程序生成（模型写=删点）；
#: 数字/单位/日期/金额与原文全量一致（单一错误数字即删点）；
#: 证据不足宁可不产出该要点（保守失败）。
_FAITHFULNESS_RULES = """\
忠实性铁律（违反任何一条，该要点会被程序校验删除；全部要点被删则整版作废）：
1. 只使用下方给定文本中出现过的信息；禁止补充任何外部事实、常识、背景或推断。
2. 每个要点必须给出支撑它的 doc_id（给定段落行的 [doc:…] 标识）。
3. **禁止自己写时间码**：时间码/段落定位由系统程序从该 doc 的数据自动生成，
   你输出的任何 [[mm:ss]] 或 [[h:mm:ss]] 都会导致该要点被删除。
4. quote 字段是从该 doc 原文**逐字连续**摘录的支持性引文：一个字都不许增删改；
   跳过中间内容必须用「……」分隔，省略号两侧各自保持逐字连续。拿不准就只引
   一句短句（宁可短引，不可拼接，不可改写）。
5. 数字、日期、金额、百分比、单位必须与原文完全一致；禁止任何换算——
   point 里出现的每一个数字都必须能在所引 doc 的原文中找到，否则该要点被删除。
6. 转写文本常把专有名词听错（如 Karpathy 写成「Carpesi」、Claude Code 写成
   「Cloud Code」）。**point 叙述层一律用正确写法**；**quote 引文层保持原文
   逐字不动**（第 4 条优先）。两者并行不悖：叙述纠错，引文保真。
7. 证据不足就不要产出该要点（宁缺毋滥——少要点的摘要仍是诚实摘要，
   编造要点的摘要是废品）。"""

#: 视频提取模板：转写段按播放顺序（不展示时间码——定位由程序生成）
VIDEO_EXTRACT_SYSTEM = (
    "你是视频转写的忠实提取器。逐段提取事实、数字、术语、论点与引文，"
    "输出结构化要点（JSON）。转写段按播放顺序排列。" + _FAITHFULNESS_RULES
)

#: 文章提取模板：段落按行文顺序（文章无时间码，定位=段落序）
ARTICLE_EXTRACT_SYSTEM = (
    "你是文章正文的忠实提取器。逐段提取事实、数字、术语、论点与引文，"
    "输出结构化要点（JSON）。段落按行文顺序排列。" + _FAITHFULNESS_RULES
)

#: 整合段（两模板共用）：输入已是结构化要点，任务=合并去重 + 一句话摘要；
#: doc_id 与 quote 必须原样复制（改写即被校验删除）
INTEGRATE_SYSTEM = (
    "你是结构化要点的忠实整合器。把各提取块合并为一份最终要点清单："
    "去重、保留最重要的要点、产出单句概括；**doc_id 与 quote 必须原样复制，"
    "一个字都不许改**（程序会逐字校验）。只允许删除要点，不允许新增、改写"
    "或更换任何信息。" + _FAITHFULNESS_RULES
)

#: 结构化输出格式说明（提取与整合共用；one_line 整合段必给、提取段可省）
_OUTPUT_FORMAT = """\
只输出 JSON（可带 ```json 围栏，不要输出其他文字）：
{"one_line": "单句概括（整合时必给，提取时可省略）",
 "points": [{"point": "要点叙述（专有名词用标准写法）",
             "doc_id": "支撑段落的 [doc:…] 标识（去掉 [doc:] 前缀本身）",
             "quote": "从该段落原文逐字连续摘录的引文"}]}"""


def segment_extract_prompt(span_lines: Sequence[str], template: str = TEMPLATE_VIDEO) -> str:
    """逐段提取的 user 提示（span_lines 为带 ``[doc:…] `` 标识的段行）。

    纯函数：只嵌入给定行，不添加任何其他数据。
    """
    unit = "转写段" if template == TEMPLATE_VIDEO else "文章段落"
    body = "\n".join(span_lines) if span_lines else f"（无{unit}）"
    return (
        f"对下面每个{unit}，提取：事实 / 数字 / 术语 / 论点 / 引用，"
        "输出为结构化要点（JSON）。\n"
        f"若某{unit}没有可提取内容，跳过它（不要为凑数编造要点）。\n"
        f"==== {unit}开始 ====\n"
        f"{body}\n"
        f"==== {unit}结束 ====\n"
        f"{_OUTPUT_FORMAT}"
    )


def integrate_prompt(extracts: Sequence[str], template: str = TEMPLATE_VIDEO) -> str:
    """整合的 user 提示（extracts 为各提取块的结构化 JSON 输出文本）。"""
    unit = "转写段" if template == TEMPLATE_VIDEO else "文章段落"
    body = "\n\n".join(f"---- 提取块 {i} ----\n{t}" for i, t in enumerate(extracts, 1))
    if not extracts:
        body = "（无提取块）"
    return (
        f"把下列各提取块的结构化要点整合为一份最终清单：相近要点去重合并，"
        f"保留每个要点的 doc_id（对应给定{unit}）与 quote 原文不动，并给出单句概括"
        f"（one_line，只含提取块中出现过的信息）。不允许新增要点、改写要点或更换 doc_id。\n"
        f"==== 提取结果开始 ====\n{body}\n==== 提取结果结束 ====\n"
        f"{_OUTPUT_FORMAT}"
    )
