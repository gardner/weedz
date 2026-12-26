"""Render visual inspection contact sheets with dense spatial heatmaps and boxes."""

from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw


def _resize_heatmap_to_view(
    heatmap_2d: np.ndarray,
    orig_size: tuple[int, int],
    out_size: tuple[int, int],
    *,
    padded_square: bool,
) -> np.ndarray:
    hm = np.asarray(heatmap_2d, dtype=np.float32)
    orig_w, orig_h = max(1, orig_size[0]), max(1, orig_size[1])
    w, h = out_size
    hm_f = Image.fromarray(hm)
    if padded_square and orig_w != orig_h:
        side_px = max(w, h) * 2
        sq = hm_f.resize((side_px, side_px), Image.Resampling.BILINEAR)
        side_orig = max(orig_w, orig_h)
        cw = max(1, round(side_px * orig_w / side_orig))
        ch = max(1, round(side_px * orig_h / side_orig))
        ox, oy = (side_px - cw) // 2, (side_px - ch) // 2
        hm_f = sq.crop((ox, oy, ox + cw, oy + ch))
    view = np.asarray(hm_f.resize((w, h), Image.Resampling.BILINEAR), dtype=np.float32)
    v_min, v_max = float(view.min()), float(view.max())
    norm = (view - v_min) / max(1e-6, v_max - v_min)
    return np.clip((norm - 0.35) / 0.65, 0.0, 1.0)


def overlay_heatmap(
    image: Image.Image,
    heatmap_2d: np.ndarray,
    *,
    peak_xy: tuple[float, float] | None = None,
    gt_box: list[float] | None = None,
    pred_box: list[float] | None = None,
    title: str = "",
    size: tuple[int, int] = (384, 300),
    padded_square: bool = True,
) -> Image.Image:
    """Resize image, blend an unpadded red-yellow spatial logit heatmap, and draw boxes/title."""
    base = image.convert("RGB").resize(size, Image.Resampling.BICUBIC)
    w, h = size
    hm_arr = _resize_heatmap_to_view(heatmap_2d, image.size, size, padded_square=padded_square)

    # Simple warm fire colormap (red -> orange -> yellow)
    r = np.clip(hm_arr * 2.0, 0.0, 1.0) * 255.0
    g = np.clip((hm_arr - 0.35) * 1.8, 0.0, 1.0) * 255.0
    b = np.zeros_like(r)
    heat_rgb = np.stack([r, g, b], axis=-1)
    base_arr = np.asarray(base, dtype=np.float32)
    alpha = (hm_arr * 0.55)[..., None]
    blended = np.clip(base_arr * (1.0 - alpha) + heat_rgb * alpha, 0, 255).astype(np.uint8)
    canvas = Image.new("RGB", (w, h + 30), (20, 22, 26))
    canvas.paste(Image.fromarray(blended), (0, 30))

    draw = ImageDraw.Draw(canvas)
    if gt_box is not None:
        x1, y1, x2, y2 = gt_box[0] * w, gt_box[1] * h + 30, gt_box[2] * w, gt_box[3] * h + 30
        draw.rectangle([x1, y1, x2, y2], outline=(50, 255, 110), width=3)
    if pred_box is not None:
        x1, y1, x2, y2 = (
            pred_box[0] * w,
            pred_box[1] * h + 30,
            pred_box[2] * w,
            pred_box[3] * h + 30,
        )
        draw.rectangle([x1, y1, x2, y2], outline=(255, 220, 40), width=2)
    if peak_xy is not None:
        px, py = peak_xy[0] * w, peak_xy[1] * h + 30
        draw.ellipse([px - 6, py - 6, px + 6, py + 6], outline=(255, 60, 60), width=3)
    draw.text((8, 7), title[:58], fill=(240, 244, 248))
    return canvas


def save_contact_sheet(tiles: list[Image.Image], out_path: Path, cols: int = 4) -> None:
    if not tiles:
        return
    tw, th = tiles[0].size
    rows = (len(tiles) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tw + (cols + 1) * 6, rows * th + (rows + 1) * 6), (12, 14, 18))
    for i, tile in enumerate(tiles):
        r, c = divmod(i, cols)
        sheet.paste(tile, (6 + c * (tw + 6), 6 + r * (th + 6)))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=92)


def make_peak_box(px: float, py: float, half_side: float = 0.14) -> list[float]:
    return [
        max(0.0, px - half_side),
        max(0.0, py - half_side),
        min(1.0, px + half_side),
        min(1.0, py + half_side),
    ]
