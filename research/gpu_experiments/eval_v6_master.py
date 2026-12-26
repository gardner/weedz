"""Master v6 Benchmark & Dual-Backbone Ensemble + SigLIP2-v6 Trail-Camera Sweep."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any

import numpy as np
import torch
from sklearn.metrics import average_precision_score
from torch.utils.data import DataLoader

from research.gpu_experiments.eval_v6_sweep import sweep_ensemble_lila_and_wildlife
from research.gpu_experiments.metrics import TARGETS, evaluate_incidental_cohort, recall_at_fpr
from research.gpu_experiments.v6_common import (
    FERN_CLASSES,
    SIGLIP2_WEIGHTS,
    BatchMultiscaleDataset,
    allow_truncated_images,
    danish_ground_truth,
    load_saved_detector,
    make_label_vec_65,
    score_danish_metrics,
)
from weedz.classification.nz_screener import (
    NZ_15_UNDERSTORY_V5,
    NZ_15_WATCHLIST,
    NZ_20_LOOKALIKES_V6,
)
from weedz.classification.patch_geometry import (
    apply_temperature,
    map_patch_peak_to_image,
    smooth_patch_grid,
)
from weedz.classification.patch_mil import PatchMilDetector
from weedz.classification.stage2_verifier import ContextVerifierHead, Siglip2VisionEncoder


def _extract_batch_peaks(
    pl_np: np.ndarray, boxes_np: np.ndarray, sizes_np: np.ndarray, g_sz: int
) -> np.ndarray:
    b, v, _, _ = pl_np.shape
    out = np.zeros((b, 3, 2), dtype=np.float32)
    for bi in range(b):
        w_im, h_im = int(sizes_np[bi, 0]), int(sizes_np[bi, 1])
        for ci in range(3):
            best_v, best_val, best_g = 0, -1e9, pl_np[bi, 0, :, ci].reshape(g_sz, g_sz)
            for vi in range(v):
                g = pl_np[bi, vi, :, ci].reshape(g_sz, g_sz)
                val = float(smooth_patch_grid(g, 3).max())
                if val > best_val:
                    best_v, best_val, best_g = vi, val, g
            bx = boxes_np[bi, best_v]
            out[bi, ci] = map_patch_peak_to_image(
                best_g,
                (int(bx[0]), int(bx[1]), int(bx[2]), int(bx[3])),
                (w_im, h_im),
                smooth_kernel=3,
            )
    return out


@torch.inference_mode()
def infer_calibrated_15(
    det: PatchMilDetector,
    paths: list[Path],
    device: str,
    *,
    grid_rc: tuple[int, int] = (3, 3),
    need_peaks_top3: bool = False,
) -> tuple[np.ndarray, np.ndarray | None]:
    det.eval()
    assert det.calibration is not None
    temps15 = np.array(det.calibration.temperatures[:15], dtype=np.float32)
    shifts15 = (
        np.array(det.calibration.shifts[:15], dtype=np.float32)
        if det.calibration.shifts is not None
        else None
    )
    g_sz = int(det.grid_size)
    n_cls = len(det.config.classes)
    bs = 1 if det.config.image_size >= 768 else 4
    ds = BatchMultiscaleDataset(
        paths, det.config.image_size, det.config.mean, det.config.std, grid_rc
    )
    dl = DataLoader(ds, batch_size=bs, shuffle=False, num_workers=6, pin_memory=True)

    probs_out = []
    t3_idx = [NZ_15_WATCHLIST.index(t) for t in TARGETS]
    peaks_list: list[np.ndarray] = []

    for views, boxes_b, sizes_b in dl:
        b, v, c, h, w = views.shape
        flat = views.view(b * v, c, h, w).to(device, non_blocking=True)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            vl, pl = det(flat)
        vl_b = vl.float().view(b, v, n_cls)
        pl_b = pl.float().view(b, v, pl.shape[1], n_cls)
        pooled15 = det.head.pool_patches(pl_b.view(b, v * pl.shape[1], n_cls))[:, :15]
        fused15 = (0.5 * vl_b[:, :, :15].max(dim=1).values + 0.5 * pooled15).cpu().numpy()
        probs_out.append(apply_temperature(fused15, temps15, shifts=shifts15))
        if need_peaks_top3:
            peaks_list.append(
                _extract_batch_peaks(
                    pl_b[:, :, :, t3_idx].cpu().numpy(), boxes_b.numpy(), sizes_b.numpy(), g_sz
                )
            )

    peaks = np.concatenate(peaks_list, axis=0) if need_peaks_top3 else None
    return np.concatenate(probs_out, axis=0), peaks


def _score_nz65(
    name: str,
    probs15: np.ndarray,
    test_y15: np.ndarray,
    test_cls: list[str],
    test_roles: list[str],
) -> dict[str, Any]:
    is_fern = np.array([c in FERN_CLASSES for c in test_cls], dtype=np.bool_)
    is_us15 = np.array([c in NZ_15_UNDERSTORY_V5 for c in test_cls], dtype=np.bool_)
    is_v6_20 = np.array([c in NZ_20_LOOKALIKES_V6 for c in test_cls], dtype=np.bool_)
    is_hw = np.array([r == "nonplant_hardware_v6" for r in test_roles], dtype=np.bool_)
    ci_asp = NZ_15_WATCHLIST.index("Asparagus scandens")

    aps, r1s, r5s = [], [], []
    per_weed: dict[str, Any] = {}
    for ci, sp in enumerate(NZ_15_WATCHLIST):
        y = test_y15[:, ci].astype(int)
        s = probs15[:, ci]
        ap = float(average_precision_score(y, s))
        r1, _ = recall_at_fpr(y, s, 0.01)
        r5, _ = recall_at_fpr(y, s, 0.05)
        aps.append(ap)
        r1s.append(r1)
        r5s.append(r5)
        per_weed[sp] = {
            "pr_auc": round(ap, 4),
            "rec_at_1pct_fpr": round(r1, 4),
            "rec_at_5pct_fpr": round(r5, 4),
        }

    return {
        "model": name,
        "macro_15weed_pr_auc": round(float(np.mean(aps)), 4),
        "macro_15weed_rec_at_1pct_fpr": round(float(np.mean(r1s)), 4),
        "macro_15weed_rec_at_5pct_fpr": round(float(np.mean(r5s)), 4),
        "asparagus_fpr_on_unseen_ferns_at_p0.50": round(
            float((probs15[is_fern, ci_asp] >= 0.50).mean()), 4
        ),
        "any15weed_fpr_on_unseen_understory15_at_p0.50": round(
            float((probs15[is_us15].max(axis=1) >= 0.50).mean()), 4
        ),
        "any15weed_fpr_on_unseen_v6_lookalikes20_at_p0.50": round(
            float((probs15[is_v6_20].max(axis=1) >= 0.50).mean()), 4
        ),
        "any15weed_fpr_on_unseen_hardware_at_p0.50": round(
            float((probs15[is_hw].max(axis=1) >= 0.50).mean()), 4
        )
        if is_hw.any()
        else None,
        "per_weed": per_weed,
    }


@torch.inference_mode()
def fit_ensemble_val_thresholds(
    det_a: PatchMilDetector,
    det_b: PatchMilDetector,
    val_paths: list[Path],
    val_y15: np.ndarray,
    device_a: str,
    device_b: str,
) -> tuple[dict[str, float], dict[str, float]]:
    va, _ = infer_calibrated_15(det_a, val_paths, device_a, grid_rc=(3, 3))
    vb, _ = infer_calibrated_15(det_b, val_paths, device_b, grid_rc=(3, 3))
    vp = 0.42 * va + 0.58 * vb
    hp_th: dict[str, float] = {}
    bal_th: dict[str, float] = {}
    for ci, sp in enumerate(NZ_15_WATCHLIST):
        neg = vp[val_y15[:, ci] == 0, ci]
        hp_th[sp] = max(1e-5, float(np.quantile(neg, 0.99)))
        bal_th[sp] = max(1e-5, float(np.quantile(neg, 0.97)))
    return hp_th, bal_th


def _load_nz_val_and_test(
    base: Path,
) -> tuple[list[Path], np.ndarray, list[Path], list[str], list[str], np.ndarray]:
    sources = [
        base / "nz_inat_v2",
        base / "nz_15weeds_v4",
        base / "nz_understory_v5",
        base / "nz_lookalikes_v6",
        base / "nz_textures_v3",
        base / "nz_lookalikes_v6/hardware_negatives",
    ]
    val_paths, val_y = [], []
    test_paths, test_cls, test_roles, test_y = [], [], [], []
    for root in sources:
        for r in json.loads((root / "manifest.json").read_text(encoding="utf-8")):
            if r["split"] == "val":
                val_paths.append(root / r["image_path"])
                val_y.append(make_label_vec_65(r["class_key"])[:15])
            elif r["split"] == "test":
                test_paths.append(root / r["image_path"])
                test_cls.append(r["class_key"])
                test_roles.append(r.get("role", ""))
                test_y.append(make_label_vec_65(r["class_key"])[:15])
    return val_paths, np.stack(val_y), test_paths, test_cls, test_roles, np.stack(test_y)


def _eval_all_cohorts(
    args: argparse.Namespace,
    base: Path,
    test_paths: list[Path],
    test_cls: list[str],
    test_roles: list[str],
    test_y15: np.ndarray,
) -> dict[str, Any]:
    inc_rows = json.loads((base / "nz_incidental_heldout/manifest.json").read_text())
    inc_paths = [base / "nz_incidental_heldout" / r["image_path"] for r in inc_rows]
    t3_idx = [NZ_15_WATCHLIST.index(t) for t in TARGETS]
    dan_rows = json.loads((base / "danish_zeroshot_eval/manifest.json").read_text())
    dan_paths = [base / "danish_zeroshot_eval" / r["image_path"] for r in dan_rows]
    y_b, y_l, is_neg = danish_ground_truth(dan_rows)
    ci_b = NZ_15_WATCHLIST.index("Cytisus scoparius")
    ci_l = NZ_15_WATCHLIST.index("Lupinus polyphyllus")

    models = [
        ("v4_ViTB14_30cls", args.v4_dir, args.device_a),
        ("v5b_PlantDINO_512px_45cls", args.v5b_dir, args.device_a),
        ("v6a_ViTB14_518px_65cls_AffineCal", args.v6a_dir, args.device_a),
        ("v6b_PlantDINO_768px_48x48_65cls_AffineCal", args.v6b_dir, args.device_b),
    ]
    cache_te: dict[str, np.ndarray] = {}
    cache_inc: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    cache_dan: dict[str, dict[str, tuple[np.ndarray, float]]] = {"3x3": {}, "4x4": {}}
    nz65_res, inc_res, dan_res = [], [], []

    for name, mdir, dev in models:
        det = load_saved_detector(mdir, dev)
        tp, _ = infer_calibrated_15(det, test_paths, dev, grid_rc=(3, 3))
        ip, ipeaks = infer_calibrated_15(det, inc_paths, dev, grid_rc=(3, 3), need_peaks_top3=True)
        assert ipeaks is not None
        cache_te[name] = tp
        cache_inc[name] = (ip, ipeaks)
        nz65_res.append(_score_nz65(name, tp, test_y15, test_cls, test_roles))
        ir = evaluate_incidental_cohort(ip[:, t3_idx], ipeaks, inc_rows)
        inc_res.append({"model": name, **{k: v for k, v in ir.items() if k != "per_target"}})
        for tag, grid in (("3x3", (3, 3)), ("4x4", (4, 4))):
            t0 = time.perf_counter()
            dp, _ = infer_calibrated_15(det, dan_paths, dev, grid_rc=grid)
            dt = time.perf_counter() - t0
            cache_dan[tag][name] = (dp, dt)
            dan_res.append(
                score_danish_metrics(
                    f"{name}_{tag}",
                    dp[:, ci_b],
                    dp[:, ci_l],
                    dp.max(axis=1),
                    y_b,
                    y_l,
                    is_neg,
                    dan_rows,
                    dt,
                    pred_top15=[NZ_15_WATCHLIST[int(i)] for i in np.argmax(dp, axis=1)],
                )
            )
        del det
        torch.cuda.empty_cache()

    ka, kb = "v6a_ViTB14_518px_65cls_AffineCal", "v6b_PlantDINO_768px_48x48_65cls_AffineCal"
    ens = "v6_Ensemble_ViTB14_plus_PlantDINO_768px_AffineCal"
    nz65_res.append(
        _score_nz65(ens, 0.42 * cache_te[ka] + 0.58 * cache_te[kb], test_y15, test_cls, test_roles)
    )
    ip_e = 0.42 * cache_inc[ka][0] + 0.58 * cache_inc[kb][0]
    ir_e = evaluate_incidental_cohort(ip_e[:, t3_idx], cache_inc[kb][1], inc_rows)
    inc_res.append({"model": ens, **{k: v for k, v in ir_e.items() if k != "per_target"}})
    for tag in ("3x3", "4x4"):
        dp_e = 0.42 * cache_dan[tag][ka][0] + 0.58 * cache_dan[tag][kb][0]
        dt_e = max(cache_dan[tag][ka][1], cache_dan[tag][kb][1])
        dan_res.append(
            score_danish_metrics(
                f"{ens}_{tag}",
                dp_e[:, ci_b],
                dp_e[:, ci_l],
                dp_e.max(axis=1),
                y_b,
                y_l,
                is_neg,
                dan_rows,
                dt_e,
                pred_top15=[NZ_15_WATCHLIST[int(i)] for i in np.argmax(dp_e, axis=1)],
            )
        )
    return {
        "benchmark": "weedz-open-datasets-v6-comprehensive",
        "date": "2026-12-26",
        "nz_65class_heldout_test": {"n_test_images": len(test_paths), "results": nz65_res},
        "nz_multiscale_incidental_heldout": inc_res,
        "danish_12mp_real_clutter_zeroshot": dan_res,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--v4-dir", type=Path, default=Path("runs/nz-15weed-v4/model"))
    ap.add_argument(
        "--v5b-dir", type=Path, default=Path("runs/nz-v5b-plantdino-vitl16-45cls/model")
    )
    ap.add_argument("--v6a-dir", type=Path, default=Path("runs/nz-v6a-clean-vitb14-65cls/model"))
    ap.add_argument("--v6b-dir", type=Path, default=Path("runs/nz-v6b-plantdino-768px-65cls/model"))
    ap.add_argument("--siglip-v6", type=Path, default=Path("runs/nz-v6-siglip2-verifier/head.pt"))
    ap.add_argument("--device-a", default="cuda:0")
    ap.add_argument("--device-b", default="cuda:1")
    ap.add_argument("--sweep-only", action="store_true")
    ap.add_argument(
        "--reuse-thresholds-from",
        type=Path,
        help="Optional sweep_summary.json to load pre-fit ensemble validation thresholds.",
    )
    ap.add_argument(
        "--out", type=Path, default=Path("benchmarks/open-datasets-v6-comprehensive-20261226.json")
    )
    args = ap.parse_args()
    allow_truncated_images()
    base = Path("data/gpu-experiments")
    val_paths, val_y15, test_paths, test_cls, test_roles, test_y15 = _load_nz_val_and_test(base)
    if args.sweep_only and args.out.exists():
        payload: dict[str, Any] = json.loads(args.out.read_text(encoding="utf-8"))
    else:
        payload = _eval_all_cohorts(args, base, test_paths, test_cls, test_roles, test_y15)

    det_a = load_saved_detector(args.v6a_dir, args.device_a)
    det_b = load_saved_detector(args.v6b_dir, args.device_b)
    if args.reuse_thresholds_from is not None and args.reuse_thresholds_from.exists():
        saved_th = json.loads(args.reuse_thresholds_from.read_text(encoding="utf-8"))[
            "ensemble_val_thresholds"
        ]
        hp_th = {str(k): float(v) for k, v in saved_th["high_precision_1pct_val_fpr"].items()}
        bal_th = {str(k): float(v) for k, v in saved_th["balanced_3pct_val_fpr"].items()}
    else:
        hp_th, bal_th = fit_ensemble_val_thresholds(
            det_a, det_b, val_paths, val_y15, args.device_a, args.device_b
        )
    sig_enc = Siglip2VisionEncoder(SIGLIP2_WEIGHTS, device=args.device_a)
    hs = torch.load(args.siglip_v6, map_location=args.device_a, weights_only=True)
    sig_head = ContextVerifierHead(
        embed_dim=1152, num_classes=int(hs["species_head.weight"].shape[0]), hidden_dim=512
    ).to(args.device_a)
    sig_head.load_state_dict(hs)
    sig_head.eval()

    sweep_res = sweep_ensemble_lila_and_wildlife(
        det_a,
        det_b,
        sig_enc,
        sig_head,
        base / "lila_large_sweep",
        base / "nz_inat_v2",
        Path("runs/nz-v6-ensemble/sweep"),
        args.device_a,
        args.device_b,
        hp_th=hp_th,
        bal_th=bal_th,
    )
    payload.pop("lila_416site_and_341wildlife_v6_ensemble_sweep", None)
    payload["lila_416site_and_wildlife_test_v6_ensemble_sweep"] = {
        "ensemble_val_thresholds": sweep_res["ensemble_val_thresholds"],
        "lila_hp_sites": sweep_res["lila_416_sites"]["sites_high_precision"],
        "lila_bal_sites": sweep_res["lila_416_sites"]["sites_balanced"],
        "lila_posterior_p050_sites": sweep_res["lila_416_sites"]["sites_posterior_p050"],
        "lila_sent_to_deep_and_stage2": sweep_res["lila_416_sites"]["sent_to_deep_and_stage2"],
        "wildlife_test_count": sweep_res["inat_wildlife_test"]["frames_screened"],
        "wildlife_hp": sweep_res["inat_wildlife_test"]["photos_high_precision"],
        "wildlife_bal": sweep_res["inat_wildlife_test"]["photos_balanced"],
        "wildlife_posterior_p050": sweep_res["inat_wildlife_test"]["photos_posterior_p050"],
        "balanced_species_breakdown": sweep_res["balanced_species_breakdown"],
        "lila_top12": sweep_res["lila_416_sites"]["top12"],
    }
    for extra_key, extra_p in (
        (
            "imageweeds_human_boxes_benchmark",
            Path("runs/gpu-experiments/imageweeds_boxes/results.json"),
        ),
        (
            "leafy_spurge_and_deepweeds_benchmarks",
            Path("runs/gpu-experiments/leafy_spurge_and_deepweeds.json"),
        ),
        ("siglip2_v6_hardware_verifier", Path("runs/nz-v6-siglip2-verifier/results.json")),
    ):
        if extra_p.exists():
            payload[extra_key] = json.loads(extra_p.read_text(encoding="utf-8"))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
