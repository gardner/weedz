"""Weakly-Supervised Human Box Benchmark on ImageWeeds (3,208 field images, 6,932 boxes)."""

from __future__ import annotations

import argparse
import json
import random
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from PIL import Image, ImageDraw, ImageEnhance, ImageOps
from sklearn.metrics import average_precision_score, f1_score
from torch.utils.data import DataLoader, Dataset

from research.gpu_experiments.backbones import BioClip2Backbone, PlantClefBackbone, grid_crops
from research.gpu_experiments.plantdino_loader import build_plantdino_vitl16
from research.gpu_experiments.v6_common import box_iou, load_rgb, point_in_any_box
from research.gpu_experiments.visualize import overlay_heatmap, save_contact_sheet
from weedz.classification.patch_geometry import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    PLANTDINO_MEAN,
    PLANTDINO_STD,
    apply_temperature,
    extract_heatmap_boxes,
    fit_affine_calibration,
    make_transform,
    map_patch_peak_to_image,
    pad_to_square,
    smooth_patch_grid,
)
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector

IW_WEED_CLASSES: tuple[str, ...] = ("horseweed", "kochia", "ragweed", "redrootpigweed")
IW_BOTANICAL: dict[str, tuple[str, str]] = {
    "horseweed": ("Erigeron canadensis", "Conyza canadensis"),
    "kochia": ("Bassia scoparia", "Kochia scoparia"),
    "ragweed": ("Ambrosia artemisiifolia", "Ambrosia"),
    "redrootpigweed": ("Amaranthus retroflexus", "Amaranthus"),
}
N_IW = len(IW_WEED_CLASSES)
IW_TO_IDX = {c: i for i, c in enumerate(IW_WEED_CLASSES)}


def _image_targets(rows: list[dict[str, Any]]) -> np.ndarray:
    y = np.zeros((len(rows), N_IW), dtype=np.float32)
    for i, r in enumerate(rows):
        for sp in r["species_present"]:
            if sp in IW_TO_IDX:
                y[i, IW_TO_IDX[sp]] = 1.0
    return y


def _eval_classification(
    name: str,
    val_scores: np.ndarray,
    val_y: np.ndarray,
    test_scores: np.ndarray,
    test_y: np.ndarray,
    elapsed_s: float,
    n_test: int,
) -> dict[str, Any]:
    aps, f1s = [], []
    per_cls: dict[str, Any] = {}
    for ci, sp in enumerate(IW_WEED_CLASSES):
        ap = float(average_precision_score(test_y[:, ci], test_scores[:, ci]))
        cand_t = np.quantile(val_scores[:, ci], np.linspace(0.05, 0.95, 45))
        best_t, best_vf1 = 0.5, -1.0
        for t in cand_t:
            vf1 = float(
                f1_score(
                    val_y[:, ci], (val_scores[:, ci] >= t).astype(int), zero_division=cast(Any, 0)
                )
            )
            if vf1 > best_vf1:
                best_vf1, best_t = vf1, float(t)
        tf1 = float(
            f1_score(
                test_y[:, ci],
                (test_scores[:, ci] >= best_t).astype(int),
                zero_division=cast(Any, 0),
            )
        )
        aps.append(ap)
        f1s.append(tf1)
        per_cls[sp] = {
            "test_ap": round(ap, 4),
            "test_f1": round(tf1, 4),
            "val_thresh": round(best_t, 4),
        }
    return {
        "method": name,
        "macro_mAP": round(float(np.mean(aps)), 4),
        "macro_F1": round(float(np.mean(f1s)), 4),
        "ms_per_image": round(elapsed_s / max(1, n_test) * 1000.0, 1),
        "per_species": per_cls,
    }


def _update_tile_loc(
    r: dict[str, Any],
    sp: str,
    tile_scores: np.ndarray,
    crops: list[tuple[tuple[int, int, int, int], Image.Image]],
    w: int,
    h: int,
) -> tuple[int, int]:
    gt_sp = [b for b in r["boxes"] if b["species"] == sp]
    if not gt_sp:
        return 0, 0
    best_ti = 1 + int(np.argmax(tile_scores[1:]))
    bx = crops[best_ti][0]
    hit = int(point_in_any_box(0.5 * (bx[0] + bx[2]) / w, 0.5 * (bx[1] + bx[3]) / h, gt_sp))
    return hit, 1


def _score_tiled_split(
    rows: list[dict[str, Any]],
    root: Path,
    grid_n: int,
    score_fn: Callable[[list[Image.Image]], np.ndarray],
    track_loc: bool,
) -> tuple[np.ndarray, float, float]:
    t0 = time.perf_counter()
    scores = np.zeros((len(rows), N_IW), dtype=np.float32)
    hits, tot = 0, 0
    for i, r in enumerate(rows):
        im = load_rgb(root / r["image_path"])
        w, h = im.size
        crops = [((0, 0, w, h), im)] + grid_crops(im, grid_n, grid_n, overlap=0.15)
        tile_mat = score_fn([c for _, c in crops])
        for ci, sp in enumerate(IW_WEED_CLASSES):
            col = tile_mat[:, ci]
            scores[i, ci] = float(col.max())
            if track_loc:
                dh, dt_c = _update_tile_loc(r, sp, col, crops, w, h)
                hits += dh
                tot += dt_c
    return scores, time.perf_counter() - t0, hits / max(1, tot)


def _run_tiled_baseline(
    name: str,
    grid_n: int,
    score_fn: Callable[[list[Image.Image]], np.ndarray],
    val_rows: list[dict[str, Any]],
    test_rows: list[dict[str, Any]],
    root: Path,
) -> dict[str, Any]:
    vs, _, _ = _score_tiled_split(val_rows, root, grid_n, score_fn, False)
    ts, dt, pt_acc = _score_tiled_split(test_rows, root, grid_n, score_fn, True)
    torch.cuda.empty_cache()
    res = _eval_classification(
        name, vs, _image_targets(val_rows), ts, _image_targets(test_rows), dt, len(test_rows)
    )
    res["point_in_human_box_acc"] = round(pt_acc, 4)
    return res


@torch.inference_mode()
def run_bioclip2_imageweeds(
    val_rows: list[dict[str, Any]], test_rows: list[dict[str, Any]], root: Path, device: str
) -> dict[str, Any]:
    bc = BioClip2Backbone(device=device)
    t_pos = bc.encode_texts(
        [f"a field photo of {IW_BOTANICAL[sp][0]} ({sp}), weed" for sp in IW_WEED_CLASSES]
    )
    t_neg = bc.encode_texts(["bare soil, dirt, and gravel without weeds", "corn crop leaves"])

    def _fn(imgs: list[Image.Image]) -> np.ndarray:
        ve = bc.encode_images(imgs, batch_size=16)
        return ve @ t_pos.T - (ve @ t_neg.T).max(axis=1, keepdims=True)

    return _run_tiled_baseline("BioCLIP2_ViTL14_zeroshot_3x3", 3, _fn, val_rows, test_rows, root)


@torch.inference_mode()
def run_plantclef_imageweeds(
    val_rows: list[dict[str, Any]], test_rows: list[dict[str, Any]], root: Path, device: str
) -> dict[str, Any]:
    pc = PlantClefBackbone(device=device)
    cls_idx = [pc.taxon_indices(list(IW_BOTANICAL[sp])) for sp in IW_WEED_CLASSES]

    def _fn(imgs: list[Image.Image]) -> np.ndarray:
        pv = pc.predict_softmax(imgs, batch_size=24, use_official=False)
        return np.stack([pv[:, idxs].sum(axis=1) for idxs in cls_idx], axis=1)

    return _run_tiled_baseline("PlantCLEF2024_raw_softmax_4x4", 4, _fn, val_rows, test_rows, root)


