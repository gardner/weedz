"""Dual-GPU v6-Ensemble + SigLIP2-v6 416-site DOC trail-camera and 341 NZ wildlife sweep."""

from __future__ import annotations

import json
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn.functional as F
from PIL import Image

from research.gpu_experiments.v6_common import load_rgb, render_top_sheet
from weedz.classification.nz_screener import (
    COMMON_NAMES,
    NZ_15_WATCHLIST,
    export_review_package,
    mask_trailcam_bars,
)
from weedz.classification.patch_geometry import (
    apply_temperature,
    extract_peak_crop,
    make_transform,
    map_patch_peak_to_image,
    multiscale_boxes,
    pad_to_square,
    smooth_patch_grid,
)
from weedz.classification.patch_mil import PatchMilDetector
from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    Siglip2VisionEncoder,
    SiteConsensusConfig,
    aggregate_site_consensus,
    extract_tight_and_context_crops,
)


@dataclass(frozen=True)
class _EnsembleCal:
    ta: np.ndarray
    sa: np.ndarray
    tb: np.ndarray
    sb: np.ndarray
    ga: int
    gb: int
    tfa: Any
    tfb: Any


def _extract_cal(det_a: PatchMilDetector, det_b: PatchMilDetector) -> _EnsembleCal:
    assert det_a.calibration is not None and det_b.calibration is not None
    ta = np.array(det_a.calibration.temperatures[:15], dtype=np.float32)
    sa = (
        np.array(det_a.calibration.shifts[:15], dtype=np.float32)
        if det_a.calibration.shifts is not None
        else np.zeros(15, dtype=np.float32)
    )
    tb = np.array(det_b.calibration.temperatures[:15], dtype=np.float32)
    sb = (
        np.array(det_b.calibration.shifts[:15], dtype=np.float32)
        if det_b.calibration.shifts is not None
        else np.zeros(15, dtype=np.float32)
    )
    tfa = make_transform(det_a.config.image_size, mean=det_a.config.mean, std=det_a.config.std)
    tfb = make_transform(det_b.config.image_size, mean=det_b.config.mean, std=det_b.config.std)
    return _EnsembleCal(ta, sa, tb, sb, int(det_a.grid_size), int(det_b.grid_size), tfa, tfb)


