"""视觉理解（P13 provider + R02-S02 抽帧入库）。

- provider：``DeepSeekVisionProvider``——图片（JPEG bytes）+ 提示词 → 文本
  （硬字幕 OCR / 画面描述）；vision 授权闸门 + https 公网 + 有效模型 ID + key 脱敏纪律同 LLM。
- sample（R02-S02）：授权视觉抽帧入库管道——抽样抽帧（UniformStrategy，
  帧数上限保护）→ OCR → artifacts(kind=frame)/documents 落库（图像—时间—
  证据关联）；双闸门（vision + 云 provider 的 cloud_processing）未授权时
  provider 零调用、job 停留 queued 等授权。**抽样非逐帧完整理解。**
"""

from siftark.vision.provider import DeepSeekVisionProvider, VisionError
from siftark.vision.sample import (
    FrameSample,
    FrameSampleError,
    UniformStrategy,
    VisionSampleResult,
    ensure_vision_job,
    run_vision_sampling,
)

__all__ = [
    "DeepSeekVisionProvider",
    "FrameSample",
    "FrameSampleError",
    "UniformStrategy",
    "VisionError",
    "VisionSampleResult",
    "ensure_vision_job",
    "run_vision_sampling",
]
