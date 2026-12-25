"""Spatial patch geometry, letterbox coordinate back-projection, and temperature calibration."""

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
    """Apply centered Gaussian smoothing to suppress isolated patch spikes without tie bias."""
    arr = np.asarray(grid, dtype=np.float32)
    if kernel_size <= 1:
        return arr
    t = torch.from_numpy(arr)[None, None]
    if kernel_size == 3:
        k = (
            torch.tensor([[1.0, 2.0, 1.0], [2.0, 4.0, 2.0], [1.0, 2.0, 1.0]], dtype=torch.float32)
            / 16.0
        )
        return F.conv2d(t, k[None, None], padding=1)[0, 0].numpy()
    pad = kernel_size // 2
    return F.avg_pool2d(t, kernel_size=kernel_size, stride=1, padding=pad)[0, 0].numpy()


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
    nx, ny = (rx + 0.5) / gw, (ry + 0.5) / gh
    bx1, by1, bx2, by2 = crop_box
    bw, bh = max(1, bx2 - bx1), max(1, by2 - by1)
    if padded_square and bw != bh:
        side = max(bw, bh)
        pad_x = (side - bw) / 2.0 / side
        pad_y = (side - bh) / 2.0 / side
        nx = float(np.clip((nx - pad_x) / (bw / side), 0.0, 1.0))
        ny = float(np.clip((ny - pad_y) / (bh / side), 0.0, 1.0))
    img_w, img_h = max(1, image_size[0]), max(1, image_size[1])
    full_x = float(np.clip((bx1 + nx * bw) / img_w, 0.0, 1.0))
    full_y = float(np.clip((by1 + ny * bh) / img_h, 0.0, 1.0))
    return full_x, full_y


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
        best_t, best_nll = 1.0, float("inf")
        for t in grid:
            scaled = np.clip(z / t, -40.0, 40.0)
            nll = float(np.mean(np.log1p(np.exp(scaled)) - y * scaled))
            if nll < best_nll:
                best_nll, best_t = nll, float(t)
        temps[c] = best_t
    return temps


def apply_temperature(logits: np.ndarray, temperatures: Sequence[float] | np.ndarray) -> np.ndarray:
    t = np.asarray(temperatures, dtype=np.float32).reshape(1, -1)
    scaled = np.clip(np.asarray(logits, dtype=np.float32) / np.maximum(t, 1e-4), -40.0, 40.0)
    return 1.0 / (1.0 + np.exp(-scaled))
