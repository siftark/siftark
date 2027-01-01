#!/usr/bin/env python3
"""
Siftark (纸燕) — Reproducible Brand & Visual Asset Builder.

Generates:
  1. macOS Production App Icon:
       - app-icon-1024.png (Apple HIG 824x824 continuous squircle in 1024x1024 RGBA)
       - AppIcon.iconset/ (all 10 standard macOS sizes)
       - AppIcon.icns (compiled via macOS `iconutil -c icns`)
       - siftark-logo-512.png (512x512 transparent-bg mark for README/docs)
  2. Browser Extension Icon Kit:
       - extension-icon.svg (hand-tuned Origami Swallow vector mark)
       - extension-icons/{16,32,48,128}.png
  3. GitHub README Hero Banner:
       - readme-banner.svg (1280x420 calm editorial bilingual banner)
       - readme-banner.png

Usage:
  python3 build_brand_assets.py --source /path/to/approved_icon.jpg --out /path/to/out_dir
"""

from __future__ import annotations

import argparse
import io
import os
import shutil
import subprocess
import sys
from pathlib import Path


def _ensure_cairo_environment() -> None:
    """Re-exec once with Homebrew lib path on macOS if cairosvg cannot find libcairo."""
    if os.environ.get("_SIFTARK_CAIRO_REEXEC") == "1":
        return
    try:
        import cairosvg  # noqa: F401
        return
    except OSError:
        brew_lib = Path("/opt/homebrew/lib")
        if (brew_lib / "libcairo.2.dylib").exists():
            env = os.environ.copy()
            prev = env.get("DYLD_FALLBACK_LIBRARY_PATH", "")
            env["DYLD_FALLBACK_LIBRARY_PATH"] = (
                f"{brew_lib}:{prev}" if prev else str(brew_lib)
            )
            env["_SIFTARK_CAIRO_REEXEC"] = "1"
            os.execve(sys.executable, [sys.executable, *sys.argv], env)
        raise


_ensure_cairo_environment()

import cairosvg  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image, ImageFilter  # noqa: E402
from scipy import ndimage  # noqa: E402

# ---------------------------------------------------------------------------
# 1. Exact Origami Swallow Geometry (0..1000 coordinate space inside squircle)
# ---------------------------------------------------------------------------
# Faithfully traced from the approved Scheme A Origami Swallow artwork:
# warm archival ivory folds + signature vermilion cinnabar inner wing fold.

SWALLOW_FACETS: list[tuple[str, list[tuple[float, float]], str]] = [
    # Back wing (upper wing behind primary wing)
    ("back-wing-upper", [(330, 130), (576, 266), (495, 300), (392, 276)], "url(#ivoryBack)"),
    ("back-wing-crease", [(495, 300), (576, 266), (528, 340)], "#C7BDA9"),
    ("back-wing-lower", [(576, 266), (644, 396), (604, 428), (528, 340)], "#DDD4C2"),
    # Lower tail prong (tucked behind belly & upper tail)
    ("tail-lower", [(335, 716), (457, 671), (300, 875)], "url(#ivoryTailLower)"),
    # Front wing main blade + signature vermilion cinnabar fold
    ("front-wing-main", [(132, 215), (495, 300), (390, 464)], "url(#ivoryWing)"),
    ("vermilion-fold", [(495, 300), (451, 540), (390, 464)], "url(#vermilion)"),
    # Central faceted origami torso
    ("torso-upper", [(495, 300), (604, 428), (451, 540)], "url(#ivoryTorsoMid)"),
    ("torso-chest", [(451, 540), (604, 428), (726, 570)], "url(#ivoryBright)"),
    ("torso-neck", [(604, 428), (706, 350), (726, 570)], "url(#ivoryNeck)"),
    # Underbelly & upper forked tail prong
    ("underbelly", [(451, 540), (726, 570), (368, 705)], "url(#ivoryBelly)"),
    ("tail-upper", [(451, 540), (368, 705), (132, 782)], "url(#ivoryBright)"),
    # Head, cheek shadow fold, and beak
    ("head-cheek", [(706, 350), (800, 358), (773, 444), (726, 570)], "url(#ivoryHead)"),
    ("beak-shadow", [(800, 358), (820, 390), (773, 444)], "#CBC1AE"),
    ("beak-tip", [(820, 390), (868, 410), (773, 444)], "#F4EFE4"),
]

