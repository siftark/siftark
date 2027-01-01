"""set_permissions：默认快照全 False；批准后 JSON 回读（§3.4 闸门语义）。"""

from __future__ import annotations

import json

import pytest

from siftark.jobs import JobNotFound


class TestSetPermissions:
    def test_default_snapshot_all_false(self, queue, make_identity):
        result = queue.submit(make_identity())
        stored = json.loads(queue.get(result.job_id).permissions)
        assert stored == {"asr": False, "vision": False, "cloud_processing": False}

    def test_approve_asr_roundtrip(self, queue, make_identity):
        result = queue.submit(make_identity())
        snapshot = queue.set_permissions(result.job_id, {"asr": True})
        assert snapshot.asr is True
        assert snapshot.vision is False
        stored = json.loads(queue.get(result.job_id).permissions)
        assert stored["asr"] is True
        assert stored["vision"] is False
        assert stored["cloud_processing"] is False

    def test_overwrite_with_latest_merge(self, queue, make_identity):
        """留痕语义：每次覆盖为最新合并结果。"""
        result = queue.submit(make_identity())
        queue.set_permissions(result.job_id, {"asr": True})
        queue.set_permissions(result.job_id, {"asr": True, "vision": True})
        stored = json.loads(queue.get(result.job_id).permissions)
        assert stored == {"asr": True, "vision": True, "cloud_processing": False}

    def test_unknown_scope_rejected_without_write(self, queue, make_identity):
        result = queue.submit(make_identity())
        before = queue.get(result.job_id).permissions
        with pytest.raises(ValueError, match="unknown permission scope"):
            queue.set_permissions(result.job_id, {"audio": True})
        assert queue.get(result.job_id).permissions == before

    def test_missing_job_raises(self, queue):
        with pytest.raises(JobNotFound):
            queue.set_permissions("no-such-job", {"asr": True})
