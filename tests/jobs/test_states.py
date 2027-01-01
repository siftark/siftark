"""状态机白名单与脱敏错误类别单测（§3.5）。"""

from __future__ import annotations

import pytest

from siftark.jobs.states import (
    ALLOWED_TRANSITIONS,
    ERROR_CATEGORIES,
    TERMINAL_STATES,
    IllegalTransition,
    JobState,
    transition,
    validate_error_category,
)


class TestAllowedTransitions:
    def test_every_listed_transition_is_legal(self):
        for src, targets in ALLOWED_TRANSITIONS.items():
            for dst in targets:
                assert transition(src, dst) is dst

    def test_mainline_chain_legal(self):
        chain = [
            JobState.QUEUED,
            JobState.PROBING,
            JobState.METADATA_SAVED,
            JobState.CONTENT_SAVED,
            JobState.PROCESSING,
            JobState.COMPLETED,
        ]
        for src, dst in zip(chain, chain[1:], strict=False):
            transition(src, dst)

    def test_metadata_saved_direct_to_awaiting_deep_read(self):
        transition(JobState.METADATA_SAVED, JobState.AWAITING_DEEP_READ)

    def test_content_saved_direct_to_awaiting_deep_read(self):
        transition(JobState.CONTENT_SAVED, JobState.AWAITING_DEEP_READ)

    def test_awaiting_deep_read_to_processing_after_approval(self):
        transition(JobState.AWAITING_DEEP_READ, JobState.PROCESSING)

    def test_terminal_states_have_no_exits(self):
        for state in TERMINAL_STATES:
            assert ALLOWED_TRANSITIONS[state] == frozenset()

    @pytest.mark.parametrize(
        ("src", "dst"),
        [
            (JobState.QUEUED, JobState.COMPLETED),  # 跳过主线
            (JobState.QUEUED, JobState.METADATA_SAVED),  # 跳过 probing
            (JobState.COMPLETED, JobState.QUEUED),  # 终态不可转出
            (JobState.COMPLETED, JobState.PROCESSING),
            (JobState.UNAVAILABLE, JobState.QUEUED),
            (JobState.CANCELLED, JobState.QUEUED),
            (JobState.PROCESSING, JobState.PROBING),  # 主线不可逆
            (JobState.AWAITING_DEEP_READ, JobState.CONTENT_SAVED),
        ],
    )
    def test_illegal_transitions_raise(self, src, dst):
        with pytest.raises(IllegalTransition):
            transition(src, dst)

    def test_recovery_rollback_edges_in_whitelist(self):
        assert JobState.QUEUED in ALLOWED_TRANSITIONS[JobState.PROBING]
        assert JobState.CONTENT_SAVED in ALLOWED_TRANSITIONS[JobState.PROCESSING]

    def test_bypass_states_can_reenter_queue(self):
        for state in (
            JobState.NEEDS_LOGIN,
            JobState.NEEDS_CLIENT,
            JobState.NEEDS_FILE,
            JobState.PARTIAL,
            JobState.RETRYABLE_FAILURE,
        ):
            assert JobState.QUEUED in ALLOWED_TRANSITIONS[state]

    def test_str_values_coerced(self):
        assert transition("queued", "probing") is JobState.PROBING

    def test_unknown_state_name_raises(self):
        with pytest.raises(ValueError, match="unknown job state"):
            transition(JobState.QUEUED, "exploded")


class TestErrorCategories:
    def test_category_table_exact(self):
        assert frozenset(
            {
                "auth_expired",
                "rate_limited",
                "cdn_refused",
                "needs_login",
                "needs_client",
                "needs_file",
                "network_error",
                "decode_error",
                "duplicate",
                "captcha_detected",
                "template_changed",
                "upstream_gone",
                "schema_mismatch",
                "policy_refused",
                "asr_failed",
                "vision_failed",
                "ytdlp_missing",
                "internal_error",
                "budget_exceeded", "tool_budget", "evidence_unverified", "output_truncated",
                "input_limit", "input_budget", "context_limit", "timeout", "upstream_error",
                "key_missing", "key_invalid", "cloud_not_allowed", "model_unavailable",
                "model_forbidden", "model_refused", "citation_failed",
            }
        ) == ERROR_CATEGORIES

    @pytest.mark.parametrize(
        "category",
        sorted(
            [
                "auth_expired",
                "rate_limited",
                "cdn_refused",
                "duplicate",
                "internal_error",
                "policy_refused",
            ]
        ),
    )
    def test_known_category_accepted(self, category):
        assert validate_error_category(category) == category

    def test_unknown_category_rejected(self):
        with pytest.raises(ValueError, match="unknown error category"):
            validate_error_category("success")

    def test_long_raw_response_rejected(self):
        raw = "<html><body>" + "x" * 5000 + "</body></html>"
        with pytest.raises(ValueError):
            validate_error_category(raw)

    def test_rejection_does_not_echo_full_input(self):
        raw = "SESSDATA-leak-" + "y" * 500
        with pytest.raises(ValueError) as excinfo:
            validate_error_category(raw)
        assert "y" * 100 not in str(excinfo.value)