# Outer silhouette polygon for clean drop shadow underneath the swallow
SWALLOW_SILHOUETTE: list[tuple[float, float]] = [
    (132, 215),
    (392, 276),
    (330, 130),
    (576, 266),
    (644, 396),
    (706, 350),
    (800, 358),
    (820, 390),
    (868, 410),
    (773, 444),
    (726, 570),
    (457, 671),
    (300, 875),
    (335, 716),
    (132, 782),
    (451, 540),
    (390, 464),
]

# Subtle origami ridge hairlines for crisp facet articulation
SWALLOW_CREASES: list[tuple[tuple[float, float], tuple[float, float], str, float]] = [
    ((495, 300), (451, 540), "#9B2518", 1.2),
    ((495, 300), (390, 464), "#A62B1E", 0.9),
    ((451, 540), (604, 428), "#D6CDBC", 1.0),
    ((451, 540), (726, 570), "#D1C7B5", 1.1),
    ((604, 428), (726, 570), "#CFC5B2", 1.0),
    ((706, 350), (726, 570), "#C9BFAC", 1.1),
    ((451, 540), (368, 705), "#CFC5B2", 1.0),
]


def _fmt_pts(pts: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in pts)


def apple_squircle_svg_path(x: float, y: float, size: float) -> str:
    """
    Authentic Apple macOS Big Sur+ continuous-corner squircle SVG path.
    Matches the official Apple HIG icon mask (continuous corner radius ~22.37%
    with C2 smooth curvature extension factor 1.528665).
    """
    # Normalized 0..1 continuous squircle constants matching Apple's macOS HIG
    # icon grid (r = 0.225, C2 continuous curvature extension factor ~1.528665).
    s = size
    x0, y0 = x, y
    x1, y1 = x + s, y + s

    c = 0.3439 * s
    h1 = 0.2150 * s
    h2 = 0.1185 * s
    k = 0.0658 * s

    return (
        f"M {x0 + c:.3f},{y0:.3f} "
        f"L {x1 - c:.3f},{y0:.3f} "
        f"C {x1 - h1:.3f},{y0:.3f} {x1 - h2:.3f},{y0:.3f} {x1 - k:.3f},{y0 + k:.3f} "
        f"C {x1:.3f},{y0 + h2:.3f} {x1:.3f},{y0 + h1:.3f} {x1:.3f},{y0 + c:.3f} "
        f"L {x1:.3f},{y1 - c:.3f} "
        f"C {x1:.3f},{y1 - h1:.3f} {x1:.3f},{y1 - h2:.3f} {x1 - k:.3f},{y1 - k:.3f} "
        f"C {x1 - h2:.3f},{y1:.3f} {x1 - h1:.3f},{y1:.3f} {x1 - c:.3f},{y1:.3f} "
        f"L {x0 + c:.3f},{y1:.3f} "
        f"C {x0 + h1:.3f},{y1:.3f} {x0 + h2:.3f},{y1:.3f} {x0 + k:.3f},{y1 - k:.3f} "
        f"C {x0:.3f},{y1 - h2:.3f} {x0:.3f},{y1 - h1:.3f} {x0:.3f},{y1 - c:.3f} "
        f"L {x0:.3f},{y0 + c:.3f} "
        f"C {x0:.3f},{y0 + h1:.3f} {x0:.3f},{y0 + h2:.3f} {x0 + k:.3f},{y0 + k:.3f} "
        f"C {x0 + h2:.3f},{y0:.3f} {x0 + h1:.3f},{y0:.3f} {x0 + c:.3f},{y0:.3f} Z"
    )


def render_apple_squircle_mask(canvas_size: int, box_size: float) -> Image.Image:
    """Render an ultra-clean anti-aliased Apple continuous squircle alpha mask."""
    offset = (canvas_size - box_size) / 2.0
    path_d = apple_squircle_svg_path(offset, offset, box_size)
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{canvas_size}" height="{canvas_size}" '
        f'viewBox="0 0 {canvas_size} {canvas_size}">'
        f'<path d="{path_d}" fill="#FFFFFF"/>'
        f"</svg>"
    )
    png_bytes = cairosvg.svg2png(bytestring=svg.encode("utf-8"))
    return Image.open(io.BytesIO(png_bytes)).convert("RGBA").split()[3]


