"""Shared data, compositing, Danish scoring, and contact-sheet helpers for v6 GPU scripts."""

from __future__ import annotations

import io
import json
import random
from collections import Counter
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image, ImageDraw, ImageEnhance, ImageFile, ImageFilter, ImageOps
from sklearn.metrics import average_precision_score, roc_auc_score
from torch.utils.data import Dataset

from research.gpu_experiments.metrics import recall_at_fpr
from research.gpu_experiments.visualize import overlay_heatmap, save_contact_sheet
from weedz.classification.nz_screener import NZ_15_WATCHLIST, NZ_65_CLASSES
from weedz.classification.patch_geometry import (
    extract_peak_crop,
    make_transform,
    map_patch_peak_to_image,
    multiscale_boxes,
    pad_to_square,
    smooth_patch_grid,
)
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.review_export import finding_export_rank_key
from weedz.classification.screener_cli import build_backbone_for_config
from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    extract_tight_and_context_crops,
)


def allow_truncated_images() -> None:
    """Opt in to Pillow truncated-JPEG loading only inside standalone GPU CLI entrypoints."""
    ImageFile.LOAD_TRUNCATED_IMAGES = True


SIGLIP2_WEIGHTS = Path(
    "/home/gardner/.cache/huggingface/hub/models--google--siglip2-so400m-patch14-384/"
    "snapshots/e8e487298228002f3d8a82e0cd5c8ea9c567f57f/model.safetensors"
)

CLS_TO_IDX_65: dict[str, int] = {c: i for i, c in enumerate(NZ_65_CLASSES)}
N_CLASSES_65: int = len(NZ_65_CLASSES)

FERN_CLASSES: frozenset[str] = frozenset(
    {
        "Blechnum novae-zelandiae",
        "Blechnum discolor",
        "Asplenium bulbiferum",
        "Asplenium flaccidum",
        "Polystichum vestitum",
        "Microsorum pustulatum",
        "Dicksonia squarrosa",
        "Pteridium esculentum",
    }
)

PLANTCLEF_KNOWN_65: dict[str, list[str]] = {
    "Clematis vitalba": ["Clematis vitalba"],
    "Cortaderia selloana": ["Cortaderia selloana"],
    "Ulex europaeus": ["Ulex europaeus"],
    "Cytisus scoparius": ["Cytisus scoparius"],
    "Tradescantia fluminensis": ["Tradescantia fluminensis"],
    "Lonicera japonica": ["Lonicera japonica"],
    "Lupinus polyphyllus": ["Lupinus polyphyllus"],
    "Lotus pedunculatus": ["Lotus pedunculatus"],
    "Hypochaeris radicata": ["Hypochaeris radicata"],
    "Oxalis pes-caprae": ["Oxalis pes-caprae"],
    "Pteridium esculentum": ["Pteridium aquilinum", "Pteridium esculentum"],
    "Asplenium flaccidum": ["Asplenium"],
    "Asplenium bulbiferum": ["Asplenium"],
    "Polystichum vestitum": ["Polystichum"],
    "Juncus": ["Juncus effusus", "Juncus conglomeratus"],
}


def load_rgb(path: Path) -> Image.Image:
    """Open an image path with EXIF transpose and convert to RGB."""
    with Image.open(path) as im:
        return ImageOps.exif_transpose(im).convert("RGB")


def make_label_vec_65(class_key: str) -> np.ndarray:
    """Build a 65-class one-hot target vector (all zeros for non-plant negatives)."""
    y = np.zeros(N_CLASSES_65, dtype=np.float32)
    idx = CLS_TO_IDX_65.get(class_key)
    if idx is not None:
        y[idx] = 1.0
    return y


def mask_to_grid(mask_hw: np.ndarray, grid_size: int) -> np.ndarray:
    """Pad an alpha mask identically to `pad_to_square` and average-pool to `grid_size^2`."""
    h, w = mask_hw.shape
    side = max(w, h)
    sq = np.zeros((side, side), dtype=np.float32)
    oy, ox = (side - h) // 2, (side - w) // 2
    sq[oy : oy + h, ox : ox + w] = mask_hw
    pooled = F.adaptive_avg_pool2d(torch.from_numpy(sq)[None, None], (grid_size, grid_size))
    return pooled[0, 0].numpy().reshape(-1)


