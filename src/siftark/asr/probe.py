"""oMLX 能力探测编排（P2-A1）：模型 ID / 时间戳字段 / 错误码实测。

三步各自独立 try，失败不中断后续探测，结论汇总进 ``ProviderCaps.notes``
（全部脱敏：只含状态码 / 错误类别 / 异常类型名，绝不含 key 与响应体）：

① GET /v1/models —— 模型清单（model_id 实测；不猜默认模型名）；
② 512 字节静音 WAV（stdlib ``wave`` 生成，不依赖 ffmpeg）POST transcribe
   —— 时间戳字段实测（响应有无 segments / words）。该步走
   ``@require_permission("asr")`` 闸门：无授权快照/未批准 → PermissionDenied，
   记 note 不发 HTTP；调用方可用 ``snapshot`` 参数传入已批准快照；
③ 错误码观测 —— 各步 AsrError 的 HTTP 状态码全部收进
   ``http_error_codes_observed``。

上传上限本卡不实测（需构造大上传，留给真实探测人工补充），如实标 None。
"""

from __future__ import annotations

from pathlib import Path

from siftark.asr.omlx import PROBE_WAV_BYTES, OmlxAsrProvider, make_silence_wav, run_probe
from siftark.asr.provider import ProviderCaps
from siftark.policy import Policy
from siftark.policy.engine import PermissionSnapshot
from siftark.policy.gate import permission_scope

__all__ = ["PROBE_WAV_BYTES", "make_silence_wav", "probe_omlx", "run_probe"]


def probe_omlx(
    policy: Policy,
    *,
    transport=None,
    secrets_dir: str | Path | None = None,
    snapshot: PermissionSnapshot | None = None,
) -> ProviderCaps:
    """探测入口：构造 provider（白名单 fail-closed）→ 三步探测。

    ``snapshot`` 提供且含 asr=True 时，transcribe 步在授权范围内执行；
    不提供则该步被闸门拒绝并记 note（绝不发 HTTP）。
    """
    provider = OmlxAsrProvider(policy, transport=transport, secrets_dir=secrets_dir)
    if snapshot is None:
        return run_probe(provider)
    with permission_scope(snapshot):
        return run_probe(provider)
