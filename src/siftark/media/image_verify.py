"""独立图片导入的有限真实解码验证（R14-T01，独立复核 C2）。

策略（C2 收敛后的首版口径，如实声明）：

- **只接受静态图**：``n_frames > 1`` 的动画（动图 GIF/WebP）一律拒绝
  （``animated_image``），不宣称"读了首帧即验证了整图"；有效单帧 GIF/WebP
  按普通静态图接受。动画编辑、逐帧展开、视觉理解都不在本卡范围。
- **真实解码验证**：Pillow ``Image.open`` + ``load()`` 完整解码像素（截断/
  损坏后段会在此失败），不信任扩展名与魔数头。
- **尺寸/像素上限**：宽高各 ≤12000px、宽×高 ≤48MP；进程级
  ``Image.MAX_IMAGE_PIXELS`` 同步压到 48MP（低于 Pillow 默认 ~178MP），
  解码炸弹在 open 阶段即抛 ``DecompressionBombError`` → ``decode_failed``
  家族，不把超限 warning 当成功。
- **字节上限**由调用方（service 层）先判（与文章导入共用 20MB 常量）。
- **原件字节不改**：本模块只读不写；不重编码、不剥离 EXIF。宽高按文件
  存储值报告（不应用 EXIF 方向），显示侧用 CSS ``image-orientation:
  from-image`` 由浏览器处理方向。

失败类别（脱敏、不携带文件内容）：``decode_failed``（无法解码/截断/
炸弹/格式与声明不符）、``animated_image``、``dimensions_exceeded``。
"""

from __future__ import annotations

import io
from dataclasses import dataclass

from PIL import Image

from siftark.contracts.import_formats import IMAGE_MIME_BY_SUFFIX
from siftark.objects.reader import read_limited

__all__ = [
    "IMAGE_IMPORT_SUFFIXES",
    "IMAGE_MIME_BY_SUFFIX",
    "IMAGE_MAX_DIMENSION",
    "IMAGE_MAX_PIXELS",
    "ImageVerifyError",
    "VerifiedImage",
    "read_limited",
    "verify_image",
]

#: 导入接受的扩展名（与阅读端点的光栅图片一致；SVG 按「不内联」
#: 既有策略不支持独立导入，BMP/TIFF/ICO 首版不支持，界面如实提示）
IMAGE_IMPORT_SUFFIXES: frozenset[str] = frozenset(IMAGE_MIME_BY_SUFFIX)

#: 宽/高上限（px）
IMAGE_MAX_DIMENSION = 12_000
#: 总像素上限（48MP；同步压低 Pillow 进程级解码上限）
IMAGE_MAX_PIXELS = 48_000_000

# 解码炸弹防线：与本模块像素上限一致（Pillow 默认 ~178MP 过宽）
Image.MAX_IMAGE_PIXELS = IMAGE_MAX_PIXELS

#: 对照 Pillow 解码器报告的格式，不依赖操作系统的 MIME 推断。
_PIL_FORMAT_BY_MIME = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
}


class ImageVerifyError(Exception):
    """验证失败；str(exc) 为脱敏失败类别（不含文件内容）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class VerifiedImage:
    """通过验证的图片元数据（宽高为文件存储值，未应用 EXIF 方向）。"""

    format: str
    width: int
    height: int
    frames: int
    mime: str


def verify_image(
    data: bytes,
    suffix: str,
    *,
    max_dim: int | None = None,
    max_pixels: int | None = None,
) -> VerifiedImage:
    """完整解码验证图片字节；失败抛 :class:`ImageVerifyError`（类别脱敏）。

    :param data: 文件原始字节（只读，不修改）
    :param suffix: 小写扩展名（含点；须已在 :data:`IMAGE_IMPORT_SUFFIXES`）
    :param max_dim: 可选的更严格单边像素上限（在 ``load()`` 解码前生效）
    :param max_pixels: 可选的更严格总像素上限（在 ``load()`` 解码前生效）
    """
    norm_suffix = suffix.lower()
    if norm_suffix not in IMAGE_IMPORT_SUFFIXES:
        raise ImageVerifyError("unsupported_format")
    mime = IMAGE_MIME_BY_SUFFIX[norm_suffix]
    expected = _PIL_FORMAT_BY_MIME[mime]
    eff_dim = min(IMAGE_MAX_DIMENSION, max_dim) if max_dim is not None else IMAGE_MAX_DIMENSION
    eff_pixels = min(IMAGE_MAX_PIXELS, max_pixels) if max_pixels is not None else IMAGE_MAX_PIXELS
    try:
        with Image.open(io.BytesIO(data)) as img:
            actual_format = img.format
            if actual_format != expected:
                # 伪扩展名（如文本改名 .png）：解码器能开但格式对不上
                raise ImageVerifyError("decode_failed")
            frames = getattr(img, "n_frames", 1)
            if frames > 1:
                raise ImageVerifyError("animated_image")
            width, height = img.size
            if width > eff_dim or height > eff_dim:
                raise ImageVerifyError("dimensions_exceeded")
            if width * height > eff_pixels:
                raise ImageVerifyError("dimensions_exceeded")
            img.load()  # 完整解码：截断/损坏后段在此抛错
    except ImageVerifyError:
        raise
    except Exception:  # noqa: BLE001 — Unidentified/OSError/DecompressionBomb 等统一类别
        raise ImageVerifyError("decode_failed") from None
    return VerifiedImage(
        format=str(actual_format),
        width=width,
        height=height,
        frames=frames,
        mime=mime,
    )
