"""new_job 的权限快照指定（R02-T08：refetch 继承授权的底层原语）。"""

from __future__ import annotations

import json

from siftark.jobs import JobState


def test_new_job_defaults_to_policy_snapshot(queue, make_identity):
    result = queue.submit(make_identity())
    job_id = queue.new_job(result.resource_id)
    job = queue.get(job_id)
    assert job.state is JobState.QUEUED
    # 默认快照 = policy 默认（json 可解析、含三 scope）
    snapshot = json.loads(job.permissions)
    assert set(snapshot) == {"asr", "vision", "cloud_processing"}


def test_new_job_accepts_explicit_permissions_json(queue, make_identity):
    """显式原始 JSON 串原样落库（读-改-写语义：增键不丢、不重序列化）。"""
    result = queue.submit(make_identity())
    granted = json.dumps(
        {"asr": True, "vision": False, "cloud_processing": True, "keep_media": True}
    )
    job_id = queue.new_job(result.resource_id, permissions_json=granted)
    job = queue.get(job_id)
    assert job.permissions == granted  # 逐字保留（含 keep_media 增键）


def test_new_job_permissions_flow_through_approve_target(queue, make_identity):
    """经 new_job 建的行仍可被 set_permissions 合并更新（approve 覆写面不变）。"""
    result = queue.submit(make_identity())
    job_id = queue.new_job(result.resource_id)
    snapshot = queue.set_permissions(job_id, {"asr": True})
    assert snapshot.asr is True
    job = queue.get(job_id)
    assert json.loads(job.permissions)["asr"] is True
