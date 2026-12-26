"""Spatial patch geometry, adaptive box extraction, letterbox projection, and affine calibration."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image
from torchvision import transforms

IMAGENET_MEAN: tuple[float, float, float] = (0.485, 0.456, 0.406)
IMAGENET_STD: tuple[float, float, float] = (0.229, 0.224, 0.225)
PLANTDINO_MEAN: tuple[float, float, float] = (0.442, 0.469, 0.326)
PLANTDINO_STD: tuple[float, float, float] = (0.235, 0.221, 0.232)
LETTERBOX_FILL: tuple[int, int, int] = (124, 116, 104)

_NEIGHBORS_8: tuple[tuple[int, int], ...] = (
    (-1, -1),
    (-1, 0),
    (-1, 1),
    (0, -1),
    (0, 1),
    (1, -1),
    (1, 0),
    (1, 1),
)


def pad_to_square(image: Image.Image) -> Image.Image:
    rgb = image.convert("RGB")
    w, h = rgb.size
    if w == h:
        return rgb
    side = max(w, h)
    canvas = Image.new("RGB", (side, side), LETTERBOX_FILL)
    canvas.paste(rgb, ((side - w) // 2, (side - h) // 2))
    return canvas


def make_transform(
    image_size: int = 518,
    *,
    mean: tuple[float, float, float] = IMAGENET_MEAN,
    std: tuple[float, float, float] = IMAGENET_STD,
) -> transforms.Compose:
    resize = transforms.Resize((image_size, image_size), transforms.InterpolationMode.BICUBIC)
    return transforms.Compose([resize, transforms.ToTensor(), transforms.Normalize(mean, std)])


def multiscale_boxes(
    width: int, height: int, grid_rc: tuple[int, int] = (3, 3), overlap: float = 0.20
) -> list[tuple[int, int, int, int]]:
    """Return whole-image box followed by overlapping grid tiles covering every pixel."""
    rows, cols = grid_rc
    boxes: list[tuple[int, int, int, int]] = [(0, 0, width, height)]
    if rows <= 1 and cols <= 1:
        return boxes
    step_x = width / (cols - overlap * (cols - 1)) if cols > 1 else float(width)
    step_y = height / (rows - overlap * (rows - 1)) if rows > 1 else float(height)
    stride_x = step_x * (1.0 - overlap)
    stride_y = step_y * (1.0 - overlap)
    for r in range(rows):
        for c in range(cols):
            x1 = max(0, min(width - 1, round(c * stride_x)))
            y1 = max(0, min(height - 1, round(r * stride_y)))
            x2 = min(width, max(x1 + 1, round(x1 + step_x)))
            y2 = min(height, max(y1 + 1, round(y1 + step_y)))
            boxes.append((x1, y1, x2, y2))
    return boxes


def smooth_patch_grid(grid: np.ndarray, kernel_size: int = 3) -> np.ndarray:
    """Apply centered smoothing with replicate padding to preserve negative boundary logits."""
    arr = np.asarray(grid, dtype=np.float32)
    if kernel_size <= 1 or arr.size == 0:
        return arr
    t = torch.from_numpy(arr)[None, None]
    if kernel_size == 3:
        k = (
            torch.tensor([[1.0, 2.0, 1.0], [2.0, 4.0, 2.0], [1.0, 2.0, 1.0]], dtype=torch.float32)
            / 16.0
        )
        padded = F.pad(t, (1, 1, 1, 1), mode="replicate")
        return F.conv2d(padded, k[None, None], padding=0)[0, 0].numpy()
    pad_lo = (kernel_size - 1) // 2
    pad_hi = kernel_size - 1 - pad_lo
    padded = F.pad(t, (pad_lo, pad_hi, pad_lo, pad_hi), mode="replicate")
    return F.avg_pool2d(padded, kernel_size=kernel_size, stride=1, padding=0)[0, 0].numpy()


def _unpad_norm_xy(
    nx: float, ny: float, bw: int, bh: int, *, padded_square: bool
) -> tuple[float, float]:
    if padded_square and bw != bh:
        side = max(bw, bh)
        pad_x = (side - bw) / 2.0 / side
        pad_y = (side - bh) / 2.0 / side
        nx = float(np.clip((nx - pad_x) / (bw / side), 0.0, 1.0))
        ny = float(np.clip((ny - pad_y) / (bh / side), 0.0, 1.0))
    return nx, ny


def map_patch_peak_to_image(
    grid: np.ndarray,
    crop_box: tuple[int, int, int, int],
    image_size: tuple[int, int],
    *,
    smooth_kernel: int = 3,
    padded_square: bool = True,
) -> tuple[float, float]:
    """Map peak location in a 2D patch grid back to normalized (x, y) on the full image."""
    gh, gw = grid.shape
    smoothed = smooth_patch_grid(grid, kernel_size=smooth_kernel)
    ry, rx = divmod(int(np.argmax(smoothed)), gw)
    bx1, by1, bx2, by2 = crop_box
    bw, bh = max(1, bx2 - bx1), max(1, by2 - by1)
    nx, ny = _unpad_norm_xy((rx + 0.5) / gw, (ry + 0.5) / gh, bw, bh, padded_square=padded_square)
    img_w, img_h = max(1, image_size[0]), max(1, image_size[1])
    full_x = float(np.clip((bx1 + nx * bw) / img_w, 0.0, 1.0))
    full_y = float(np.clip((by1 + ny * bh) / img_h, 0.0, 1.0))
    return full_x, full_y


def _flood_component(
    active: np.ndarray, visited: np.ndarray, smoothed: np.ndarray, start_r: int, start_c: int
) -> tuple[int, int, int, int, float]:
    gh, gw = active.shape
    stack = [(start_r, start_c)]
    visited[start_r, start_c] = True
    r0, c0, r1, c1 = start_r, start_c, start_r + 1, start_c + 1
    peak = float(smoothed[start_r, start_c])
    while stack:
        cr, cc = stack.pop()
        r0, c0 = min(r0, cr), min(c0, cc)
        r1, c1 = max(r1, cr + 1), max(c1, cc + 1)
        peak = max(peak, float(smoothed[cr, cc]))
        for dr, dc in _NEIGHBORS_8:
            nr, nc = cr + dr, cc + dc
            if 0 <= nr < gh and 0 <= nc < gw and active[nr, nc] and not visited[nr, nc]:
                visited[nr, nc] = True
                stack.append((nr, nc))
    return r0, c0, r1, c1, peak


def _connected_patch_spans(
    active: np.ndarray, smoothed: np.ndarray
) -> list[tuple[int, int, int, int, float]]:
    visited = np.zeros_like(active, dtype=np.bool_)
    coords = np.argwhere(active)
    spans: list[tuple[int, int, int, int, float]] = []
    for pos in coords:
        r, c = int(pos[0]), int(pos[1])
        if not visited[r, c]:
            spans.append(_flood_component(active, visited, smoothed, r, c))
    spans.sort(key=lambda item: -item[4])
    return spans


def extract_heatmap_boxes(
    grid: np.ndarray,
    crop_box: tuple[int, int, int, int],
    image_size: tuple[int, int],
    *,
    smooth_kernel: int = 3,
    min_logit: float = 1.0,
    delta_from_peak: float = 2.5,
    max_boxes: int = 4,
    padded_square: bool = True,
) -> list[tuple[int, int, int, int, float]]:
    """Extract variable-aspect-ratio (x1, y1, x2, y2, score) pixel boxes from a 2D patch grid."""
    gh, gw = grid.shape
    smoothed = smooth_patch_grid(grid, kernel_size=smooth_kernel)
    peak = float(smoothed.max())
    if peak < min_logit:
        return []
    thresh = max(min_logit, peak - delta_from_peak)
    spans = _connected_patch_spans(smoothed >= thresh, smoothed)[:max_boxes]
    bx1, by1, bx2, by2 = crop_box
    bw, bh = max(1, bx2 - bx1), max(1, by2 - by1)
    iw, ih = max(1, image_size[0]), max(1, image_size[1])
    out: list[tuple[int, int, int, int, float]] = []
    for r0, c0, r1, c1, score in spans:
        nx1, ny1 = _unpad_norm_xy(c0 / gw, r0 / gh, bw, bh, padded_square=padded_square)
        nx2, ny2 = _unpad_norm_xy(c1 / gw, r1 / gh, bw, bh, padded_square=padded_square)
        x1 = max(0, min(iw - 1, round(bx1 + nx1 * bw)))
        y1 = max(0, min(ih - 1, round(by1 + ny1 * bh)))
        x2 = max(x1 + 1, min(iw, round(bx1 + nx2 * bw)))
        y2 = max(y1 + 1, min(ih, round(by1 + ny2 * bh)))
        out.append((x1, y1, x2, y2, round(score, 4)))
    return out


def extract_peak_crop(
    image: Image.Image,
    peak_xy: tuple[float, float],
    *,
    crop_fraction: float = 0.28,
    min_side: int = 160,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Crop a native-resolution square window centered on normalized `peak_xy`."""
    w, h = image.size
    side = min(w, h, max(min_side, round(min(w, h) * crop_fraction)))
    px, py = peak_xy[0] * w, peak_xy[1] * h
    x1 = max(0, min(w - side, round(px - side / 2.0)))
    y1 = max(0, min(h - side, round(py - side / 2.0)))
    x2, y2 = min(w, x1 + side), min(h, y1 + side)
    return image.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


