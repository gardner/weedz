"""Evaluate Plant Foundation Backbones on Leafy Spurge Drone Tiles and DeepWeeds (17,509)."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
import torch.nn.functional as F
from huggingface_hub import snapshot_download
from PIL import Image
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, average_precision_score, f1_score
from sklearn.preprocessing import StandardScaler
from torch.utils.data import DataLoader, Dataset, TensorDataset

from research.gpu_experiments.backbones import BioClip2Backbone, PlantClefBackbone
from research.gpu_experiments.plantdino_loader import build_plantdino_vitl16
from research.gpu_experiments.v6_common import load_rgb
from weedz.classification.patch_geometry import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    PLANTDINO_MEAN,
    PLANTDINO_STD,
    make_transform,
    pad_to_square,
)
from weedz.dataset import REPOSITORY, REVISION, Observation, read_observations
from weedz.evaluation import evaluate, select_threshold
from weedz.features import feature_matrix
from weedz.model import fit_model
from weedz.partition import partition_observations


class _ImgListDS(Dataset[torch.Tensor]):
    def __init__(
        self,
        paths: list[Path],
        size: int,
        mean: tuple[float, float, float],
        std: tuple[float, float, float],
        center_crop_px: int | None = None,
    ) -> None:
        self.paths = paths
        self.center_crop_px = center_crop_px
        self.tf = make_transform(size, mean=mean, std=std)

    def __len__(self) -> int:
        return len(self.paths)

    def __getitem__(self, idx: int) -> torch.Tensor:
        with Image.open(self.paths[idx]) as raw:
            im = raw.convert("RGB")
        if self.center_crop_px is not None:
            w, h = im.size
            s = min(w, h, self.center_crop_px)
            x0, y0 = (w - s) // 2, (h - s) // 2
            im = im.crop((x0, y0, x0 + s, y0 + s))
        return cast(torch.Tensor, self.tf(pad_to_square(im)))


@torch.inference_mode()
def _extract_vit_cls(
    vit: Any,
    paths: list[Path],
    *,
    size: int,
    mean: tuple[float, float, float],
    std: tuple[float, float, float],
    device: str,
    center_crop_px: int | None = None,
    batch_size: int = 32,
) -> np.ndarray:
    vit.eval()
    dl = DataLoader(
        _ImgListDS(paths, size, mean, std, center_crop_px=center_crop_px),
        batch_size=batch_size,
        shuffle=False,
        num_workers=6,
        pin_memory=True,
    )
    out = []
    for xb in dl:
        with torch.autocast("cuda", dtype=torch.bfloat16):
            toks = vit.forward_features(xb.to(device, non_blocking=True))
        cls_e = F.normalize(toks[:, 0].float(), dim=-1)
        patch_mean = F.normalize(toks[:, int(vit.num_prefix_tokens) :].float().mean(dim=1), dim=-1)
        out.append(torch.cat([cls_e, patch_mean], dim=-1).cpu().numpy())
    return np.concatenate(out, axis=0)


def _format_eval_metrics(
    name: str, m: Mapping[str, Any], extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    ap_val = cast(float | None, m["average_precision"])
    auc_val = cast(float | None, m["roc_auc"])
    out: dict[str, Any] = {"method": name, **(extra or {})}
    out.update(
        {
            "test_accuracy": round(float(cast(float, m["accuracy"])), 4),
            "test_precision_at_val90rec": round(float(cast(float, m["precision"])), 4),
            "test_recall_at_val90rec": round(float(cast(float, m["recall"])), 4),
            "test_f1": round(float(cast(float, m["f1"])), 4),
            "test_ap": round(float(ap_val or 0.0), 4),
            "test_roc_auc": round(float(auc_val or 0.0), 4),
            "test_confusion": m["confusion"],
        }
    )
    return out


def _fit_probe_and_score_leafy(
    name: str,
    x_fit: np.ndarray,
    y_fit: list[int],
    x_val: np.ndarray,
    y_val: list[int],
    x_test: np.ndarray,
    y_test: list[int],
) -> dict[str, Any]:
    scaler = StandardScaler()
    xf = scaler.fit_transform(x_fit)
    xv = scaler.transform(x_val)
    xt = scaler.transform(x_test)

    best_c, best_vap = 1.0, -1.0
    for c_val in (0.02, 0.05, 0.1, 0.3, 1.0, 3.0):
        clf = LogisticRegression(C=c_val, class_weight="balanced", max_iter=1000, random_state=0)
        clf.fit(xf, y_fit)
        vp = clf.predict_proba(xv)[:, 1]
        ap = float(average_precision_score(y_val, vp))
        if ap > best_vap:
            best_vap, best_c = ap, c_val

    clf = LogisticRegression(C=best_c, class_weight="balanced", max_iter=1000, random_state=0)
    clf.fit(xf, y_fit)
    val_scores = clf.predict_proba(xv)[:, 1].tolist()
    test_scores = clf.predict_proba(xt)[:, 1].tolist()
    th = select_threshold(y_val, val_scores, target_recall=0.90)
    val_m = evaluate(y_val, val_scores, threshold=th)
    test_m = evaluate(y_test, test_scores, threshold=th)
    val_ap = cast(float | None, val_m["average_precision"])
    return _format_eval_metrics(
        name, test_m, {"selected_C": best_c, "val_ap": round(float(val_ap or 0.0), 4)}
    )


def _ensure_leafy_context(root: Path, obs_list: list[Observation]) -> list[Path]:
    if not (root / "data" / "context" / "test").exists():
        snapshot_download(
            repo_id=REPOSITORY,
            revision=REVISION,
            repo_type="dataset",
            local_dir=root,
            allow_patterns=["data/context/**"],
            max_workers=16,
        )
    return [
        root / "data" / "context" / o.image_path.relative_to(root / "data" / "crop")
        for o in obs_list
    ]


def run_leafy_spurge_benchmark(device: str) -> dict[str, Any]:
    root = Path("data/leafy-spurge").resolve()
    parts = partition_observations(read_observations(root), buffer_m=2.0)
    y_fit = [o.label for o in parts.fit]
    y_val = [o.label for o in parts.validation]
    y_test = [o.label for o in parts.test]

    crop_fit = [o.image_path for o in parts.fit]
    crop_val = [o.image_path for o in parts.validation]
    crop_test = [o.image_path for o in parts.test]
    x_fit_b, x_val_b, x_test_b = (
        feature_matrix(crop_fit),
        feature_matrix(crop_val),
        feature_matrix(crop_test),
    )

    base_model = fit_model(parts.fit)
    th_b = select_threshold(y_val, base_model.predict(crop_val), target_recall=0.90)
    results = [
        _format_eval_metrics(
            "Repo_CPU_84feat_LogReg_crop39",
            evaluate(y_test, base_model.predict(crop_test), threshold=th_b),
        )
    ]

    ctx_fit = _ensure_leafy_context(root, parts.fit)
    ctx_val = _ensure_leafy_context(root, parts.validation)
    ctx_test = _ensure_leafy_context(root, parts.test)
    has_ctx = all(p.exists() for p in ctx_test)

    pc = PlantClefBackbone(device=device)
    pc_c = tuple(
        _extract_vit_cls(pc.model, p, size=518, mean=IMAGENET_MEAN, std=IMAGENET_STD, device=device)
        for p in (crop_fit, crop_val, crop_test)
    )
    results.append(
        _fit_probe_and_score_leafy(
            "PlantCLEF_DINOv2_ViTB14_crop39", pc_c[0], y_fit, pc_c[1], y_val, pc_c[2], y_test
        )
    )
    if has_ctx:
        pc_nb = tuple(
            _extract_vit_cls(
                pc.model,
                p,
                size=518,
                mean=IMAGENET_MEAN,
                std=IMAGENET_STD,
                device=device,
                center_crop_px=192,
            )
            for p in (ctx_fit, ctx_val, ctx_test)
        )
        results.append(
            _fit_probe_and_score_leafy(
                "PlantCLEF_DINOv2_ViTB14_crop39_plus_local192_context",
                np.concatenate([pc_c[0], pc_nb[0]], axis=1),
                y_fit,
                np.concatenate([pc_c[1], pc_nb[1]], axis=1),
                y_val,
                np.concatenate([pc_c[2], pc_nb[2]], axis=1),
                y_test,
            )
        )
    del pc
    torch.cuda.empty_cache()

    pd = build_plantdino_vitl16(image_size=256, pretrained=True).to(device)
    pd_c = tuple(
        _extract_vit_cls(pd, p, size=256, mean=PLANTDINO_MEAN, std=PLANTDINO_STD, device=device)
        for p in (crop_fit, crop_val, crop_test)
    )
    results.append(
        _fit_probe_and_score_leafy(
            "PlantDINO_DINOv3_ViTL16_crop39", pd_c[0], y_fit, pd_c[1], y_val, pd_c[2], y_test
        )
    )
    if has_ctx:
        pd512 = build_plantdino_vitl16(image_size=512, pretrained=True).to(device)
        pd_nb = tuple(
            _extract_vit_cls(
                pd512,
                p,
                size=512,
                mean=PLANTDINO_MEAN,
                std=PLANTDINO_STD,
                device=device,
                center_crop_px=192,
            )
            for p in (ctx_fit, ctx_val, ctx_test)
        )
        pd_fl = tuple(
            _extract_vit_cls(
                pd512,
                p,
                size=512,
                mean=PLANTDINO_MEAN,
                std=PLANTDINO_STD,
                device=device,
                center_crop_px=512,
            )
            for p in (ctx_fit, ctx_val, ctx_test)
        )
        results.append(
            _fit_probe_and_score_leafy(
                "PlantDINO_DINOv3_ViTL16_multiscale_crop39_ctx192_ctx512",
                np.concatenate([x_fit_b, pd_c[0], pd_nb[0], pd_fl[0]], axis=1),
                y_fit,
                np.concatenate([x_val_b, pd_c[1], pd_nb[1], pd_fl[1]], axis=1),
                y_val,
                np.concatenate([x_test_b, pd_c[2], pd_nb[2], pd_fl[2]], axis=1),
                y_test,
            )
        )
        del pd512
    del pd
    torch.cuda.empty_cache()
    return {
        "partition_counts": {"fit": len(y_fit), "validation": len(y_val), "test": len(y_test)},
        "results": results,
    }


def _train_mlp_9cls(
    name: str,
    x_tr: np.ndarray,
    y_tr: np.ndarray,
    x_va: np.ndarray,
    y_va: np.ndarray,
    x_te: np.ndarray,
    y_te: np.ndarray,
    elapsed_feat: float,
    device: str,
) -> dict[str, Any]:
    dim = x_tr.shape[1]
    mlp = nn.Sequential(
        nn.LayerNorm(dim), nn.Linear(dim, 512), nn.GELU(), nn.Dropout(0.25), nn.Linear(512, 9)
    ).to(device)
    opt = torch.optim.AdamW(mlp.parameters(), lr=1.2e-3, weight_decay=2e-2)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=22)
    crit = nn.CrossEntropyLoss()
    dl = DataLoader(
        TensorDataset(torch.from_numpy(x_tr), torch.from_numpy(y_tr)), batch_size=256, shuffle=True
    )
    best_f1, best_sd = -1.0, None
    x_va_t = torch.from_numpy(x_va).to(device)
    for _ in range(22):
        mlp.train()
        for xb, yb in dl:
            opt.zero_grad()
            crit(mlp(xb.to(device)), yb.to(device)).backward()
            opt.step()
        sched.step()
        mlp.eval()
        with torch.inference_mode():
            vp = mlp(x_va_t).argmax(dim=1).cpu().numpy()
        vf1 = float(f1_score(y_va, vp, average="macro"))
        if vf1 > best_f1:
            best_f1 = vf1
            best_sd = {k: v.detach().cpu().clone() for k, v in mlp.state_dict().items()}
    assert best_sd is not None
    mlp.load_state_dict(best_sd)
    mlp.eval()
    with torch.inference_mode():
        tp = F.softmax(mlp(torch.from_numpy(x_te).to(device)), dim=-1).cpu().numpy()
    preds = tp.argmax(axis=1)
    aps_8 = [float(average_precision_score((y_te == c).astype(int), tp[:, c])) for c in range(8)]
    return {
        "method": name,
        "test_9class_accuracy": round(float(accuracy_score(y_te, preds)), 4),
        "test_9class_macro_f1": round(float(f1_score(y_te, preds, average="macro")), 4),
        "test_8weed_macro_pr_auc": round(float(np.mean(aps_8)), 4),
        "test_negative_rejection_pr_auc": round(
            float(average_precision_score((y_te == 8).astype(int), tp[:, 8])), 4
        ),
        "feature_extract_seconds": round(elapsed_feat, 1),
    }


def run_deepweeds_benchmark(device: str) -> dict[str, Any]:
    dw_dir = Path("data/gpu-experiments/deepweeds")
    rows = json.loads((dw_dir / "manifest.json").read_text(encoding="utf-8"))
    tr = [r for r in rows if r["split"] == "train"]
    va = [r for r in rows if r["split"] == "val"]
    te = [r for r in rows if r["split"] == "test"]
    y_tr = np.array([int(r["label"]) for r in tr], dtype=np.int64)
    y_va = np.array([int(r["label"]) for r in va], dtype=np.int64)
    y_te = np.array([int(r["label"]) for r in te], dtype=np.int64)
    p_tr = [dw_dir / r["image_path"] for r in tr]
    p_va = [dw_dir / r["image_path"] for r in va]
    p_te = [dw_dir / r["image_path"] for r in te]

    bc = BioClip2Backbone(device=device)
    sp_by_lbl = {int(r["label"]): r["species"] for r in va}
    prompts = [
        f"a field photo of {sp_by_lbl[c]}, invasive rangeland weed in Queensland Australia"
        if c < 8
        else "ordinary rangeland grass, soil, rocks, and native Australian scrub without weeds"
        for c in range(9)
    ]
    zs_logits = (
        bc.encode_images([load_rgb(p) for p in p_te], batch_size=64) @ bc.encode_texts(prompts).T
    )
    del bc
    torch.cuda.empty_cache()

    zs_preds = zs_logits.argmax(axis=1)
    zs_aps = [
        float(average_precision_score((y_te == c).astype(int), zs_logits[:, c])) for c in range(8)
    ]
    results: list[dict[str, Any]] = [
        {
            "method": "BioCLIP2_ViTL14_zeroshot",
            "test_9class_accuracy": round(float(accuracy_score(y_te, zs_preds)), 4),
            "test_9class_macro_f1": round(float(f1_score(y_te, zs_preds, average="macro")), 4),
            "test_8weed_macro_pr_auc": round(float(np.mean(zs_aps)), 4),
        }
    ]

    t0 = time.perf_counter()
    pc = PlantClefBackbone(device=device)
    x_pc = tuple(
        _extract_vit_cls(
            pc.model,
            p,
            size=518,
            mean=IMAGENET_MEAN,
            std=IMAGENET_STD,
            device=device,
            batch_size=32,
        )
        for p in (p_tr, p_va, p_te)
    )
    dt_pc = time.perf_counter() - t0
    del pc
    torch.cuda.empty_cache()
    results.append(
        _train_mlp_9cls(
            "PlantCLEF_DINOv2_ViTB14_probe",
            x_pc[0],
            y_tr,
            x_pc[1],
            y_va,
            x_pc[2],
            y_te,
            dt_pc,
            device,
        )
    )

    t0 = time.perf_counter()
    pd = build_plantdino_vitl16(image_size=256, pretrained=True).to(device)
    x_pd = tuple(
        _extract_vit_cls(
            pd, p, size=256, mean=PLANTDINO_MEAN, std=PLANTDINO_STD, device=device, batch_size=48
        )
        for p in (p_tr, p_va, p_te)
    )
    dt_pd = time.perf_counter() - t0
    del pd
    torch.cuda.empty_cache()
    results.append(
        _train_mlp_9cls(
            "PlantDINO_DINOv3_ViTL16_probe",
            x_pd[0],
            y_tr,
            x_pd[1],
            y_va,
            x_pd[2],
            y_te,
            dt_pd,
            device,
        )
    )

    results.append(
        _train_mlp_9cls(
            "DualFoundation_PlantCLEF_plus_PlantDINO_probe",
            np.concatenate([x_pc[0], x_pd[0]], axis=1),
            y_tr,
            np.concatenate([x_pc[1], x_pd[1]], axis=1),
            y_va,
            np.concatenate([x_pc[2], x_pd[2]], axis=1),
            y_te,
            dt_pc + dt_pd,
            device,
        )
    )
    return {"splits": {"train": len(tr), "val": len(va), "test": len(te)}, "results": results}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument(
        "--out", type=Path, default=Path("runs/gpu-experiments/leafy_spurge_and_deepweeds.json")
    )
    args = ap.parse_args()
    payload = {
        "leafy_spurge": run_leafy_spurge_benchmark(args.device),
        "deepweeds_17509": run_deepweeds_benchmark(args.device),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