# ---------------------------------------------------------------------------
# 2. Deliverable 1: macOS Production App Icon from Approved Mockup JPG
# ---------------------------------------------------------------------------

def detect_squircle_bounds(img: Image.Image) -> tuple[int, int, int, int]:
    """
    Detect the exact dark charcoal squircle bounding box inside the studio JPG.
    Returns (left, top, right_exclusive, bottom_exclusive).
    """
    arr = np.array(img.convert("RGB"), dtype=np.float32)
    gray = arr.mean(axis=2)
    # Studio backdrop is ~235-245 (with soft drop shadow ~160-210);
    # the matte charcoal squircle rim drops sharply below 120.
    dark = gray < 120.0
    filled = ndimage.binary_fill_holes(dark)
    labeled, count = ndimage.label(filled)
    if count == 0:
        raise RuntimeError("Could not detect squircle icon bounds in source image.")
    sizes = ndimage.sum(filled, labeled, range(1, count + 1))
    main_mask = labeled == (int(np.argmax(sizes)) + 1)
    ys, xs = np.where(main_mask)
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def build_macos_app_icon(source_jpg: Path, out_dir: Path) -> dict[str, Path]:
    """
    Extract the approved Origami Swallow squircle from the studio JPG, remove
    the studio backdrop completely with an authentic Apple HIG continuous
    squircle alpha mask (824x824 in 1024x1024 -> ~9.8% outer padding + subtle
    native macOS drop shadow), export AppIcon.iconset, compile AppIcon.icns,
    and export siftark-logo-512.png.
    """
    src = Image.open(source_jpg).convert("RGB")
    x0, y0, x1, y1 = detect_squircle_bounds(src)
    w, h = x1 - x0, y1 - y0
    print(f"[AppIcon] Detected squircle bounds: ({x0}, {y0})..({x1}, {y1}) [{w}x{h}]")

    # Inset crop by 2px on each side to eliminate every outer studio-grey
    # anti-aliasing pixel while keeping 100% of the matte charcoal bevel rim.
    inset = 2
    cropped = src.crop((x0 + inset, y0 + inset, x1 - inset, y1 - inset))

    def compose_squircle_icon(
        canvas_size: int,
        squircle_size: int,
        shadow_dy: float,
        shadow_blur: float,
        shadow_alpha: float,
    ) -> Image.Image:
        canvas = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
        mask = render_apple_squircle_mask(canvas_size, float(squircle_size))

        # Subtle native macOS drop shadow (pure dark charcoal, zero edge clipping)
        if shadow_alpha > 0:
            shadow_shape = Image.new("RGBA", (canvas_size, canvas_size), (14, 13, 11, 255))
            shadow_mask = Image.new("L", (canvas_size, canvas_size), 0)
            shadow_mask.paste(mask, (0, int(round(shadow_dy))))
            shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(radius=shadow_blur))
            # Scale shadow opacity cleanly
            sm_arr = np.array(shadow_mask, dtype=np.float32) * shadow_alpha
            shadow_shape.putalpha(Image.fromarray(np.clip(sm_arr, 0, 255).astype(np.uint8)))
            canvas = Image.alpha_composite(canvas, shadow_shape)

        # Resize the cropped squircle artwork with high-quality Lanczos resampling
        # Slightly overscale by 2px so the clean Apple HIG mask trims any residual edge softness
        pad_px = (canvas_size - squircle_size) // 2
        overscan = 2
        art = cropped.resize(
            (squircle_size + overscan * 2, squircle_size + overscan * 2),
            Image.Resampling.LANCZOS,
        )
        # Gentle unsharp micro-crispness to compensate for 620 -> 824 upscale
        art = art.filter(ImageFilter.UnsharpMask(radius=1.1, percent=38, threshold=3))

        icon_layer = Image.new("RGBA", (canvas_size, canvas_size), (0, 0, 0, 0))
        icon_layer.paste(art.convert("RGBA"), (pad_px - overscan, pad_px - overscan))
        icon_layer.putalpha(mask)

        # Verify zero light-grey halo pixels on the outer perimeter of the icon
        arr_icon = np.array(icon_layer)
        solid = arr_icon[:, :, 3] > 20
        eroded = ndimage.binary_erosion(solid, iterations=max(4, canvas_size // 40))
        edge_band = solid & ~eroded
        if edge_band.any():
            max_edge_luma = float(arr_icon[edge_band, :3].mean(axis=1).max())
            print(
                f"[AppIcon] Perimeter max luma ({canvas_size}px): "
                f"{max_edge_luma:.1f} (clean dark rim)"
            )
            if max_edge_luma > 135.0:
                raise RuntimeError(
                    f"Detected bright backdrop leak on icon rim (luma={max_edge_luma:.1f})"
                )

        return Image.alpha_composite(canvas, icon_layer)

    # Apple HIG macOS App Icon: 824x824 squircle inside 1024x1024 (~9.77% padding)
    app_icon_1024 = compose_squircle_icon(
        canvas_size=1024,
        squircle_size=824,
        shadow_dy=12.0,
        shadow_blur=14.0,
        shadow_alpha=0.28,
    )
    app_icon_1024_path = out_dir / "app-icon-1024.png"
    app_icon_1024.save(app_icon_1024_path, "PNG", optimize=True)

    # Export full Apple AppIcon.iconset (10 standard slots)
    iconset_dir = out_dir / "AppIcon.iconset"
    if iconset_dir.exists():
        shutil.rmtree(iconset_dir)
    iconset_dir.mkdir(parents=True, exist_ok=True)

    iconset_specs = [
        ("icon_16x16.png", 16),
        ("icon_16x16@2x.png", 32),
        ("icon_32x32.png", 32),
        ("icon_32x32@2x.png", 64),
        ("icon_128x128.png", 128),
        ("icon_128x128@2x.png", 256),
        ("icon_256x256.png", 256),
        ("icon_256x256@2x.png", 512),
        ("icon_512x512.png", 512),
        ("icon_512x512@2x.png", 1024),
    ]
    for filename, px in iconset_specs:
        out_path = iconset_dir / filename
        if px == 1024:
            app_icon_1024.save(out_path, "PNG", optimize=True)
        else:
            resized = app_icon_1024.resize((px, px), Image.Resampling.LANCZOS)
            resized.save(out_path, "PNG", optimize=True)

    # Compile AppIcon.icns via macOS iconutil
    icns_path = out_dir / "AppIcon.icns"
    if shutil.which("iconutil"):
        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)],
            check=True,
        )
        print(f"[AppIcon] Compiled {icns_path} ({icns_path.stat().st_size:,} bytes)")
    else:
        print("[AppIcon] WARNING: `iconutil` not found; skipped .icns compilation")

    # Export clean transparent-bg siftark-logo-512.png for README & documentation
    # Slightly tighter 6.25% margin (448x448 squircle in 512x512) so it reads boldly inline
    logo_512 = compose_squircle_icon(
        canvas_size=512,
        squircle_size=444,
        shadow_dy=5.0,
        shadow_blur=7.0,
        shadow_alpha=0.22,
    )
    logo_512_path = out_dir / "siftark-logo-512.png"
    logo_512.save(logo_512_path, "PNG", optimize=True)

    return {
        "app_icon_1024": app_icon_1024_path,
        "iconset_dir": iconset_dir,
        "icns": icns_path,
        "logo_512": logo_512_path,
    }


