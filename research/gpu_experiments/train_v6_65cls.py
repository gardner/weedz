"""Train v6 65-Class NZ PatchMilDetector (768px 48x48 Pl@ntDINO ViT-L/16 or 518px ViT-B/14)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
from sklearn.metrics import average_precision_score
from torch.utils.data import DataLoader, Dataset

from research.gpu_experiments.backbones import PlantClefBackbone
from research.gpu_experiments.metrics import recall_at_fpr
from research.gpu_experiments.plantdino_loader import build_plantdino_vitl16
from research.gpu_experiments.train_v6_data import (
    DensePatch65TrainDataset,
    V6SplitBundle,
    load_v6_splits,
    proto_weights_centroids_65,
    proto_weights_plantclef_65,
)
from research.gpu_experiments.v6_common import (
    FERN_CLASSES,
    N_CLASSES_65,
    SingleImageDataset,
    allow_truncated_images,
    load_rgb,
    make_label_vec_65,
)
from weedz.classification.nz_screener import (
    NZ_15_WATCHLIST,
    NZ_20_LOOKALIKES_V6,
    NZ_65_CLASSES,
)
from weedz.classification.patch_geometry import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    PLANTDINO_MEAN,
    PLANTDINO_STD,
    apply_temperature,
    fit_affine_calibration,
    make_transform,
    multiscale_boxes,
    pad_to_square,
)
from weedz.classification.patch_mil import (
    CalibrationProfile,
    PatchMilConfig,
    PatchMilDetector,
)


class _MultiView65DS(Dataset[torch.Tensor]):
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

    def __getitem__(self, idx: int) -> torch.Tensor:
        im = load_rgb(self.paths[idx])
        boxes = multiscale_boxes(im.width, im.height, grid_rc=self.grid_rc, overlap=0.20)
        return torch.stack([cast(torch.Tensor, self.tf(pad_to_square(im.crop(b)))) for b in boxes])


@torch.inference_mode()
def infer_single_65(
    detector: PatchMilDetector, paths: list[Path], device: str, batch_size: int = 16
) -> np.ndarray:
    detector.eval()
    ds = SingleImageDataset(
        paths, detector.config.image_size, detector.config.mean, detector.config.std
    )
    dl = DataLoader(ds, batch_size=batch_size, shuffle=False, num_workers=6, pin_memory=True)
    out = []
    for xb in dl:
        with torch.autocast("cuda", dtype=torch.bfloat16):
            logits, _ = detector(xb.to(device, non_blocking=True))
        out.append(logits.float().cpu().numpy())
    return np.concatenate(out, axis=0)


@torch.inference_mode()
def infer_multiscale_65(
    detector: PatchMilDetector,
    paths: list[Path],
    device: str,
    grid_rc: tuple[int, int] = (3, 3),
    batch_size: int = 2,
) -> np.ndarray:
    detector.eval()
    ds = _MultiView65DS(
        paths, detector.config.image_size, detector.config.mean, detector.config.std, grid_rc
    )
    dl = DataLoader(ds, batch_size=batch_size, shuffle=False, num_workers=6, pin_memory=True)
    out = []
    for xb in dl:
        b, v, c, h, w = xb.shape
        flat = xb.view(b * v, c, h, w).to(device, non_blocking=True)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            vl, pl = detector(flat)
        vl_b = vl.float().view(b, v, N_CLASSES_65)
        pl_b = pl.float().view(b, v * pl.shape[1], N_CLASSES_65)
        pooled = detector.head.pool_patches(pl_b)
        fused = 0.5 * vl_b.max(dim=1).values + 0.5 * pooled
        out.append(fused.cpu().numpy())
    return np.concatenate(out, axis=0)


def _build_detector(
    args: argparse.Namespace, splits: V6SplitBundle, has_resume: bool
) -> tuple[PatchMilDetector, float]:
    if args.backbone == "plantdino_vitl16":
        img_sz = args.image_size or 768
        grid_sz = img_sz // 16
        embed_dim = 1024
        mean, std = PLANTDINO_MEAN, PLANTDINO_STD
        vit: Any = build_plantdino_vitl16(image_size=img_sz, pretrained=True).to(args.device)
        proto_w = (
            None
            if has_resume
            else proto_weights_centroids_65(
                vit, splits.tr_plants, image_size=img_sz, mean=mean, std=std, device=args.device
            )
        )
        vit_lr = 1.6e-5
    else:
        img_sz = args.image_size or 518
        grid_sz = img_sz // 14
        embed_dim = 768
        mean, std = IMAGENET_MEAN, IMAGENET_STD
        pc = PlantClefBackbone(device=args.device)
        proto_w = None if has_resume else proto_weights_plantclef_65(pc)
        vit = pc.model
        vit_lr = 2.6e-5

    cfg = PatchMilConfig(
        classes=NZ_65_CLASSES,
        watchlist=NZ_15_WATCHLIST,
        image_size=img_sz,
        pool_k=24 if grid_sz >= 48 else 16,
        smooth_kernel=3,
        grid_rc=(3, 3),
        overlap=0.20,
        unfreeze_blocks=args.unfreeze_blocks,
        hidden_dim=384 if embed_dim == 1024 else 256,
        dropout=0.25,
        backbone=args.backbone,
        mean=mean,
        std=std,
    )
    detector = PatchMilDetector(
        vit=vit, config=cfg, proto_weights=proto_w, embed_dim=embed_dim, grid_size=grid_sz
    ).to(args.device)
    if has_resume and args.resume_from is not None:
        detector.load_state_dict(
            torch.load(args.resume_from, map_location=args.device, weights_only=True), strict=True
        )
    return detector, vit_lr


def _train_epoch(
    detector: PatchMilDetector,
    dl_tr: DataLoader[Any],
    opt: torch.optim.Optimizer,
    img_crit: nn.Module,
    patch_crit: nn.Module,
    device: str,
    grad_accum: int,
) -> tuple[float, float]:
    detector.train()
    opt.zero_grad()
    tot_i, tot_p, steps = 0.0, 0.0, 0
    for step, (xb, yb, pyb, has_m) in enumerate(dl_tr, 1):
        xb = xb.to(device, non_blocking=True)
        yb = yb.to(device, non_blocking=True)
        pyb = pyb.to(device, non_blocking=True)
        has_m = has_m.to(device, non_blocking=True)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            il, pl = detector(xb)
            il_f, pl_f = il.float(), pl.float()
            pi = torch.sigmoid(il_f)
            loss_i = (
                ((1.0 - torch.where(yb > 0.5, pi, 1.0 - pi)) ** 1.5) * img_crit(il_f, yb)
            ).mean()
            sel = has_m > 0.5
            if sel.any():
                pp = torch.sigmoid(pl_f[sel])
                pt_p = torch.where(pyb[sel] > 0.5, pp, 1.0 - pp)
                loss_p = (((1.0 - pt_p) ** 2.0) * patch_crit(pl_f[sel], pyb[sel])).mean()
            else:
                loss_p = torch.tensor(0.0, device=device)
            loss = (loss_i + 0.75 * loss_p) / grad_accum
        loss.backward()
        tot_i += float(loss_i.item())
        tot_p += float(loss_p.item())
        steps += 1
        if step % grad_accum == 0 or step == len(dl_tr):
            torch.nn.utils.clip_grad_norm_(detector.parameters(), 2.0)
            opt.step()
            opt.zero_grad()
    return tot_i / max(1, steps), tot_p / max(1, steps)


def _ceil_threshold(val: float, decimals: int = 6) -> float:
    rounded = round(val, decimals)
    return round(rounded + 10.0 ** (-decimals), decimals) if rounded < val else rounded


def _calibrate_and_save(
    detector: PatchMilDetector,
    splits: V6SplitBundle,
    backbone: str,
    best_ap: float,
    elapsed_s: float,
    device: str,
    out_dir: Path,
    *,
    foreign_clutter_neg: bool = False,
) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    img_sz = detector.config.image_size
    grid_sz = detector.grid_size
    ms_bs = 1 if img_sz >= 768 else 4
    cal_logits = infer_multiscale_65(
        detector, splits.cal_paths, device, grid_rc=(3, 3), batch_size=ms_bs
    )
    raw_shifts, raw_temps = fit_affine_calibration(cal_logits, splits.cal_y)
    shifts_list = [round(float(s), 4) for s in raw_shifts]
    temps_list = [round(float(t), 4) for t in raw_temps]
    shifts = np.array(shifts_list, dtype=np.float32)
    temps = np.array(temps_list, dtype=np.float32)
    cal_probs = apply_temperature(cal_logits, temps, shifts=shifts)
    cal_probs_5 = np.round(cal_probs, 5)

    hp_th: dict[str, float] = {}
    bal_th: dict[str, float] = {}
    for ci, sp in enumerate(NZ_15_WATCHLIST):
        y_ci = splits.cal_y[:, ci].astype(int)
        _, t1_raw = recall_at_fpr(y_ci, cal_probs[:, ci], 0.01)
        _, t1_r5 = recall_at_fpr(y_ci, cal_probs_5[:, ci], 0.01)
        _, t3_raw = recall_at_fpr(y_ci, cal_probs[:, ci], 0.03)
        _, t3_r5 = recall_at_fpr(y_ci, cal_probs_5[:, ci], 0.03)
        hp_th[sp] = _ceil_threshold(max(float(t1_raw), float(t1_r5)), 6)
        bal_th[sp] = _ceil_threshold(max(float(t3_raw), float(t3_r5)), 6)

    detector.calibration = CalibrationProfile(
        temperatures=temps_list,
        shifts=shifts_list,
        high_precision_thresholds=hp_th,
        balanced_thresholds=bal_th,
        notes=(
            f"v6 65-class NZ ({backbone} {img_sz}px), "
            "affine (shift, temperature) calibrated at 3x3 deployment grid."
        ),
    )
    receipt = detector.save(
        out_dir / "model",
        extra_metadata={
            "backbone": backbone,
            "image_size": img_sz,
            "patch_grid": f"{grid_sz}x{grid_sz}",
            "foreign_clutter_neg": bool(foreign_clutter_neg),
            "train_plants": len(splits.tr_plants),
            "train_bgs": len(splits.tr_bgs),
            "cal_scenes": len(splits.cal_paths),
            "val_15weed_mAP": round(best_ap, 4),
            "train_seconds": round(elapsed_s, 1),
        },
    )
    return receipt, shifts, temps


def _evaluate_test(
    detector: PatchMilDetector,
    splits: V6SplitBundle,
    receipt: dict[str, Any],
    shifts: np.ndarray,
    temps: np.ndarray,
    device: str,
    out_dir: Path,
) -> None:
    img_sz = detector.config.image_size
    ms_bs = 1 if img_sz >= 768 else 4
    te_logits = infer_multiscale_65(
        detector, splits.test_nz_paths, device, grid_rc=(3, 3), batch_size=ms_bs
    )
    te_probs = apply_temperature(te_logits, temps, shifts=shifts)

    is_fern = np.array([c in FERN_CLASSES for c in splits.test_nz_cls], dtype=np.bool_)
    is_v6_look = np.array([c in NZ_20_LOOKALIKES_V6 for c in splits.test_nz_cls], dtype=np.bool_)
    ci_asp = NZ_15_WATCHLIST.index("Asparagus scandens")

    aps, r1s, r5s = [], [], []
    per_weed: dict[str, Any] = {}
    for ci, sp in enumerate(NZ_15_WATCHLIST):
        y = splits.test_nz_y[:, ci].astype(int)
        s = te_probs[:, ci]
        ap = float(average_precision_score(y, s))
        r1, _ = recall_at_fpr(y, s, 0.01)
        r5, _ = recall_at_fpr(y, s, 0.05)
        aps.append(ap)
        r1s.append(r1)
        r5s.append(r5)
        per_weed[sp] = {
            "test_positives": int(y.sum()),
            "pr_auc": round(ap, 4),
            "recall_at_1pct_fpr": round(r1, 4),
            "recall_at_5pct_fpr": round(r5, 4),
        }

    summary = {
        "backbone": detector.config.backbone,
        "image_size": img_sz,
        "patch_grid": f"{detector.grid_size}x{detector.grid_size}",
        "model_receipt": receipt,
        "macro_15weed_pr_auc": round(float(np.mean(aps)), 4),
        "macro_15weed_rec_at_1pct_fpr": round(float(np.mean(r1s)), 4),
        "macro_15weed_rec_at_5pct_fpr": round(float(np.mean(r5s)), 4),
        "asparagus_fpr_on_unseen_ferns_at_p0.50": round(
            float((te_probs[is_fern, ci_asp] >= 0.50).mean()), 4
        ),
        "any15weed_fpr_on_unseen_v6_lookalikes20_at_p0.50": round(
            float((te_probs[is_v6_look, :15].max(axis=1) >= 0.50).mean()), 4
        ),
        "per_weed_test": per_weed,
    }
    (out_dir / "test_65cls_results.json").write_text(json.dumps(summary, indent=2) + "\n")


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--backbone", choices=("plantclef_dinov2_vitb14", "plantdino_vitl16"), required=True
    )
    ap.add_argument("--image-size", type=int, default=0)
    ap.add_argument("--unfreeze-blocks", type=int, default=8)
    ap.add_argument("--epochs", type=int, default=12)
    ap.add_argument("--batch-size", type=int, default=12)
    ap.add_argument("--grad-accum", type=int, default=1)
    ap.add_argument("--deepweeds-train-neg", type=int, default=1500)
    ap.add_argument("--deepweeds-val-neg", type=int, default=300)
    ap.add_argument(
        "--foreign-clutter-neg",
        action="store_true",
        help="Opt into ablation with foreign-camera negative-only clutter frames.",
    )
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--resume-from", type=Path)
    ap.add_argument("--lr-scale", type=float, default=0.0)
    ap.add_argument("--out", type=Path, required=True)
    return ap


def main() -> None:
    args = build_arg_parser().parse_args()
    allow_truncated_images()
    args.out.mkdir(parents=True, exist_ok=True)
    splits = load_v6_splits(
        Path("data/gpu-experiments"),
        no_foreign_clutter_neg=not args.foreign_clutter_neg,
        deepweeds_train_neg=args.deepweeds_train_neg,
        deepweeds_val_neg=args.deepweeds_val_neg,
    )
    has_resume = bool(
        args.resume_from and args.resume_from.exists() and args.resume_from.stat().st_size > 0
    )
    detector, vit_lr = _build_detector(args, splits, has_resume)

    tr_y_all = np.stack(
        [make_label_vec_65(r["class_key"]) for _, _, r in splits.tr_plants]
        + [np.zeros(N_CLASSES_65, np.float32)] * len(splits.tr_bgs)
    )
    pos_w = torch.tensor(
        [
            (len(tr_y_all) - tr_y_all[:, c].sum()) / max(1.0, tr_y_all[:, c].sum())
            for c in range(N_CLASSES_65)
        ],
        dtype=torch.float32,
        device=args.device,
    ).clamp(1.0, 18.0)
    img_crit = nn.BCEWithLogitsLoss(pos_weight=pos_w, reduction="none")
    patch_crit = nn.BCEWithLogitsLoss(
        pos_weight=torch.full((N_CLASSES_65,), 16.0, device=args.device), reduction="none"
    )

    lr_scale = args.lr_scale if args.lr_scale > 0 else (0.35 if has_resume else 1.0)
    vit_p = [p for n, p in detector.named_parameters() if p.requires_grad and n.startswith("vit.")]
    head_p = [
        p for n, p in detector.named_parameters() if p.requires_grad and not n.startswith("vit.")
    ]
    opt = torch.optim.AdamW(
        [
            {"params": vit_p, "lr": vit_lr * lr_scale, "weight_decay": 1e-2},
            {"params": head_p, "lr": 8.5e-4 * lr_scale, "weight_decay": 2e-2},
        ]
    )
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=args.epochs)
    dl_tr = DataLoader(
        DensePatch65TrainDataset(
            splits.tr_plants,
            splits.tr_bgs,
            image_size=detector.config.image_size,
            grid_size=detector.grid_size,
            mean=detector.config.mean,
            std=detector.config.std,
        ),
        batch_size=args.batch_size,
        shuffle=True,
        num_workers=6,
        pin_memory=True,
        drop_last=True,
    )

    best_ap, best_state = -1.0, None
    t0 = time.perf_counter()
    for _ in range(args.epochs):
        _train_epoch(detector, dl_tr, opt, img_crit, patch_crit, args.device, args.grad_accum)
        sched.step()
        vl = infer_single_65(
            detector, splits.val_nz_paths, args.device, batch_size=max(8, args.batch_size)
        )
        vp = 1.0 / (1.0 + np.exp(-vl))
        ap15 = float(
            np.mean([average_precision_score(splits.val_nz_y[:, c], vp[:, c]) for c in range(15)])
        )
        if ap15 > best_ap:
            best_ap = ap15
            best_state = {k: v.detach().cpu().clone() for k, v in detector.state_dict().items()}
            torch.save(best_state, args.out / "best_raw_state.pt")

    assert best_state is not None
    detector.load_state_dict(best_state)
    receipt, shifts, temps = _calibrate_and_save(
        detector,
        splits,
        args.backbone,
        best_ap,
        time.perf_counter() - t0,
        args.device,
        args.out,
        foreign_clutter_neg=bool(args.foreign_clutter_neg),
    )
    _evaluate_test(detector, splits, receipt, shifts, temps, args.device, args.out)


if __name__ == "__main__":
    main()