class _WeakIWTrainDS(Dataset[tuple[torch.Tensor, torch.Tensor]]):
    def __init__(
        self,
        rows: list[dict[str, Any]],
        root: Path,
        image_size: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        augment: bool,
    ) -> None:
        self.rows = rows
        self.root = root
        self.targets = _image_targets(rows)
        self.augment = augment
        self.tf = make_transform(image_size, mean=mean, std=std)

    def __len__(self) -> int:
        return len(self.rows)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, torch.Tensor]:
        im = load_rgb(self.root / self.rows[idx]["image_path"])
        if self.augment:
            rng = random.Random(int(torch.randint(0, 2**31 - 1, (1,)).item()))
            if rng.random() < 0.5:
                im = ImageOps.mirror(im)
            if rng.random() < 0.5:
                im = ImageOps.flip(im)
            im = ImageEnhance.Brightness(im).enhance(rng.uniform(0.84, 1.16))
            im = ImageEnhance.Color(im).enhance(rng.uniform(0.84, 1.16))
        return cast(torch.Tensor, self.tf(pad_to_square(im))), torch.from_numpy(self.targets[idx])


def _render_iw_tile(
    im: Image.Image,
    grid_c: np.ndarray,
    px: float,
    py: float,
    sp: str,
    gt_sp: list[dict[str, Any]],
    pred_boxes: list[tuple[int, int, int, int, float]],
) -> Image.Image:
    w, h = im.size
    top_iou = (
        max((box_iou(pred_boxes[0][:4], g["xyxy_px"]) for g in gt_sp), default=0.0)
        if pred_boxes
        else 0.0
    )
    vis = overlay_heatmap(
        im,
        smooth_patch_grid(grid_c, 3),
        peak_xy=(px, py),
        title=f"{sp} | GT={len(gt_sp)} boxes | IoU={top_iou:.2f}",
        size=(380, 290),
    )
    dr = ImageDraw.Draw(vis)
    sx, sy = 380.0 / w, 290.0 / h
    for gb in gt_sp:
        gx1, gy1, gx2, gy2 = gb["xyxy_px"]
        dr.rectangle(
            [gx1 * sx, 30 + gy1 * sy, gx2 * sx, 30 + gy2 * sy], outline=(0, 230, 255), width=2
        )
    for pb in pred_boxes[: len(gt_sp) + 1]:
        dr.rectangle(
            [pb[0] * sx, 30 + pb[1] * sy, pb[2] * sx, 30 + pb[3] * sy],
            outline=(80, 255, 80),
            width=2,
        )
    return vis