# ---------------------------------------------------------------------------
# 3. Deliverable 2: Hand-Tuned Vector Browser Extension Icon Kit
# ---------------------------------------------------------------------------

def build_swallow_defs(prefix: str = "") -> str:
    """Shared linear gradients & filter defs for the Origami Swallow vector mark."""
    p = prefix
    return f"""
    <linearGradient id="{p}vesselBg" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#2A2724"/>
      <stop offset="48%" stop-color="#1C1A17"/>
      <stop offset="100%" stop-color="#12110F"/>
    </linearGradient>
    <linearGradient id="{p}vesselRim" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#57524C" stop-opacity="0.72"/>
      <stop offset="45%" stop-color="#38342F" stop-opacity="0.45"/>
      <stop offset="100%" stop-color="#2C2925" stop-opacity="0.55"/>
    </linearGradient>
    <linearGradient id="{p}ivoryWing" x1="10%" y1="15%" x2="90%" y2="85%">
      <stop offset="0%" stop-color="#FBF8F1"/>
      <stop offset="100%" stop-color="#ECE4D4"/>
    </linearGradient>
    <linearGradient id="{p}ivoryBack" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#F2EBDC"/>
      <stop offset="100%" stop-color="#DDD4C2"/>
    </linearGradient>
    <linearGradient id="{p}ivoryBright" x1="20%" y1="0%" x2="80%" y2="100%">
      <stop offset="0%" stop-color="#FCF9F3"/>
      <stop offset="100%" stop-color="#F3EDE0"/>
    </linearGradient>
    <linearGradient id="{p}ivoryTorsoMid" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#F5EFE3"/>
      <stop offset="100%" stop-color="#E5DDD0"/>
    </linearGradient>
    <linearGradient id="{p}ivoryNeck" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#EFE8D9"/>
      <stop offset="100%" stop-color="#DED5C4"/>
    </linearGradient>
    <linearGradient id="{p}ivoryHead" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#FAF6ED"/>
      <stop offset="100%" stop-color="#EAE2D2"/>
    </linearGradient>
    <linearGradient id="{p}ivoryBelly" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#F3ECE0"/>
      <stop offset="100%" stop-color="#DFD6C5"/>
    </linearGradient>
    <linearGradient id="{p}ivoryTailLower" x1="50%" y1="0%" x2="30%" y2="100%">
      <stop offset="0%" stop-color="#CFC6B4"/>
      <stop offset="35%" stop-color="#E7DFCE"/>
      <stop offset="100%" stop-color="#EFE8DA"/>
    </linearGradient>
    <linearGradient id="{p}vermilion" x1="30%" y1="0%" x2="65%" y2="100%">
      <stop offset="0%" stop-color="#DF4735"/>
      <stop offset="52%" stop-color="#C93B2B"/>
      <stop offset="100%" stop-color="#A62A1D"/>
    </linearGradient>
"""


