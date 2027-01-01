"""R14-T01 图片解码验证矩阵（独立复核 C2）。

全部用 Pillow 生成的真实可解码样本；不复用 tests/adapters/test_images.py
的伪图片头（其不参与解码，不能证明可显示）。原件字节只读不改。
"""

from __future__ import annotations

import io

import pytest
from PIL import Image

from siftark.media.image_verify import (
    IMAGE_MAX_DIMENSION,
    ImageVerifyError,
    verify_image,
)


def _png(width: int = 10, height: int = 6, color=(120, 40, 200, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _jpeg(width: int = 12, height: int = 8) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 120, 40)).save(buf, format="JPEG")
    return buf.getvalue()


def _gif(frames: int = 1) -> bytes:
    """生成 GIF；多帧时帧内容必须互异（相同帧会被 Pillow 优化合并）。"""
    palette = [255, 0, 0, 0, 0, 255]
    buf = io.BytesIO()
    imgs = []
    for i in range(frames):
        frame = Image.new("P", (8, 8))
        frame.putpalette(palette)
        frame.paste(i % 2, (0, 0, 8, 8))  # 交替红/蓝帧
        imgs.append(frame)
    imgs[0].save(
        buf, format="GIF", save_all=True, append_images=imgs[1:], duration=100, loop=0
    )
    return buf.getvalue()


def _webp(width: int = 9, height: int = 7) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), (10, 200, 90)).save(buf, format="WEBP")
    return buf.getvalue()


class TestValidStaticImages:
    @pytest.mark.parametrize(
        ("data", "suffix", "mime"),
        [
            (_png(), ".png", "image/png"),
            (_jpeg(), ".jpg", "image/jpeg"),
            (_jpeg(), ".jpeg", "image/jpeg"),
            (_gif(frames=1), ".gif", "image/gif"),
            (_webp(), ".webp", "image/webp"),
        ],
    )
    def test_valid_images_pass_full_decode(self, data, suffix, mime):
        meta = verify_image(data, suffix)
        assert meta.mime == mime
        assert meta.frames == 1
        assert meta.width > 0 and meta.height > 0

    def test_dimensions_reported_as_stored(self):
        meta = verify_image(_png(width=10, height=6), ".png")
        assert (meta.width, meta.height) == (10, 6)

    def test_exif_orientation_jpeg_accepted_bytes_unchanged(self):
        buf = io.BytesIO()
        img = Image.new("RGB", (16, 9), (1, 2, 3))
        exif = Image.Exif()
        exif[274] = 6  # Orientation: 旋转 90°
        img.save(buf, format="JPEG", exif=exif)
        data = buf.getvalue()
        meta = verify_image(data, ".jpg")
        # 宽高为存储值（不应用 EXIF 方向；显示侧 CSS from-image 处理）
        assert (meta.width, meta.height) == (16, 9)
        assert data == buf.getvalue()  # 原件字节未被修改


class TestRejections:
    def test_animated_gif_rejected_with_clear_reason(self):
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(_gif(frames=2), ".gif")
        assert exc.value.reason == "animated_image"

    def test_truncated_png_rejected(self):
        data = _png(width=64, height=64)
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(data[: len(data) // 2], ".png")
        assert exc.value.reason == "decode_failed"

    def test_fake_suffix_text_bytes_rejected(self):
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(b"definitely not a png at all", ".png")
        assert exc.value.reason == "decode_failed"

    def test_dimension_exceeded(self):
        # 宽超上限（1 位深保证文件小）
        buf = io.BytesIO()
        Image.new("1", (IMAGE_MAX_DIMENSION + 1, 8)).save(buf, format="PNG")
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(buf.getvalue(), ".png")
        assert exc.value.reason == "dimensions_exceeded"

    def test_total_pixels_exceeded_within_dimension_caps(self):
        # 8000×7000=56MP：宽高各 ≤12000 但总像素超 48MP（解码炸弹防线）
        buf = io.BytesIO()
        Image.new("1", (8000, 7000)).save(buf, format="PNG")
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(buf.getvalue(), ".png")
        assert exc.value.reason == "dimensions_exceeded"

    def test_unsupported_suffix(self):
        with pytest.raises(ImageVerifyError) as exc:
            verify_image(_png(), ".svg")
        assert exc.value.reason == "unsupported_format"