def _batch_stage1a(
    det_a: PatchMilDetector,
    det_b: PatchMilDetector,
    cal: _EnsembleCal,
    rows: list[dict[str, Any]],
    root: Path,
    is_trailcam: bool,
    device_a: str,
    device_b: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    n = len(rows)
    pa_1a = np.zeros((n, 15), dtype=np.float32)
    pb_1a = np.zeros((n, 15), dtype=np.float32)
    triage_1a = np.zeros((n, 15), dtype=np.float32)
    hm_ens = np.zeros((n, cal.gb, cal.gb, 15), dtype=np.float16)

    for start in range(0, n, 12):
        end = min(n, start + 12)
        ims = [
            mask_trailcam_bars(load_rgb(root / rows[i]["image_path"]))
            if is_trailcam
            else load_rgb(root / rows[i]["image_path"])
            for i in range(start, end)
        ]
        xa = torch.stack([cast(torch.Tensor, cal.tfa(pad_to_square(im))) for im in ims]).to(
            device_a
        )
        xb = torch.stack([cast(torch.Tensor, cal.tfb(pad_to_square(im))) for im in ims]).to(
            device_b
        )
        with torch.autocast("cuda", dtype=torch.bfloat16):
            la, pla = det_a(xa)
            lb, plb = det_b(xb)
        la15 = la[:, :15].float().cpu().numpy()
        lb15 = lb[:, :15].float().cpu().numpy()
        pa_1a[start:end] = apply_temperature(la15, cal.ta, shifts=cal.sa)
        pb_1a[start:end] = apply_temperature(lb15, cal.tb, shifts=cal.sb)
        triage_1a[start:end] = 0.42 * apply_temperature(
            la15, cal.ta, shifts=None
        ) + 0.58 * apply_temperature(lb15, cal.tb, shifts=None)

        pla_g = (
            ((pla[:, :, :15].float().cpu() - torch.from_numpy(cal.sa)) / torch.from_numpy(cal.ta))
            .permute(0, 2, 1)
            .reshape(-1, 15, cal.ga, cal.ga)
        )
        pla_up = F.interpolate(pla_g, size=(cal.gb, cal.gb), mode="bilinear", align_corners=False)
        plb_g = (
            ((plb[:, :, :15].float().cpu() - torch.from_numpy(cal.sb)) / torch.from_numpy(cal.tb))
            .permute(0, 2, 1)
            .reshape(-1, 15, cal.gb, cal.gb)
        )
        hm_ens[start:end] = (
            (0.42 * pla_up + 0.58 * plb_g).permute(0, 2, 3, 1).numpy().astype(np.float16)
        )

    p_1a = 0.42 * pa_1a + 0.58 * pb_1a
    p_clip = np.clip(p_1a, 1e-5, 1.0 - 1e-5)
    return np.log(p_clip / (1.0 - p_clip)), triage_1a, hm_ens


def _group_rows(
    rows: list[dict[str, Any]], triage_1a: np.ndarray, is_trailcam: bool
) -> list[tuple[str, list[int], int, dict[str, Any]]]:
    if not is_trailcam:
        return [(r["sample_id"], [i], i, r) for i, r in enumerate(rows)]
    by_site: dict[str, list[int]] = defaultdict(list)
    for i, r in enumerate(rows):
        by_site[r["location"]].append(i)
    groups: list[tuple[str, list[int], int, dict[str, Any]]] = []
    for loc, idxs in sorted(by_site.items()):
        med_tr = np.median(triage_1a[idxs], axis=0)
        c0 = int(np.argmax(med_tr))
        med_order = np.argsort(triage_1a[idxs, c0])
        rep_i = idxs[int(med_order[len(idxs) // 2])]
        groups.append((f"site:{loc}", idxs, rep_i, rows[rep_i]))
    return groups


def _deep_verify_group(
    rep_im: Image.Image,
    is_trailcam: bool,
    idxs: list[int],
    rep_i: int,
    med_triage: np.ndarray,
    triage_1a: np.ndarray,
    det_a: PatchMilDetector,
    det_b: PatchMilDetector,
    cal: _EnsembleCal,
    siglip_enc: Siglip2VisionEncoder,
    siglip_head: ContextVerifierHead,
    hp_th: dict[str, float],
    device_a: str,
    device_b: str,
) -> tuple[int, float, float, float, float, np.ndarray]:
    work_im = mask_trailcam_bars(rep_im) if is_trailcam else rep_im
    boxes = multiscale_boxes(work_im.width, work_im.height, grid_rc=(3, 3), overlap=0.20)
    ba = torch.stack(
        [cast(torch.Tensor, cal.tfa(pad_to_square(work_im.crop(b)))) for b in boxes]
    ).to(device_a)
    bb = torch.stack(
        [cast(torch.Tensor, cal.tfb(pad_to_square(work_im.crop(b)))) for b in boxes]
    ).to(device_b)
    with torch.autocast("cuda", dtype=torch.bfloat16):
        vla, pla_d = det_a(ba)
        vlb, plb_d = det_b(bb)
    pool_a = det_a.head.pool_patches(pla_d.float().reshape(1, -1, len(det_a.config.classes)))[0][
        :15
    ]
    pool_b = det_b.head.pool_patches(plb_d.float().reshape(1, -1, len(det_b.config.classes)))[0][
        :15
    ]
    fa = (0.5 * vla[:, :15].float().max(dim=0).values + 0.5 * pool_a).cpu().numpy()
    fb = (0.5 * vlb[:, :15].float().max(dim=0).values + 0.5 * pool_b).cpu().numpy()
    p_deep = (
        0.42 * apply_temperature(fa[None, :], cal.ta, shifts=cal.sa)[0]
        + 0.58 * apply_temperature(fb[None, :], cal.tb, shifts=cal.sb)[0]
    )
    if is_trailcam and len(idxs) > 1:
        persist = np.minimum(1.0, (med_triage + 1e-4) / (triage_1a[rep_i] + 1e-4))
        p_blend = p_deep * persist
    else:
        p_blend = p_deep

    best_ci = int(np.argmax([p_blend[c] / max(1e-5, hp_th[NZ_15_WATCHLIST[c]]) for c in range(15)]))
    plb_np = plb_d[:, :, best_ci].float().cpu().numpy()
    best_v, best_val, best_g = 0, -1e9, plb_np[0].reshape(cal.gb, cal.gb)
    for vi in range(len(boxes)):
        g = plb_np[vi].reshape(cal.gb, cal.gb)
        val = float(smooth_patch_grid(g, 3).max())
        if val > best_val:
            best_v, best_val, best_g = vi, val, g
    px, py = map_patch_peak_to_image(best_g, boxes[best_v], rep_im.size, smooth_kernel=3)

    tc, cc, _, _ = extract_tight_and_context_crops(rep_im, (px, py))
    te = torch.from_numpy(siglip_enc.encode([tc], batch_size=2)).to(device_a)
    ce = torch.from_numpy(siglip_enc.encode([cc], batch_size=2)).to(device_a)
    _, np_l = siglip_head(te, ce)
    nonplant_p = float(torch.sigmoid(np_l[0]).item())
    best_p = float(p_blend[best_ci])
    if nonplant_p >= 0.72:
        lo = float(np.log(max(1e-6, best_p) / max(1e-6, 1.0 - best_p)))
        best_p = float(1.0 / (1.0 + np.exp(-(lo - 5.0 * nonplant_p))))
    return best_ci, best_p, nonplant_p, px, py, plb_np[0].reshape(cal.gb, cal.gb)


def _format_finding(
    sid: str,
    rep_path: Path,
    rep_im: Image.Image,
    rep_row: dict[str, Any],
    idxs: list[int],
    is_trailcam: bool,
    best_ci: int,
    best_p: float,
    nonplant_p: float,
    px: float,
    py: float,
    stage: str,
    hm_vis: np.ndarray,
    hp_th: dict[str, float],
    bal_th: dict[str, float],
) -> dict[str, Any]:
    _, box_px = extract_peak_crop(rep_im, (px, py))
    sp = NZ_15_WATCHLIST[best_ci]
    if best_p >= hp_th[sp]:
        tier = "high_precision"
    elif best_p >= bal_th[sp]:
        tier = "balanced"
    else:
        tier = "below_threshold"
    meta = (
        {
            "source": "LILA NZ Trailcams",
            "project": rep_row["project"],
            "location": rep_row["location"],
            "frames_in_consensus": len(idxs),
            "category": rep_row.get("category", ""),
            "license": "CDLA-Permissive-1.0",
        }
        if is_trailcam
        else {
            "source": "iNaturalist NZ wildlife",
            "original_taxon": rep_row["taxon_name"],
            "observer": rep_row["observer"],
            "license": rep_row["photo_license"],
        }
    )
    return {
        "sample_id": sid,
        "image_path": str(rep_path.resolve()),
        "width": rep_im.width,
        "height": rep_im.height,
        "best_species": sp,
        "common_name": COMMON_NAMES.get(sp, ""),
        "best_probability": round(best_p, 5),
        "alert_tier": tier,
        "hp_exceedance_ratio": round(best_p / max(1e-5, hp_th[sp]), 3),
        "nonplant_probability": round(nonplant_p, 4),
        "best_peak_xy": [round(px, 4), round(py, 4)],
        "best_box_px": list(box_px),
        "stage_reached": stage,
        "metadata": meta,
        "_heatmap": hm_vis,
    }


@torch.inference_mode()
def sweep_ensemble_lila_and_wildlife(
    det_a: PatchMilDetector,
    det_b: PatchMilDetector,
    siglip_enc: Siglip2VisionEncoder,
    siglip_head: ContextVerifierHead,
    lila_dir: Path,
    inat_dir: Path,
    out_dir: Path,
    device_a: str,
    device_b: str,
    *,
    hp_th: dict[str, float],
    bal_th: dict[str, float],
) -> dict[str, Any]:
    """Run dual-GPU ensemble + SigLIP2-v6 sweep on 416 DOC sites and 341 NZ wildlife photos."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cal = _extract_cal(det_a, det_b)

    def _run_corpus(
        rows: list[dict[str, Any]], root: Path, is_trailcam: bool
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        t0 = time.perf_counter()
        logodds_1a, triage_1a, hm_ens = _batch_stage1a(
            det_a, det_b, cal, rows, root, is_trailcam, device_a, device_b
        )
        groups = _group_rows(rows, triage_1a, is_trailcam)
        findings: list[dict[str, Any]] = []
        deep_cnt = 0

        for sid, idxs, rep_i, rep_row in groups:
            rep_path = root / rep_row["image_path"]
            rep_im = load_rgb(rep_path)
            if len(idxs) > 1:
                cons = aggregate_site_consensus(
                    hm_ens[idxs].astype(np.float32),
                    logodds_1a[idxs],
                    rep_im.size,
                    config=SiteConsensusConfig(quantile=0.50, smooth_kernel=3),
                )
                base_lo = cons["consensus_logits"]
                px, py = cons["best_peak_xy"]
                hm_best = cons["consensus_heatmap"]
                med_tr = np.median(triage_1a[idxs], axis=0)
            else:
                i0 = idxs[0]
                base_lo = logodds_1a[i0]
                hm_best = hm_ens[i0].astype(np.float32)
                ci0 = int(np.argmax(base_lo))
                px, py = map_patch_peak_to_image(
                    hm_best[:, :, ci0],
                    (0, 0, rep_im.width, rep_im.height),
                    rep_im.size,
                    smooth_kernel=3,
                )
                med_tr = triage_1a[i0]

            base_probs = 1.0 / (1.0 + np.exp(-np.clip(base_lo, -30.0, 30.0)))
            best_ci = int(np.argmax(base_probs))
            best_p = float(base_probs[best_ci])
            hm_vis = hm_best[:, :, best_ci]
            nonplant_p = 0.0
            stage = "site_consensus_triage" if is_trailcam else "stage1a_triage"

            if float(med_tr.max()) >= 0.08 or best_p >= 0.20 * bal_th[NZ_15_WATCHLIST[best_ci]]:
                deep_cnt += 1
                best_ci, best_p, nonplant_p, px, py, hm_vis = _deep_verify_group(
                    rep_im,
                    is_trailcam,
                    idxs,
                    rep_i,
                    med_tr,
                    triage_1a,
                    det_a,
                    det_b,
                    cal,
                    siglip_enc,
                    siglip_head,
                    hp_th,
                    device_a,
                    device_b,
                )
                stage = "ensemble_stage2_hardware_verified"

            findings.append(
                _format_finding(
                    sid,
                    rep_path,
                    rep_im,
                    rep_row,
                    idxs,
                    is_trailcam,
                    best_ci,
                    best_p,
                    nonplant_p,
                    px,
                    py,
                    stage,
                    hm_vis,
                    hp_th,
                    bal_th,
                )
            )

        elapsed = time.perf_counter() - t0
        return findings, {
            "frames_screened": len(rows),
            "groups_screened": len(groups),
            "sent_to_deep_and_stage2": deep_cnt,
            "total_seconds": round(elapsed, 2),
            "ms_per_frame": round(elapsed / max(1, len(rows)) * 1000.0, 1),
        }

    lila_rows = [
        r for r in json.loads((lila_dir / "manifest.json").read_text()) if r.get("is_color", True)
    ]
    inat_rows = [
        r
        for r in json.loads((inat_dir / "manifest.json").read_text())
        if r["role"] == "incidental" and r["split"] != "train"
    ]
    lila_f, lila_st = _run_corpus(lila_rows, lila_dir, is_trailcam=True)
    inat_f, inat_st = _run_corpus(inat_rows, inat_dir, is_trailcam=False)

    lila_ranked = sorted(lila_f, key=lambda x: (-x["hp_exceedance_ratio"], -x["best_probability"]))
    inat_ranked = sorted(inat_f, key=lambda x: (-x["hp_exceedance_ratio"], -x["best_probability"]))
    render_top_sheet(
        lila_ranked, out_dir / "contact_sheets" / "sweep_v6_ensemble_lila_416sites_top12.jpg", 12
    )
    render_top_sheet(
        inat_ranked, out_dir / "contact_sheets" / "sweep_v6_ensemble_inat_wildlife_top12.jpg", 12
    )
    return _summarize_sweep(
        lila_f, lila_st, lila_ranked, inat_f, inat_st, inat_ranked, hp_th, bal_th, out_dir
    )


def _summarize_sweep(
    lila_f: list[dict[str, Any]],
    lila_st: dict[str, Any],
    lila_ranked: list[dict[str, Any]],
    inat_f: list[dict[str, Any]],
    inat_st: dict[str, Any],
    inat_ranked: list[dict[str, Any]],
    hp_th: dict[str, float],
    bal_th: dict[str, float],
    out_dir: Path,
) -> dict[str, Any]:
    sp_dist = Counter(
        f["best_species"]
        for f in (lila_f + inat_f)
        if f["best_probability"] >= bal_th[f["best_species"]]
    )
    all_clean = [{k: v for k, v in item.items() if k != "_heatmap"} for item in (lila_f + inat_f)]
    top_export = sorted(
        all_clean, key=lambda r: (-r["hp_exceedance_ratio"], -r["best_probability"])
    )[:150]
    receipt = export_review_package(
        top_export,
        out_dir / "review_batch",
        title="Weedz v6 Dual-Foundation (Pl@ntDINO 768px + SigLIP2-v6) Review Batch",
        max_items=150,
    )
    summary = {
        "ensemble_val_thresholds": {
            "high_precision_1pct_val_fpr": {k: round(v, 6) for k, v in hp_th.items()},
            "balanced_3pct_val_fpr": {k: round(v, 6) for k, v in bal_th.items()},
        },
        "lila_416_sites": {
            **lila_st,
            "sites_high_precision": sum(
                f["best_probability"] >= hp_th[f["best_species"]] for f in lila_f
            ),
            "sites_balanced": sum(
                f["best_probability"] >= bal_th[f["best_species"]] for f in lila_f
            ),
            "sites_posterior_p050": sum(f["best_probability"] >= 0.50 for f in lila_f),
            "top12": [{k: v for k, v in r.items() if k != "_heatmap"} for r in lila_ranked[:12]],
        },
        "inat_wildlife_341": {
            **inat_st,
            "photos_high_precision": sum(
                f["best_probability"] >= hp_th[f["best_species"]] for f in inat_f
            ),
            "photos_balanced": sum(
                f["best_probability"] >= bal_th[f["best_species"]] for f in inat_f
            ),
            "photos_posterior_p050": sum(f["best_probability"] >= 0.50 for f in inat_f),
            "top12": [{k: v for k, v in r.items() if k != "_heatmap"} for r in inat_ranked[:12]],
        },
        "balanced_species_breakdown": dict(sp_dist.most_common()),
        "review_package": receipt,
    }
    (out_dir / "sweep_summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary
