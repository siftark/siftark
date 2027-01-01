"""结构化提取 prompt 模板测试（R02-T09 v5）：版本常量 / 纯函数 /
文章视频分模板 / 无业务数据泄漏 / 模型不自写时间码指令在场。"""

from __future__ import annotations

from siftark.summarize.evidence import TEMPLATE_ARTICLE as EV_ARTICLE
from siftark.summarize.evidence import TEMPLATE_VIDEO as EV_VIDEO
from siftark.summarize.prompts import (
    ARTICLE_EXTRACT_SYSTEM,
    INTEGRATE_SYSTEM,
    PROMPT_VERSION,
    TEMPLATE_ARTICLE,
    TEMPLATE_VIDEO,
    VIDEO_EXTRACT_SYSTEM,
    integrate_prompt,
    segment_extract_prompt,
)


class TestVersion:
    def test_prompt_version_is_5(self) -> None:
        assert PROMPT_VERSION == 5

    def test_template_constants_lockstep_with_evidence(self) -> None:
        """prompts 的模板常量与 evidence 的消费端锁步（不 import 是为保持
        纯模板零校验依赖，一致性别断言钉住）。"""
        assert TEMPLATE_VIDEO == EV_VIDEO
        assert TEMPLATE_ARTICLE == EV_ARTICLE

    def test_system_prompts_carry_faithfulness_rules(self) -> None:
        for system in (VIDEO_EXTRACT_SYSTEM, ARTICLE_EXTRACT_SYSTEM, INTEGRATE_SYSTEM):
            assert "只使用" in system or "只用" in system
            assert "外部事实" in system
            assert "doc_id" in system
            assert "换算" in system

    def test_extract_systems_ban_model_written_timecodes(self) -> None:
        """「模型不自写时间码」指令必须逐字在场（校验层删除的前置告知）。"""
        for system in (VIDEO_EXTRACT_SYSTEM, ARTICLE_EXTRACT_SYSTEM, INTEGRATE_SYSTEM):
            assert "禁止自己写时间码" in system
            assert "[[mm:ss]]" in system

    def test_two_distinct_templates(self) -> None:
        assert VIDEO_EXTRACT_SYSTEM != ARTICLE_EXTRACT_SYSTEM
        assert "视频" in VIDEO_EXTRACT_SYSTEM and "转写" in VIDEO_EXTRACT_SYSTEM
        assert "文章" in ARTICLE_EXTRACT_SYSTEM and "段落" in ARTICLE_EXTRACT_SYSTEM

    def test_name_correction_two_layer_rule_preserved(self) -> None:
        """P11 两层分离（纠名不改逐字引文）在 v5 指令里保持。"""
        for system in (VIDEO_EXTRACT_SYSTEM, ARTICLE_EXTRACT_SYSTEM, INTEGRATE_SYSTEM):
            assert "Carpesi" in system  # 纠名示例保留
            assert "叙述" in system and "逐字" in system


class TestPurity:
    def test_same_input_same_output(self) -> None:
        lines = ["[doc:abc] 第一段", "[doc:def] 第二段"]
        assert segment_extract_prompt(lines) == segment_extract_prompt(list(lines))
        assert segment_extract_prompt(lines, TEMPLATE_ARTICLE) == segment_extract_prompt(
            list(lines), TEMPLATE_ARTICLE
        )
        assert integrate_prompt(["块A"]) == integrate_prompt(["块A"])
        assert integrate_prompt(["块A"], TEMPLATE_ARTICLE) == integrate_prompt(
            ["块A"], TEMPLATE_ARTICLE
        )

    def test_given_data_embedded_verbatim(self) -> None:
        prompt = segment_extract_prompt(["[doc:abc] 利率从 2.5% 降到 2.25%"])
        assert "[doc:abc] 利率从 2.5% 降到 2.25%" in prompt
        assert "doc_id" in prompt and "quote" in prompt  # 结构化输出契约在场

        integrate = integrate_prompt(['{"points": []}'], TEMPLATE_VIDEO)
        assert '{"points": []}' in integrate

    def test_empty_inputs_have_explicit_placeholders(self) -> None:
        assert "无转写段" in segment_extract_prompt([], TEMPLATE_VIDEO)
        assert "无文章段落" in segment_extract_prompt([], TEMPLATE_ARTICLE)
        assert "无提取块" in integrate_prompt([])

    def test_template_wording_differs(self) -> None:
        lines = ["[doc:abc] 内容"]
        assert segment_extract_prompt(lines, TEMPLATE_VIDEO) != segment_extract_prompt(
            lines, TEMPLATE_ARTICLE
        )
        assert integrate_prompt(["块"], TEMPLATE_VIDEO) != integrate_prompt(
            ["块"], TEMPLATE_ARTICLE
        )


class TestNoBusinessDataLeak:
    """模板本体（不含入参时）不得夹带任何业务数据/系统状态/网络地址。"""

    FORBIDDEN_NEEDLES = (
        "127.0.0.1",  # 网络地址
        "omlx",  # provider 名
        "http://",  # URL
        "weixin",  # 平台名
        "货币",  # 业务内容（测试夹具里的转写文本词）
        "财政赤字",  # 同上
        "货币政策",  # 同上
    )

    def test_templates_without_data_leak_nothing(self) -> None:
        pieces = [
            VIDEO_EXTRACT_SYSTEM,
            ARTICLE_EXTRACT_SYSTEM,
            INTEGRATE_SYSTEM,
            segment_extract_prompt([]),
            segment_extract_prompt([], TEMPLATE_ARTICLE),
            integrate_prompt([]),
            integrate_prompt([], TEMPLATE_ARTICLE),
        ]
        for piece in pieces:
            for needle in self.FORBIDDEN_NEEDLES:
                assert needle not in piece, f"template leaks {needle!r}"