@torch.inference_mode()
def _infer_weak_boxes(
    det: PatchMilDetector,
    rows: list[dict[str, Any]],
    root: Path,
    tf: Any,
    device: str,
    render_sheet: Path | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    t0 = time.perf_counter()
    grid_sz = int(det.grid_size)
    logits = np.zeros((len(rows), N_IW), dtype=np.float32)
    pt_hits, pt_tot = 0, 0
    gt_best_ious: list[float] = []
    tiles: list[Image.Image] = []

    for i, r in enumerate(rows):
        im = load_rgb(root / r["image_path"])
        w, h = im.size
        xb = cast(torch.Tensor, tf(pad_to_square(im))).unsqueeze(0).to(device)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            il, pl = det(xb)
        logits[i] = il[0].float().cpu().numpy()
        pl_np = pl[0].float().cpu().numpy().reshape(grid_sz, grid_sz, N_IW)

        for ci, sp in enumerate(IW_WEED_CLASSES):
            gt_sp = [b for b in r["boxes"] if b["species"] == sp]
            if not gt_sp:
                continue
            grid_c = pl_np[:, :, ci]
            px, py = map_patch_peak_to_image(grid_c, (0, 0, w, h), (w, h), smooth_kernel=3)
            pt_tot += 1
            pt_hits += int(point_in_any_box(px, py, gt_sp))
            pboxes = extract_heatmap_boxes(
                grid_c,
                (0, 0, w, h),
                (w, h),
                smooth_kernel=3,
                min_logit=-0.5,
                delta_from_peak=2.4,
                max_boxes=6,
            )
            for gb in gt_sp:
                gt_best_ious.append(
                    max((box_iou(bx[:4], gb["xyxy_px"]) for bx in pboxes), default=0.0)
                )
            if render_sheet is not None and len(tiles) < 12 and pboxes:
                tiles.append(_render_iw_tile(im, grid_c, px, py, sp, gt_sp, pboxes))

    if render_sheet is not None and tiles:
        save_contact_sheet(tiles, render_sheet, cols=3)
    ious_arr = np.array(gt_best_ious, dtype=np.float32)
    return logits, {
        "elapsed_s": time.perf_counter() - t0,
        "evaluated_gt_boxes": len(gt_best_ious),
        "point_in_human_box_acc": round(pt_hits / max(1, pt_tot), 4),
        "mean_best_box_iou": round(float(ious_arr.mean()), 4),
        "box_recall_at_iou_0.25": round(float((ious_arr >= 0.25).mean()), 4),
        "box_recall_at_iou_0.35": round(float((ious_arr >= 0.35).mean()), 4),
        "box_recall_at_iou_0.50": round(float((ious_arr >= 0.50).mean()), 4),
    }


def _init_weak_detector(
    backbone_kind: str, image_size: int, device: str
) -> tuple[PatchMilDetector, float]:
    if backbone_kind == "plantdino_vitl16":
        grid_sz, embed_dim = image_size // 16, 1024
        mean, std = PLANTDINO_MEAN, PLANTDINO_STD
        vit: Any = build_plantdino_vitl16(image_size=image_size, pretrained=True).to(device)
        vit_lr = 1.8e-5
    else:
        grid_sz, embed_dim = image_size // 14, 768
        mean, std = IMAGENET_MEAN, IMAGENET_STD
        vit = PlantClefBackbone(device=device).model
        vit_lr = 2.8e-5

    cfg = PatchMilConfig(
        classes=IW_WEED_CLASSES,
        watchlist=IW_WEED_CLASSES,
        image_size=image_size,
        pool_k=12,
        grid_rc=(2, 2),
        unfreeze_blocks=6,
        hidden_dim=384 if embed_dim == 1024 else 256,
        backbone=backbone_kind,
        mean=mean,
        std=std,
    )
    return PatchMilDetector(vit=vit, config=cfg, embed_dim=embed_dim, grid_size=grid_sz).to(
        device
    ), vit_lr


def train_and_eval_weak_patch_mil(
    backbone_kind: str,
    train_rows: list[dict[str, Any]],
    val_rows: list[dict[str, Any]],
    test_rows: list[dict[str, Any]],
    root: Path,
    out_dir: Path,
    device: str,
    *,
    image_size: int,
    epochs: int = 9,
    batch_size: int = 8,
    grad_accum: int = 2,
) -> dict[str, Any]:
    det, vit_lr = _init_weak_detector(backbone_kind, image_size, device)
    mean, std = det.config.mean, det.config.std
    tr_y = _image_targets(train_rows)
    pos_w = torch.tensor(
        [(len(tr_y) - tr_y[:, c].sum()) / max(1.0, tr_y[:, c].sum()) for c in range(N_IW)],
        dtype=torch.float32,
        device=device,
    ).clamp(1.0, 10.0)
    crit = nn.BCEWithLogitsLoss(pos_weight=pos_w)
    vit_p = [p for n, p in det.named_parameters() if p.requires_grad and n.startswith("vit.")]
    head_p = [p for n, p in det.named_parameters() if p.requires_grad and not n.startswith("vit.")]
    opt = torch.optim.AdamW(
        [
            {"params": vit_p, "lr": vit_lr, "weight_decay": 1e-2},
            {"params": head_p, "lr": 9e-4, "weight_decay": 2e-2},
        ]
    )
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    tr_ds = _WeakIWTrainDS(train_rows, root, image_size, mean, std, True)
    va_ds = _WeakIWTrainDS(val_rows, root, image_size, mean, std, False)
    dl_tr = DataLoader(tr_ds, batch_size=batch_size, shuffle=True, num_workers=6, drop_last=True)
    dl_va = DataLoader(va_ds, batch_size=batch_size * 2, shuffle=False, num_workers=6)
    val_y = _image_targets(val_rows)
    best_ap, best_state = -1.0, None

    for _ in range(epochs):
        det.train()
        opt.zero_grad()
        for step, (xb, yb) in enumerate(dl_tr, 1):
            xb, yb = xb.to(device, non_blocking=True), yb.to(device, non_blocking=True)
            with torch.autocast("cuda", dtype=torch.bfloat16):
                il, pl = det(xb)
                loss_abs = (F.softplus(pl.float()) * (1.0 - yb).unsqueeze(1)).mean()
                loss_fg = (torch.sigmoid(pl.float()).mean(dim=1) * yb).mean()
                loss = (crit(il.float(), yb) + 0.35 * loss_abs + 0.08 * loss_fg) / grad_accum
            loss.backward()
            if step % grad_accum == 0 or step == len(dl_tr):
                torch.nn.utils.clip_grad_norm_(det.parameters(), 2.0)
                opt.step()
                opt.zero_grad()
        sched.step()
        det.eval()
        with torch.inference_mode():
            vl = np.concatenate(
                [det(xb.to(device))[0].float().cpu().numpy() for xb, _ in dl_va], axis=0
            )
        ap = float(np.mean([average_precision_score(val_y[:, c], vl[:, c]) for c in range(N_IW)]))
        if ap > best_ap:
            best_ap = ap
            best_state = {k: v.detach().cpu().clone() for k, v in det.state_dict().items()}

    assert best_state is not None
    det.load_state_dict(best_state)
    det.eval()
    tf = make_transform(image_size, mean=mean, std=std)
    va_l, _ = _infer_weak_boxes(det, val_rows, root, tf, device)
    shifts, temps = fit_affine_calibration(va_l, val_y)
    sheet_p = out_dir / f"contact_sheet_{backbone_kind}_{image_size}px_human_vs_pred_boxes.jpg"
    te_l, loc_stats = _infer_weak_boxes(det, test_rows, root, tf, device, render_sheet=sheet_p)

    res = _eval_classification(
        f"WeakPatchMIL_{backbone_kind}_{image_size}px_{det.grid_size}x{det.grid_size}",
        apply_temperature(va_l, temps, shifts=shifts),
        val_y,
        apply_temperature(te_l, temps, shifts=shifts),
        _image_targets(test_rows),
        loc_stats["elapsed_s"],
        len(test_rows),
    )
    res.update({k: v for k, v in loc_stats.items() if k != "elapsed_s"})
    res["contact_sheet"] = str(sheet_p)
    del det
    torch.cuda.empty_cache()
    return res


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data-dir", type=Path, default=Path("data/gpu-experiments/imageweeds_det"))
    ap.add_argument("--out-dir", type=Path, default=Path("runs/gpu-experiments/imageweeds_boxes"))
    ap.add_argument("--device", default="cuda:0")
    args = ap.parse_args()

    args.out_dir.mkdir(parents=True, exist_ok=True)
    rows = json.loads((args.data_dir / "manifest.json").read_text(encoding="utf-8"))
    tr = [r for r in rows if r["split"] == "train"]
    va = [r for r in rows if r["split"] == "val"]
    te = [r for r in rows if r["split"] == "test"]
    specs = (("plantclef_dinov2_vitb14", 518, 14, 1), ("plantdino_vitl16", 768, 6, 2))
    results = [
        run_bioclip2_imageweeds(va, te, args.data_dir, args.device),
        run_plantclef_imageweeds(va, te, args.data_dir, args.device),
        *[
            train_and_eval_weak_patch_mil(
                bk,
                tr,
                va,
                te,
                args.data_dir,
                args.out_dir,
                args.device,
                image_size=sz,
                batch_size=bs,
                grad_accum=ga,
            )
            for bk, sz, bs, ga in specs
        ],
    ]
    payload = {
        "dataset": "Project-AgML/ImageWeeds_weed_detection (CC BY 4.0)",
        "total_images": len(rows),
        "splits": {"train": len(tr), "val": len(va), "test": len(te)},
        "supervision_used_in_training": (
            "Weak image-level species presence ONLY (0 human boxes used in training)"
        ),
        "results": results,
    }
    (args.out_dir / "results.json").write_text(json.dumps(payload, indent=2) + "\n")


if __name__ == "__main__":
    main()