def render_swallow_group(
    tx: float,
    ty: float,
    scale: float,
    prefix: str = "",
    bold_vermilion: bool = False,
    shadow: bool = True,
) -> str:
    """
    Emit SVG `<g>` for the Origami Swallow transformed from 0..1000 local space.
    If `bold_vermilion=True`, optically widens the vermilion cinnabar wing fold
    slightly (~12%) so it remains unmistakably visible even at 16x16px.
    """
    parts: list[str] = [f'<g transform="translate({tx:.2f},{ty:.2f}) scale({scale:.6f})">']

    if shadow:
        parts.append(
            f'  <polygon points="{_fmt_pts(SWALLOW_SILHOUETTE)}" '
            f'fill="#070605" fill-opacity="0.42" transform="translate(8,14)"/>'
        )

    for name, pts, fill in SWALLOW_FACETS:
        use_pts = pts
        if bold_vermilion and name == "vermilion-fold":
            # Optically widen the left vertex slightly for 16px toolbar legibility
            use_pts = [(495, 294), (451, 542), (376, 456)]
        elif bold_vermilion and name == "front-wing-main":
            use_pts = [(132, 215), (495, 294), (376, 456)]

        # Apply prefix to url(#...) references
        if prefix and fill.startswith("url(#"):
            fill = f"url(#{prefix}{fill[5:]}"

        # Tiny same-fill stroke prevents anti-aliasing micro-seams between adjacent polygons
        stroke_attr = f'stroke="{fill}" stroke-width="1.2" stroke-linejoin="miter"'
        parts.append(
            f'  <polygon id="{prefix}{name}" points="{_fmt_pts(use_pts)}" '
            f'fill="{fill}" {stroke_attr}/>'
        )

    for (x1, y1), (x2, y2), col, sw in SWALLOW_CREASES:
        parts.append(
            f'  <line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" '
            f'stroke="{col}" stroke-width="{sw:.1f}" stroke-linecap="round" opacity="0.55"/>'
        )

    parts.append("</g>")
    return "\n".join(parts)