def fit_temperatures(val_logits: np.ndarray, val_targets: np.ndarray) -> np.ndarray:
    """Fit per-class scalar temperature T > 0 minimizing binary cross-entropy on validation."""
    n_classes = val_logits.shape[1]
    temps = np.ones(n_classes, dtype=np.float32)
    grid = np.geomspace(0.25, 6.0, 80)
    for c in range(n_classes):
        z = val_logits[:, c].astype(np.float64)
        y = val_targets[:, c].astype(np.float64)
        if y.sum() == 0 or y.sum() == len(y):
            continue
        scaled = np.clip(z[None, :] / grid[:, None], -40.0, 40.0)
        nlls = np.mean(np.log1p(np.exp(scaled)) - y[None, :] * scaled, axis=1)
        temps[c] = float(grid[int(np.argmin(nlls))])
    return temps


def _grid_best_shift_temp(
    z: np.ndarray, y: np.ndarray, shifts: np.ndarray, temps: np.ndarray
) -> tuple[float, float]:
    scaled = np.clip((z[None, None, :] - shifts[:, None, None]) / temps[None, :, None], -40.0, 40.0)
    nll = np.mean(np.log1p(np.exp(scaled)) - y[None, None, :] * scaled, axis=2)
    reg = 1e-4 * (shifts[:, None] ** 2)
    si, ti = divmod(int(np.argmin(nll + reg)), len(temps))
    return float(shifts[si]), float(temps[ti])


