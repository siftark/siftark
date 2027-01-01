"""text_report 单测：行格式、duplicate 标注、按 state 聚合统计。"""

from __future__ import annotations

from siftark.service import text_report

ARTICLE_URL = "https://blog.example.com/posts/local-first-library"
CAPTCHA_URL = "https://captcha.example.com/verify"


def test_report_empty_library(cfg):
    text = text_report(cfg)
    assert "共 0 条" in text
    assert "无任务" in text


def test_report_lists_jobs_with_state_and_counts(cfg, service, make_transport, load_fixture):
    service.transport = make_transport()
    ok = service.capture_url(ARTICLE_URL)
    service.capture_url(ARTICLE_URL)  # duplicate 行
    service.transport = make_transport(load_fixture("captcha.html"), page_url=CAPTCHA_URL)
    fail = service.capture_url(CAPTCHA_URL)

    text = text_report(cfg)
    # R02-T10：成功 capture 附带 2 条阶段 job（queued）→ 共 5 条
    assert "共 5 条" in text
    # 每 job 一行：短 id + 状态
    assert ok.job_id[:8] in text
    assert fail.job_id[:8] in text
    assert "retryable_failure" in text
    assert "captcha_detected" in text
    # duplicate 行单独标注，不冒充真实进度
    assert "重复提交标记" in text
    # 统计聚合
    assert "completed=2" in text  # 1 真实完成 + 1 duplicate 标记行（阶段 job queued 另计）
    assert "retryable_failure=1" in text


def test_report_no_init_needed_message(cfg):
    """cfg 夹具不 init：catalog 不存在时给出诚实提示而非报错。"""
    assert not cfg.catalog_path.exists()
    text = text_report(cfg)
    assert "尚未初始化" in text