def build_extension_icon_svg() -> str:
    """
    Craft razor-sharp hand-tuned `extension-icon.svg` (128x128 viewBox):
    - Full-bleed warm matte charcoal squircle (#1A1816) with crisp subtle inner rim
    - Generously scaled Origami Swallow (~86% visual span) so the silhouette +
      vermilion cinnabar wing fold stay unmistakably sharp even at 16x16px!
    """
    sq_pad = 2.0
    sq_size = 128.0 - sq_pad * 2.0  # 124x124 full-bleed toolbar badge
    outer_path = apple_squircle_svg_path(sq_pad, sq_pad, sq_size)
    inner_rim = apple_squircle_svg_path(sq_pad + 1.5, sq_pad + 1.5, sq_size - 3.0)

    # Scale 0..1000 swallow generously into 128x128 badge (~86% visual span)
    # Swallow raw bounds in 0..1000:
    # x=[132, 868] (center 500, span 736), y=[130, 875] (center 502.5, span 745)
    scale = 0.140
    tx = 64.0 - 500.0 * scale + 0.8  # tiny +0.8px optical centering toward beak
    ty = 64.0 - 502.5 * scale

    swallow_svg = render_swallow_group(
        tx=tx,
        ty=ty,
        scale=scale,
        prefix="ext_",
        bold_vermilion=True,
        shadow=True,
    )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" width="128" height="128" viewBox="0 0 128 128" fill="none">
  <title>Siftark (纸燕) Browser Extension Icon</title>
  <defs>
{build_swallow_defs(prefix="ext_")}
  </defs>

  <!-- Warm matte charcoal Apple-style continuous squircle -->
  <path d="{outer_path}" fill="url(#ext_vesselBg)"/>
  <path d="{inner_rim}" fill="none" stroke="url(#ext_vesselRim)" stroke-width="1.2" opacity="0.68"/>

  <!-- Origami Swallow with Vermilion Cinnabar Wing Fold -->
{swallow_svg}
</svg>
"""


def build_extension_icon_kit(out_dir: Path) -> dict[str, Path]:
    """Write `extension-icon.svg` and render crisp 16/32/48/128 PNGs."""
    svg_text = build_extension_icon_svg()
    svg_path = out_dir / "extension-icon.svg"
    svg_path.write_text(svg_text, encoding="utf-8")

    ext_dir = out_dir / "extension-icons"
    ext_dir.mkdir(parents=True, exist_ok=True)

    outputs: dict[str, Path] = {"svg": svg_path}
    for px in (16, 32, 48, 128):
        # Render via CairoSVG at 4x supersampling for ultra-clean small-size edges,
        # then Lanczos-downsample cleanly (for 128, render 2x -> 128).
        ss = 4 if px <= 48 else 2
        png_bytes = cairosvg.svg2png(
            bytestring=svg_text.encode("utf-8"),
            output_width=px * ss,
            output_height=px * ss,
        )
        im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
        im = im.resize((px, px), Image.Resampling.LANCZOS)
        out_path = ext_dir / f"{px}.png"
        im.save(out_path, "PNG", optimize=True)
        outputs[str(px)] = out_path
        print(f"[Extension] Rendered {out_path} ({px}x{px})")

    return outputs


# ---------------------------------------------------------------------------
# 4. Deliverable 3: Calm Editorial Bilingual GitHub README Hero Banner
# ---------------------------------------------------------------------------

def build_readme_banner_svg() -> str:
    """
    Create a calm archival-editorial bilingual README hero banner (1280x420):
    - Warm archival washi-ivory surface (#F6F2E9) with refined 1px border (#DFD7C6)
      so it reads crisply on BOTH GitHub Light (#FFFFFF) and GitHub Dark (#0D1117)
    - Left anchor: crisp 204x204 Origami Swallow squircle mark with gentle paper lift
    - Right: clean typographic hierarchy ("Siftark · 纸燕" + subtitle + quiet craft tags)
    - Far right background: whisper-faint origami geometric fold lines echoing the swallow
    - Zero AI neon slop!
    """
    # Icon badge placement on left
    icon_x = 96.0
    icon_y = 108.0
    icon_size = 204.0
    icon_outer = apple_squircle_svg_path(icon_x, icon_y, icon_size)
    icon_rim = apple_squircle_svg_path(icon_x + 2.4, icon_y + 2.4, icon_size - 4.8)

    # Swallow inside the 204x204 squircle mark (faithful Scheme A proportions)
    mark_scale = icon_size / 1000.0 * 0.94
    mark_tx = icon_x + icon_size / 2.0 - 500.0 * mark_scale
    mark_ty = icon_y + icon_size / 2.0 - 502.5 * mark_scale
    swallow_mark = render_swallow_group(
        tx=mark_tx,
        ty=mark_ty,
        scale=mark_scale,
        prefix="bnr_",
        bold_vermilion=False,
        shadow=True,
    )

    # Delicate architectural origami echo watermark on far right (clipped to card)
    wm_scale = 0.50
    wm_tx = 925.0
    wm_ty = -36.0
    wm_lines: list[str] = [
        f'<g transform="translate({wm_tx:.1f},{wm_ty:.1f}) scale({wm_scale:.3f})" '
        f'opacity="0.52">'
    ]
    for _, pts, _ in SWALLOW_FACETS:
        wm_lines.append(
            f'  <polygon points="{_fmt_pts(pts)}" fill="#ECE5D6" fill-opacity="0.38" '
            f'stroke="#DDD4C2" stroke-width="2.2" stroke-linejoin="miter"/>'
        )
    # One whisper-soft vermilion crease line echoing the signature fold
    wm_lines.append(
        '  <polygon points="495,300 451,540 390,464" fill="#C93B2B" fill-opacity="0.065" '
        'stroke="#C93B2B" stroke-opacity="0.18" stroke-width="2.0"/>'
    )
    wm_lines.append("</g>")
    watermark_svg = "\n".join(wm_lines)

    # Multi-layer soft vector drop shadow (works identically in CairoSVG and all browsers)
    shadow_layers = []
    for spread, dy, op in [
        (10.0, 12.0, 0.018),
        (7.0, 10.0, 0.024),
        (4.5, 8.0, 0.030),
        (2.5, 6.0, 0.036),
        (1.0, 4.0, 0.042),
        (-0.5, 2.5, 0.048),
    ]:
        sp = apple_squircle_svg_path(
            icon_x - spread, icon_y + dy - spread * 0.65, icon_size + spread * 2.0
        )
        shadow_layers.append(f'  <path d="{sp}" fill="#1A1816" fill-opacity="{op:.3f}"/>')
    icon_shadow_svg = "\n".join(shadow_layers)

    eyebrow_text = (
        "LOCAL-FIRST&#160;&#160;·&#160;&#160;MACOS NATIVE"
        "&#160;&#160;·&#160;&#160;APACHE-2.0"
    )
    subtitle_text = "Local-First Native AI Knowledge Vault &amp; MCP Memory for macOS"
    tags_text = (
        'Rust + GPUI&#160;&#160;&#160;<tspan fill="#C93B2B">·</tspan>'
        "&#160;&#160;&#160;Hybrid Semantic Search&#160;&#160;&#160;"
        '<tspan fill="#C93B2B">·</tspan>&#160;&#160;&#160;'
        'Grounded Citations&#160;&#160;&#160;<tspan fill="#C93B2B">·</tspan>'
        "&#160;&#160;&#160;Human-in-the-Loop MCP"
    )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg"
     width="1280" height="420" viewBox="0 0 1280 420" fill="none">
  <title>Siftark · 纸燕 — {subtitle_text}</title>
  <defs>
    <linearGradient id="paperBg" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#F8F5EE"/>
      <stop offset="55%" stop-color="#F4EFE4"/>
      <stop offset="100%" stop-color="#EDE6D8"/>
    </linearGradient>
    <linearGradient id="ruleFade" x1="0%" y1="0%" x2="100%" y2="0%">
      <stop offset="0%" stop-color="#CFC6B4" stop-opacity="0.95"/>
      <stop offset="72%" stop-color="#CFC6B4" stop-opacity="0.50"/>
      <stop offset="100%" stop-color="#CFC6B4" stop-opacity="0.0"/>
    </linearGradient>
    <clipPath id="bannerClip">
      <rect x="1" y="1" width="1278" height="418" rx="18"/>
    </clipPath>
{build_swallow_defs(prefix="bnr_")}
  </defs>

  <!-- Warm archival ivory card canvas -->
  <g clip-path="url(#bannerClip)">
    <rect x="0" y="0" width="1280" height="420" fill="url(#paperBg)"/>

    <!-- Subtle editorial architectural fold lines -->
    <line x1="0" y1="54" x2="1280" y2="54" stroke="#E5DEC9" stroke-width="1" opacity="0.55"/>
    <line x1="0" y1="366" x2="1280" y2="366" stroke="#E5DEC9" stroke-width="1" opacity="0.55"/>
    <line x1="888" y1="0" x2="1084" y2="420" stroke="#E2DAC8" stroke-width="1" opacity="0.55"/>
    <line x1="992" y1="0" x2="778" y2="420" stroke="#E2DAC8" stroke-width="1" opacity="0.35"/>

    <!-- Whisper-faint geometric Origami Swallow echo on right -->
{watermark_svg}
  </g>

  <!-- Crisp 1px archival border (keeps edges clear on both GitHub Light & Dark) -->
  <rect x="1" y="1" width="1278" height="418" rx="18"
        fill="none" stroke="#DDD4C2" stroke-width="1.5"/>

  <!-- Left Anchor: Origami Swallow macOS Squircle Mark -->
{icon_shadow_svg}
  <g>
    <path d="{icon_outer}" fill="url(#bnr_vesselBg)"/>
    <path d="{icon_rim}" fill="none" stroke="url(#bnr_vesselRim)" stroke-width="1.8"/>
{swallow_mark}
  </g>

  <!-- Right: Calm Bilingual Editorial Typography -->
  <!-- Eyebrow -->
  <rect x="356" y="120" width="8" height="8" rx="1.2" fill="#C93B2B"/>
  <text x="376" y="129" font-family="Avenir Next, Helvetica Neue, sans-serif"
        font-size="13" font-weight="600" letter-spacing="2.4"
        fill="#777065">{eyebrow_text}</text>

  <!-- Primary Lockup: Siftark · 纸燕 -->
  <text x="354" y="210" font-family="Avenir Next, Helvetica Neue, sans-serif"
        font-size="68" font-weight="600" letter-spacing="-1.2"
        fill="#1A1816">Siftark</text>
  <circle cx="596" cy="186" r="5" fill="#C93B2B"/>
  <text x="622" y="208" font-family="Songti SC, Noto Serif SC, serif"
        font-size="64" font-weight="700" letter-spacing="4"
        fill="#1A1816">纸燕</text>

  <!-- Crisp Subtitle -->
  <text x="356" y="258" font-family="Avenir Next, Helvetica Neue, sans-serif"
        font-size="22.5" font-weight="500" fill="#46413A">{subtitle_text}</text>

  <!-- Editorial Hairline Divider -->
  <rect x="356" y="286" width="600" height="1.2" fill="url(#ruleFade)"/>

  <!-- Understated Architecture & Trust Signals -->
  <text x="356" y="318" font-family="Avenir Next, Helvetica Neue, sans-serif"
        font-size="14.5" font-weight="500" letter-spacing="0.3"
        fill="#6F685E">{tags_text}</text>
</svg>
"""


def build_readme_banner(out_dir: Path) -> dict[str, Path]:
    """Write `readme-banner.svg` and render crisp 1280x420 `readme-banner.png`."""
    svg_text = build_readme_banner_svg()
    svg_path = out_dir / "readme-banner.svg"
    svg_path.write_text(svg_text, encoding="utf-8")

    # 2x supersampled CairoSVG rasterization -> crisp Lanczos downscale to 1280x420
    png_bytes = cairosvg.svg2png(
        bytestring=svg_text.encode("utf-8"),
        output_width=2560,
        output_height=840,
    )
    im = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    im = im.resize((1280, 420), Image.Resampling.LANCZOS)
    png_path = out_dir / "readme-banner.png"
    im.save(png_path, "PNG", optimize=True)
    print(f"[Banner] Rendered {png_path} (1280x420)")
    return {"svg": svg_path, "png": png_path}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Build Siftark (纸燕) macOS AppIcon, Browser Extension icons, and README banner."
        )
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Path to the approved Scheme A Origami Swallow JPG mockup.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Output directory for generated brand assets (default: script directory).",
    )
    args = parser.parse_args()
    out_dir: Path = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.source is not None:
        source_jpg = args.source.resolve()
        if not source_jpg.exists():
            raise FileNotFoundError(f"Source JPG not found: {source_jpg}")
        build_macos_app_icon(source_jpg, out_dir)
    else:
        print("[AppIcon] No --source JPG provided; skipping macOS AppIcon extraction.")

    build_extension_icon_kit(out_dir)
    build_readme_banner(out_dir)
    print(f"[Done] All Siftark brand assets written to: {out_dir}")


if __name__ == "__main__":
    main()