def fit_affine_calibration(
    val_logits: np.ndarray, val_targets: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Fit monotonic per-class (shift, temperature > 0) for multi-tile cluttered calibration."""
    n_classes = val_logits.shape[1]
    shifts = np.zeros(n_classes, dtype=np.float32)
    temps = np.ones(n_classes, dtype=np.float32)
    s_coarse = np.linspace(-6.0, 10.0, 65)
    t_coarse = np.geomspace(0.25, 6.0, 45)
    for c in range(n_classes):
        z = val_logits[:, c].astype(np.float64)
        y = val_targets[:, c].astype(np.float64)
        if y.sum() == 0 or y.sum() == len(y):
            continue
        bs, bt = _grid_best_shift_temp(z, y, s_coarse, t_coarse)
        s_fine = np.linspace(bs - 0.35, bs + 0.35, 21)
        t_fine = np.geomspace(max(0.20, bt * 0.80), min(8.0, bt * 1.25), 21)
        bs, bt = _grid_best_shift_temp(z, y, s_fine, t_fine)
        shifts[c], temps[c] = bs, bt
    return shifts, temps


def apply_temperature(
    logits: np.ndarray,
    temperatures: Sequence[float] | np.ndarray,
    *,
    shifts: Sequence[float] | np.ndarray | None = None,
) -> np.ndarray:
    arr = np.asarray(logits, dtype=np.float32)
    if shifts is not None:
        arr = arr - np.asarray(shifts, dtype=np.float32).reshape(1, -1)
    t = np.asarray(temperatures, dtype=np.float32).reshape(1, -1)
    scaled = np.clip(arr / np.maximum(t, 1e-4), -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-scaled))