def _load_or_radial_alpha(
    fg: Image.Image, mask_path: Path | None
) -> tuple[Image.Image, Image.Image]:
    if mask_path is not None and mask_path.exists():
        with Image.open(mask_path) as m_im:
            alpha = m_im.convert("L")
        if alpha.size != fg.size:
            alpha = alpha.resize(fg.size, Image.Resampling.BILINEAR)
        mask_u8 = ((np.asarray(alpha) > 40) * 255).astype(np.uint8)
        bbox = Image.fromarray(mask_u8, mode="L").getbbox()
        if bbox is not None and (bbox[2] - bbox[0]) > 24 and (bbox[3] - bbox[1]) > 24:
            return fg.crop(bbox), alpha.crop(bbox)
        return fg, alpha
    fw, fh = fg.size
    yy, xx = np.mgrid[0:fh, 0:fw].astype(np.float32)
    nx = (xx - fw / 2.0) / max(1.0, fw / 2.0)
    ny = (yy - fh / 2.0) / max(1.0, fh / 2.0)
    a = np.clip((1.0 - np.sqrt(nx * nx + ny * ny)) / 0.35, 0.0, 1.0)
    return fg, Image.fromarray((a * 255).astype(np.uint8), mode="L")


def paste_sam2_cutout(
    bg_im: Image.Image,
    fg_im: Image.Image,
    mask_path: Path | None,
    rng: random.Random,
    linear_scale: float,
) -> tuple[Image.Image, np.ndarray]:
    """Paste an alpha-matted SAM 2.1 plant cutout onto `bg_im` and return `(composite, mask_hw)`."""
    bg = bg_im.convert("RGB").copy()
    bw, bh = bg.size
    fg, alpha = _load_or_radial_alpha(fg_im.convert("RGB"), mask_path)
    if rng.random() < 0.5:
        fg, alpha = ImageOps.mirror(fg), ImageOps.mirror(alpha)

    fw, fh = fg.size
    target_side = max(32, int(min(bw, bh) * linear_scale))
    aspect = fw / max(1, fh)
    if aspect >= 1.0:
        pw = min(int(bw * 0.72), target_side)
        ph = max(28, int(pw / aspect))
    else:
        ph = min(int(bh * 0.72), target_side)
        pw = max(28, int(ph * aspect))

    fg = fg.resize((pw, ph), Image.Resampling.BICUBIC)
    alpha = alpha.resize((pw, ph), Image.Resampling.BILINEAR)
    if rng.random() < 0.85:
        fg = fg.filter(ImageFilter.GaussianBlur(radius=rng.uniform(0.2, 1.1)))
    fg = ImageEnhance.Brightness(fg).enhance(rng.uniform(0.80, 1.16))
    fg = ImageEnhance.Color(fg).enhance(rng.uniform(0.82, 1.15))

    px = rng.randint(0, max(0, bw - pw))
    py = rng.randint(0, max(0, bh - ph))
    bg.paste(fg, (px, py), alpha)
    full_mask = Image.new("L", (bw, bh), 0)
    full_mask.paste(alpha, (px, py))
    return bg, np.asarray(full_mask, dtype=np.float32) / 255.0


def degrade_optical(im: Image.Image, rng: random.Random) -> Image.Image:
    """Simulate trail-camera and roadside optical artifacts (dappled shade, blur, JPEG)."""
    out = im
    if rng.random() < 0.30:
        overlay = Image.new("L", out.size, 255)
        draw = ImageDraw.Draw(overlay)
        w, h = out.size
        for _ in range(rng.randint(1, 3)):
            x0, y0 = rng.randint(0, w), rng.randint(0, h)
            x1 = min(w, x0 + rng.randint(w // 6, w // 2))
            y1 = min(h, y0 + rng.randint(h // 6, h // 2))
            draw.rectangle([x0, y0, x1, y1], fill=rng.randint(135, 205))
        overlay = overlay.filter(ImageFilter.GaussianBlur(radius=max(4, min(w, h) // 24)))
        dark = ImageEnhance.Brightness(out).enhance(0.55)
        out = Image.composite(out, dark, overlay)
    if rng.random() < 0.28:
        out = out.filter(ImageFilter.GaussianBlur(radius=rng.uniform(0.35, 1.35)))
    if rng.random() < 0.40:
        buf = io.BytesIO()
        out.save(buf, format="JPEG", quality=rng.randint(38, 76))
        buf.seek(0)
        with Image.open(buf) as jpg:
            out = jpg.convert("RGB")
    return out


def load_saved_detector(model_dir: Path, device: str) -> PatchMilDetector:
    """Load a saved PatchMilDetector checkpoint and its matching ViT backbone."""
    manifest = json.loads((model_dir / "manifest.json").read_text(encoding="utf-8"))
    cfg = PatchMilConfig.from_dict(manifest["config"])
    vit = build_backbone_for_config(cfg)
    return PatchMilDetector.from_saved(model_dir, vit=vit, device=device)


class SingleImageDataset(Dataset[torch.Tensor]):
    def __init__(
        self,
        paths: list[Path],
        image_size: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
    ) -> None:
        self.paths = paths
        self.tf = make_transform(image_size, mean=mean, std=std)

    def __len__(self) -> int:
        return len(self.paths)

    def __getitem__(self, idx: int) -> torch.Tensor:
        return cast(torch.Tensor, self.tf(pad_to_square(load_rgb(self.paths[idx]))))


class BatchMultiscaleDataset(Dataset[tuple[torch.Tensor, torch.Tensor, torch.Tensor]]):
    def __init__(
        self,
        paths: list[Path],
        image_size: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        grid_rc: tuple[int, int],
    ) -> None:
        self.paths = paths
        self.grid_rc = grid_rc
        self.tf = make_transform(image_size, mean=mean, std=std)

    def __len__(self) -> int:
        return len(self.paths)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
        im = load_rgb(self.paths[idx])
        boxes = multiscale_boxes(im.width, im.height, grid_rc=self.grid_rc, overlap=0.20)
        views = torch.stack([cast(torch.Tensor, self.tf(pad_to_square(im.crop(b)))) for b in boxes])
        return (
            views,
            torch.tensor(boxes, dtype=torch.int32),
            torch.tensor(im.size, dtype=torch.int32),
        )


def danish_ground_truth(rows: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    y_broom = np.array(["Cytisus scoparius" in r["labels"] for r in rows], dtype=np.int32)
    y_lupin = np.array(["Lupinus polyphyllus" in r["labels"] for r in rows], dtype=np.int32)
    is_pure_neg = np.array([r["folder"] == "7_no_species" for r in rows], dtype=np.bool_)
    return y_broom, y_lupin, is_pure_neg


def score_danish_metrics(
    name: str,
    s_broom: np.ndarray,
    s_lupin: np.ndarray,
    s_any15: np.ndarray | None,
    y_broom: np.ndarray,
    y_lupin: np.ndarray,
    is_pure_neg: np.ndarray,
    rows: list[dict[str, Any]],
    elapsed_s: float,
    pred_top15: list[str] | None = None,
) -> dict[str, Any]:
    y_any2 = np.maximum(y_broom, y_lupin)
    s_any2 = np.maximum(s_broom, s_lupin)
    ap_broom = float(average_precision_score(y_broom, s_broom))
    ap_lupin = float(average_precision_score(y_lupin, s_lupin))
    keep_b = (y_broom == 1) | is_pure_neg
    keep_l = (y_lupin == 1) | is_pure_neg
    rec5_broom, _ = recall_at_fpr(y_broom[keep_b], s_broom[keep_b], 0.05)
    rec1_broom, _ = recall_at_fpr(y_broom[keep_b], s_broom[keep_b], 0.01)
    rec5_lupin, _ = recall_at_fpr(y_lupin[keep_l], s_lupin[keep_l], 0.05)
    rec1_lupin, _ = recall_at_fpr(y_lupin[keep_l], s_lupin[keep_l], 0.01)
    is_distractor = np.array(
        [
            r["folder"] == "multilabel"
            and "Cytisus scoparius" not in r["labels"]
            and "Lupinus polyphyllus" not in r["labels"]
            for r in rows
        ],
        dtype=np.bool_,
    )
    out: dict[str, Any] = {
        "method": name,
        "broom_pr_auc": round(ap_broom, 4),
        "lupin_pr_auc": round(ap_lupin, 4),
        "macro_2target_pr_auc": round(0.5 * (ap_broom + ap_lupin), 4),
        "any_target_pr_auc": round(float(average_precision_score(y_any2, s_any2)), 4),
        "any_target_roc_auc": round(float(roc_auc_score(y_any2, s_any2)), 4),
        "broom_recall_at_1pct_neg_fpr": round(float(rec1_broom), 4),
        "broom_recall_at_5pct_neg_fpr": round(float(rec5_broom), 4),
        "lupin_recall_at_1pct_neg_fpr": round(float(rec1_lupin), 4),
        "lupin_recall_at_5pct_neg_fpr": round(float(rec5_lupin), 4),
        "ms_per_12mp_image": round(elapsed_s / max(1, len(rows)) * 1000.0, 1),
    }
    if s_any15 is not None:
        out["any_15weed_score_p95_on_pure_neg"] = round(
            float(np.quantile(s_any15[is_pure_neg], 0.95)), 4
        )
        out["any_15weed_fpr_at_0.50_on_pure_neg"] = round(
            float((s_any15[is_pure_neg] >= 0.50).mean()), 4
        )
        out["any_15weed_fpr_at_0.75_on_pure_neg"] = round(
            float((s_any15[is_pure_neg] >= 0.75).mean()), 4
        )
        if is_distractor.any():
            out["any_15weed_fpr_at_0.50_on_other_weeds"] = round(
                float((s_any15[is_distractor] >= 0.50).mean()), 4
            )
        if pred_top15 is not None:
            neg_fp = [
                pred_top15[i] for i in range(len(rows)) if is_pure_neg[i] and s_any15[i] >= 0.50
            ]
            out["top_false_alarm_species_on_pure_neg_at_0.50"] = dict(
                Counter(neg_fp).most_common(5)
            )
    return out


def render_top_sheet(findings: list[dict[str, Any]], out_path: Path, top_n: int = 12) -> None:
    """Render side-by-side heatmap + native-resolution peak crop contact sheet."""
    ranked = sorted(findings, key=finding_export_rank_key, reverse=True)[:top_n]
    tiles: list[Image.Image] = []
    for item in ranked:
        im = load_rgb(Path(item["image_path"]))
        px, py = float(item["best_peak_xy"][0]), float(item["best_peak_xy"][1])
        crop, box_px = extract_peak_crop(im, (px, py), crop_fraction=0.28, min_side=160)
        w, h = im.size
        box_norm = [box_px[0] / w, box_px[1] / h, box_px[2] / w, box_px[3] / h]
        meta = item["metadata"]
        tag = meta.get("project") or meta.get("original_taxon", "")
        title = (
            f"{str(item['common_name'])[:15]} p={float(item['best_probability']):.2f} "
            f"np={float(item['nonplant_probability']):.2f} | {str(tag)[:16]}"
        )
        left = overlay_heatmap(
            im, item["_heatmap"], peak_xy=(px, py), pred_box=box_norm, title=title, size=(340, 260)
        )
        right = Image.new("RGB", (260, 290), (20, 22, 26))
        right.paste(crop.resize((256, 256), Image.Resampling.BICUBIC), (2, 32))
        ImageDraw.Draw(right).text(
            (8, 7), f"{str(item['best_species'])[:22]} ({crop.width}px)", fill=(255, 220, 80)
        )
        pair = Image.new("RGB", (604, 290), (14, 16, 20))
        pair.paste(left, (0, 0))
        pair.paste(right, (344, 0))
        tiles.append(pair)
    save_contact_sheet(tiles, out_path, cols=2)


def box_iou(box_a: list[float] | tuple[int, int, int, int], box_b: list[float]) -> float:
    """Compute IoU between two `[x1, y1, x2, y2]` bounding boxes."""
    ax1, ay1, ax2, ay2 = float(box_a[0]), float(box_a[1]), float(box_a[2]), float(box_a[3])
    bx1, by1, bx2, by2 = float(box_b[0]), float(box_b[1]), float(box_b[2]), float(box_b[3])
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(1.0, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1.0, (bx2 - bx1) * (by2 - by1))
    return float(inter / (area_a + area_b - inter))


def point_in_any_box(
    px_norm: float, py_norm: float, gt_boxes: list[dict[str, Any]], tol: float = 0.03
) -> bool:
    """Check whether normalized `(px_norm, py_norm)` falls within any ground-truth box."""
    for b in gt_boxes:
        x1, y1, x2, y2 = b["xyxy_norm"]
        if (x1 - tol) <= px_norm <= (x2 + tol) and (y1 - tol) <= py_norm <= (y2 + tol):
            return True
    return False


def ensemble_rank_key(
    ci: int,
    prob: float,
    hp_th: dict[str, float],
    bal_th: dict[str, float] | None = None,
) -> tuple[int, float, float]:
    """Monotonic `(tier_rank, hp_exceedance, prob)` ranking key for 15-species ensemble alerts."""
    sp = NZ_15_WATCHLIST[ci]
    p5 = round(prob, 5)
    hp = max(1e-5, hp_th[sp])
    tier = 2 if p5 > hp else (1 if bal_th is not None and p5 > max(1e-5, bal_th[sp]) else 0)
    return (tier, prob / hp, prob)


def _species_peak_and_grid(
    plb_ci: np.ndarray,
    boxes: list[tuple[int, int, int, int]],
    gb: int,
    image_size: tuple[int, int],
) -> tuple[float, float, np.ndarray]:
    whole_grid = plb_ci[0].reshape(gb, gb)
    best_v, best_val, best_g = 0, -1e9, whole_grid
    for vi in range(len(boxes)):
        g = plb_ci[vi].reshape(gb, gb)
        val = float(smooth_patch_grid(g, 3).max())
        if val > best_val:
            best_v, best_val, best_g = vi, val, g
    px, py = map_patch_peak_to_image(best_g, boxes[best_v], image_size, smooth_kernel=3)
    return px, py, whole_grid


@torch.inference_mode()
def select_verified_ensemble_species(
    rep_im: Image.Image,
    p_blend: np.ndarray,
    plb_all: np.ndarray,
    boxes: list[tuple[int, int, int, int]],
    gb: int,
    siglip_enc: Any,
    siglip_head: ContextVerifierHead,
    hp_th: dict[str, float],
    bal_th: dict[str, float] | None,
    device_a: str,
) -> tuple[int, float, float, float, float, np.ndarray]:
    """Verify ensemble watchlist candidates in alert-rank order with quantized peak caching."""
    order = sorted(
        range(15),
        key=lambda c: ensemble_rank_key(c, float(p_blend[c]), hp_th, bal_th),
        reverse=True,
    )
    peak_cache: dict[tuple[float, float], float] = {}
    best_key: tuple[int, float, float, bool, float] = (-1, -1.0, -1.0, False, -1.0)
    winner: tuple[int, float, float, float, float, np.ndarray] | None = None

    for ci in order:
        pre_key = ensemble_rank_key(ci, float(p_blend[ci]), hp_th, bal_th)
        if best_key[:4] >= (*pre_key, True):
            break
        px, py, whole_grid = _species_peak_and_grid(plb_all[:, :, ci], boxes, gb, rep_im.size)
        qpeak = (round(px, 3), round(py, 3))
        if qpeak not in peak_cache:
            tc, cc, _, _ = extract_tight_and_context_crops(rep_im, (px, py))
            te = torch.from_numpy(siglip_enc.encode([tc], batch_size=2)).to(device_a)
            ce = torch.from_numpy(siglip_enc.encode([cc], batch_size=2)).to(device_a)
            _, np_l = siglip_head(te, ce)
            peak_cache[qpeak] = float(torch.sigmoid(np_l[0]).item())
        nonplant_p = peak_cache[qpeak]
        adj_p = float(p_blend[ci])
        if nonplant_p >= 0.72:
            lo = float(np.log(max(1e-6, adj_p) / max(1e-6, 1.0 - adj_p)))
            adj_p = float(1.0 / (1.0 + np.exp(-(lo - 5.0 * nonplant_p))))
        post_key = (*ensemble_rank_key(ci, adj_p, hp_th, bal_th), nonplant_p < 0.72, -nonplant_p)
        if post_key > best_key:
            best_key = post_key
            winner = (ci, adj_p, nonplant_p, px, py, whole_grid)

    assert winner is not None
    return winner
