"""ImageWeeds v2 primary138 benchmark for development-fitted Patch-MIL + point-seeded SAM 2.1."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import time
from collections.abc import Sequence
from importlib.metadata import distribution
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from weedz.classification.patch_geometry import map_patch_peak_to_image, smooth_patch_grid
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.screener_cli import build_backbone_for_config
from weedz.contract import Annotation
from weedz.discovery.inference import file_sha256
from weedz.region_evaluation.geometry import Box, box_iou
from weedz.region_evaluation.matching import Matching, match_regions
from weedz.segmentation import sam2 as sam2_meta
from weedz.validation.agri import LIBRARIES, Tallies, configuration, installed
from weedz.validation.agri_models import release_cuda
from weedz.validation.cocostuff_data import atomic_file
from weedz.validation.fingerprint import (
    imported_sources,
    pipeline_fingerprint,
    require_stored_orientation,
)
from weedz.validation.gates import apply_development_gates, cohort_sha256, hash_split_metrics
from weedz.validation.imageweeds import BUDGET, IOU, LIMITS, Item, load_items
from weedz.validation.metrics import Rate
from weedz.validation.registry import Check, RunContext, register
from weedz.validation.scorecard import CheckResult
from weedz.validation.splits import split_of

REGIONS_V6 = "imageweeds-v6-region-recovery"
SPECIES_V6 = "imageweeds-v6-species"
IMAGEWEEDS_SPECIES = (
    "Amaranthus retroflexus",
    "Amaranthus tuberculatus",
    "Ambrosia artemisiifolia",
    "Bassia scoparia",
    "Erigeron canadensis",
)
PATCH_MIL_DIR = Path("imageweeds/models/v6-patch-mil-dev")
SAM2_PATH = Path("imageweeds/models/sam2.1_hiera_tiny.pt")
MANIFEST_SHA = "6795f4b3fb224ac5698fca522f29fef040a14b115a3b909cd7a23bc840d06c3c"
WEIGHTS_SHA = "71061cad4f6bed9f3576eb337e2a195ca258f6a33943239f4ad7fd69f6564d23"
MODEL_INPUTS: dict[Path, str] = {
    PATCH_MIL_DIR / "manifest.json": MANIFEST_SHA,
    PATCH_MIL_DIR / "weights.pt": WEIGHTS_SHA,
    SAM2_PATH: sam2_meta.CHECKPOINT_SHA256,
}
PEAK_PROPOSAL_FLOOR = 0.08
PEAK_PER_SPECIES = 4
NMS_IOU = 0.88
POINT_TOLERANCE = 0.02
logger = logging.getLogger(__name__)


class PeakProposal(BaseModel):
    model_config = ConfigDict(frozen=True)

    species: str
    probability: float
    tier: str
    peak_xy: tuple[float, float]
    box: Box


class ImageWeedsV6Evidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    species_probs: dict[str, float]
    species_tiers: dict[str, str]
    species_peaks: dict[str, tuple[float, float]]
    proposals: list[PeakProposal]
    inference_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)


def verify_models(data_root: Path) -> dict[str, str]:
    verified: dict[str, str] = {}
    for rel_path, expected in MODEL_INPUTS.items():
        full = data_root / rel_path
        if not full.is_file():
            raise FileNotFoundError(f"Link ImageWeeds v6 model at {rel_path} under --data-root")
        if file_sha256(full) != expected:
            raise ValueError(f"ImageWeeds v6 model checksum mismatch: {rel_path}")
        verified[rel_path.as_posix()] = expected
    return verified


def _strata(item: Item, note: Annotation) -> tuple[str, ...]:
    return "all", f"crop:{item.crop}", f"taxon:{note.taxon}"


def _point_in_box(peak_xy: tuple[float, float], box: Box, size: tuple[int, int]) -> bool:
    w, h = size
    px, py = peak_xy[0] * w, peak_xy[1] * h
    tx, ty = POINT_TOLERANCE * w, POINT_TOLERANCE * h
    return (box[0] - tx) <= px <= (box[2] + tx) and (box[1] - ty) <= py <= (box[3] + ty)


def _matching(item: Item, proposals: Sequence[PeakProposal]) -> Matching:
    boxes = [p.box for p in proposals[:BUDGET]]
    overlaps = [
        [box_iou(note.box, bx) for bx in boxes] for note in item.boxes if note.box is not None
    ]
    return match_regions(overlaps, threshold=IOU, proposal_count=len(boxes))


def region_metrics_v6(
    items: Sequence[Item], evidence_map: dict[str, ImageWeedsV6Evidence]
) -> list[Rate]:
    tally = Tallies()
    for item in items:
        ev = evidence_map[item.source_id]
        with Image.open(item.image) as im:
            size = im.size
        hits = {m.truth for m in _matching(item, ev.proposals).matches}
        cand_peaks = [p.peak_xy for p in ev.proposals]
        for index, note in enumerate(item.boxes):
            if note.box is None:
                continue
            strata = _strata(item, note)
            sp_peak = ev.species_peaks.get(note.taxon or "")
            all_peaks = ([sp_peak] if sp_peak is not None else []) + cand_peaks
            in_box = any(_point_in_box(pk, note.box, size) for pk in all_peaks)
            tally.add("peak_in_box_recall", in_box, strata)
            tally.add("sam2_box_recall", index in hits, strata)
    return tally.metrics()


def species_metrics_v6(
    items: Sequence[Item], evidence_map: dict[str, ImageWeedsV6Evidence]
) -> list[Rate]:
    tally = Tallies()
    for name in ("conditional_top1", "conditional_top5"):
        tally.counts[name, "all"] = [0, 0]
    for item in items:
        ev = evidence_map[item.source_id]
        matched = {m.truth: m.proposal for m in _matching(item, ev.proposals).matches}
        ranked_all = [
            sp for sp, _ in sorted(ev.species_probs.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        top5 = set(ranked_all[:5])
        present = {note.taxon for note in item.boxes if note.taxon is not None}

        for index, note in enumerate(item.boxes):
            strata = _strata(item, note)
            correct = False
            if index in matched:
                prop = ev.proposals[matched[index]]
                correct = prop.species == note.taxon
                tally.add("conditional_top1", correct, strata)
                tally.add("conditional_top5", note.taxon in top5, strata)
            tally.add("localized_and_identified", correct, strata)

        for taxon in sorted(present):
            strata = ("all", f"crop:{item.crop}", f"taxon:{taxon}")
            tally.add("image_species_max_score_at5", taxon in top5, strata)
            is_bal = ev.species_tiers.get(taxon) in {"balanced", "high_precision"}
            tally.add("image_species_balanced_recall", is_bal, strata)

        for taxon in IMAGEWEEDS_SPECIES:
            if taxon not in present:
                is_bal = ev.species_tiers.get(taxon) in {"balanced", "high_precision"}
                tally.add(
                    "image_species_balanced_false_alarm_rate",
                    is_bal,
                    ("all", f"crop:{item.crop}", f"taxon:{taxon}"),
                )
    return tally.metrics()


def _local_peaks(
    grid: np.ndarray, crop_box: tuple[int, int, int, int], size: tuple[int, int], count: int
) -> list[tuple[float, float]]:
    sm = smooth_patch_grid(grid, 3)
    h, w = sm.shape
    work = sm.copy()
    peaks: list[tuple[float, float]] = []
    for _ in range(count):
        flat = int(np.argmax(work))
        r, c = divmod(flat, w)
        sub = np.full_like(sm, -1e9)
        r0, r1 = max(0, r - 1), min(h, r + 2)
        c0, c1 = max(0, c - 1), min(w, c + 2)
        sub[r0:r1, c0:c1] = sm[r0:r1, c0:c1]
        peaks.append(map_patch_peak_to_image(sub, crop_box, size, smooth_kernel=1))
        work[max(0, r - 3) : min(h, r + 4), max(0, c - 3) : min(w, c + 4)] = -1e9
    return peaks


def _mask_to_box(mask: np.ndarray) -> Box | None:
    ys, xs = np.nonzero(mask > 0)
    if len(xs) < 9:
        return None
    return (float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1))


def _load_sam2_predictor(checkpoint: Path, device: str) -> Any:
    installed_meta = json.loads(distribution("sam-2").read_text("direct_url.json") or "{}")
    if installed_meta.get("vcs_info", {}).get("commit_id") != sam2_meta.CODE_REVISION:
        raise ValueError("Install the pinned official SAM2 source revision")
    build_sam2 = importlib.import_module("sam2.build_sam").build_sam2
    predictor_cls = importlib.import_module("sam2.sam2_image_predictor").SAM2ImagePredictor
    model = build_sam2(sam2_meta.CONFIG, str(checkpoint), device=device, apply_postprocessing=False)
    return predictor_cls(model)


def _tier_for(det: PatchMilDetector, species: str, prob: float) -> str:
    cal = det.calibration
    if cal is None:
        if prob > 0.75:
            return "high_precision"
        return "balanced" if prob > 0.50 else "below_threshold"
    if prob > max(1e-5, cal.high_precision_thresholds[species]):
        return "high_precision"
    if prob > max(1e-5, cal.balanced_thresholds[species]):
        return "balanced"
    return "below_threshold"


def _score_crop_species(det: PatchMilDetector, image: Image.Image, box: Box, device: str) -> str:
    w, h = image.size
    bw, bh = max(16.0, box[2] - box[0]), max(16.0, box[3] - box[1])
    pad_x, pad_y = 0.18 * bw, 0.18 * bh
    crop = image.crop(
        (
            max(0, round(box[0] - pad_x)),
            max(0, round(box[1] - pad_y)),
            min(w, round(box[2] + pad_x)),
            min(h, round(box[3] + pad_y)),
        )
    )
    res = det.predict_image(crop, device=device, multiscale=False)
    return str(res["best_species"])


def _sam2_species_boxes(
    sam2: Any,
    grid_ci: np.ndarray,
    primary_peak: tuple[float, float],
    prob: float,
    size: tuple[int, int],
) -> list[tuple[Box, float, tuple[float, float]]]:
    w, h = size
    pts = [primary_peak, *_local_peaks(grid_ci, (0, 0, w, h), size, PEAK_PER_SPECIES)]
    seen_pts: list[tuple[float, float]] = []
    found: list[tuple[Box, float, tuple[float, float]]] = []
    for px, py in pts:
        if any(abs(px - qx) < 0.03 and abs(py - qy) < 0.03 for qx, qy in seen_pts):
            continue
        seen_pts.append((px, py))
        coords = np.array([[px * w, py * h]], dtype=np.float32)
        labels = np.array([1], dtype=np.int32)
        masks, scores, _ = sam2.predict(
            point_coords=coords, point_labels=labels, multimask_output=True
        )
        for idx in np.argsort(-scores):
            bx = _mask_to_box(masks[int(idx)])
            if bx is not None:
                found.append((bx, prob * float(scores[int(idx)]), (px, py)))
    return found


def _select_proposals(
    det: PatchMilDetector,
    rgb: Image.Image,
    raw_boxes: list[tuple[Box, float, tuple[float, float]]],
    probs: dict[str, float],
    tiers: dict[str, str],
    device: str,
) -> list[PeakProposal]:
    kept: list[PeakProposal] = []
    for bx, _score, pk in sorted(raw_boxes, key=lambda r: -r[1]):
        if any(box_iou(bx, prev.box) >= NMS_IOU for prev in kept):
            continue
        local_sp = _score_crop_species(det, rgb, bx, device)
        rx1, ry1, rx2, ry2 = (round(v, 2) for v in bx)
        kept.append(
            PeakProposal(
                species=local_sp,
                probability=probs.get(local_sp, 0.0),
                tier=tiers.get(local_sp, "below_threshold"),
                peak_xy=(round(pk[0], 4), round(pk[1], 4)),
                box=(rx1, ry1, rx2, ry2),
            )
        )
        if len(kept) >= 48:
            break
    return kept


def _infer_one(det: PatchMilDetector, sam2: Any, item: Item, device: str) -> ImageWeedsV6Evidence:
    require_stored_orientation(item.image)
    t0 = time.monotonic()
    with Image.open(item.image) as raw:
        rgb = raw.convert("RGB")
    pred = det.predict_image(rgb, device=device, multiscale=True)
    probs = {str(r["species"]): round(float(r["probability"]), 5) for r in pred["watchlist"]}
    tiers = {sp: _tier_for(det, sp, p) for sp, p in probs.items()}
    peaks = {
        str(r["species"]): (float(r["peak_xy"][0]), float(r["peak_xy"][1]))
        for r in pred["watchlist"]
    }
    whole_hm = np.asarray(pred["whole_heatmap"], dtype=np.float32)
    sam2.set_image(np.asarray(rgb))
    ordered_species = sorted(IMAGEWEEDS_SPECIES, key=lambda sp: -probs.get(sp, 0.0))

    raw_boxes: list[tuple[Box, float, tuple[float, float]]] = []
    for sp in ordered_species:
        p = probs.get(sp, 0.0)
        if p < PEAK_PROPOSAL_FLOOR and sp != ordered_species[0]:
            continue
        ci = det.config.classes.index(sp)
        raw_boxes.extend(_sam2_species_boxes(sam2, whole_hm[:, :, ci], peaks[sp], p, rgb.size))

    kept = _select_proposals(det, rgb, raw_boxes, probs, tiers, device)
    return ImageWeedsV6Evidence(
        species_probs=probs,
        species_tiers=tiers,
        species_peaks={k: (round(v[0], 4), round(v[1], 4)) for k, v in peaks.items()},
        proposals=kept,
        inference_seconds=round(time.monotonic() - t0, 6),
    )


def _evidence_stamp(context: RunContext) -> str:
    libs = tuple(name for name in LIBRARIES if installed(name) != "not installed")
    return pipeline_fingerprint(
        imported_sources(Path("validation/imageweeds_v6.py")),
        libs,
        context.device,
        PEAK_PROPOSAL_FLOOR,
        PEAK_PER_SPECIES,
        NMS_IOU,
        tuple(sorted((p.as_posix(), d) for p, d in MODEL_INPUTS.items())),
    )


def predict_items(
    context: RunContext, items: Sequence[Item]
) -> tuple[dict[str, ImageWeedsV6Evidence], dict[str, str]]:
    if context.device != "cuda:0":
        raise ValueError("ImageWeeds v6 SAM 2.1 check requires --device cuda:0")
    verify_models(context.data_root)
    cache_dir = context.cache_dir / "agri" / f"imageweeds-v6-{_evidence_stamp(context)}"
    cache_dir.mkdir(parents=True, exist_ok=True)
    det: PatchMilDetector | None = None
    sam2: Any = None
    out: dict[str, ImageWeedsV6Evidence] = {}
    try:
        for index, item in enumerate(items, 1):
            key = hashlib.sha256(f"{item.sha256}:{item.source_id}".encode()).hexdigest()
            receipt = cache_dir / f"{key}.json"
            if receipt.is_file():
                out[item.source_id] = ImageWeedsV6Evidence.model_validate_json(receipt.read_text())
            else:
                if det is None:
                    model_dir = context.data_root / PATCH_MIL_DIR
                    manifest = json.loads((model_dir / "manifest.json").read_text())
                    cfg = PatchMilConfig.from_dict(manifest["config"])
                    det = PatchMilDetector.from_saved(
                        model_dir, vit=build_backbone_for_config(cfg), device=context.device
                    )
                    sam2 = _load_sam2_predictor(context.data_root / SAM2_PATH, context.device)
                ev = _infer_one(det, sam2, item, context.device)
                with atomic_file(receipt) as stream:
                    stream.write(ev.model_dump_json().encode())
                out[item.source_id] = ev
            if index % 20 == 0 or index == len(items):
                logger.info("ImageWeeds v6 scored %d/%d images", index, len(items))
    finally:
        det = None
        sam2 = None
        release_cuda()
    runtime = {f"v6_runtime_{name}_version": installed(name) for name in (*LIBRARIES, "sam-2")}
    return out, runtime


def _build_result(
    context: RunContext,
    name: str,
    items: list[Item],
    inputs: dict[str, str],
    aliases: int,
    metrics: list[Rate],
    runtime: dict[str, str],
) -> CheckResult:
    is_species = name == SPECIES_V6
    config: dict[str, str | int | float | bool] = {
        **configuration(context),
        **runtime,
        "model": "PatchMilDetector (Pl@ntDINO 768px 48x48, dev-only weak presence) + SAM 2.1 tiny",
        "training_split": "ImageWeeds v2 primary138 development ONLY (0 boxes, 0 held-out images)",
        "sam2_code_revision": sam2_meta.CODE_REVISION,
        "sam2_config": sam2_meta.CONFIG,
        "peak_proposal_floor": PEAK_PROPOSAL_FLOOR,
        "peaks_per_species": PEAK_PER_SPECIES,
        "proposal_nms_iou": NMS_IOU,
        "proposal_budget": 48,
        "box_iou_threshold": IOU,
        "images": len(items),
        "boxes": sum(len(item.boxes) for item in items),
        "quarantined_alias_records": aliases,
        "invalid_geometry_images": 1,
        "gate_split_policy": "split_of(source_id); dev-fitted model and gates checked on held-out",
        "cohort_sha256": cohort_sha256(
            (i.source_id, f"{split_of(i.source_id)}/{i.crop}") for i in items
        ),
    }
    limits = [
        *LIMITS,
        "PatchMilDetector weights and thresholds were fitted strictly on the 71 development "
        "images using weak image-level species presence only (zero human boxes, zero held-out "
        "images). Pooled all-stratum rows mix development and held-out; evaluate held-out only.",
        "SAM 2.1 Hiera tiny masks are seeded solely at Patch-MIL heatmap local maxima without "
        "text prompts. Balanced false-alarm rows treat unlabelled species among the five "
        "ImageWeeds weeds as absent; partial source labelling makes that an upper bound.",
    ]
    gate_names = (
        ("conditional_top1", "image_species_max_score_at5", "image_species_balanced_recall")
        if is_species
        else ("peak_in_box_recall", "sam2_box_recall")
    )
    metrics = apply_development_gates(
        metrics,
        metrics,
        gate_names,
        config,
        limits,
        development_stratum="development",
        held_out_stratum="held-out",
    )
    return CheckResult(
        check=name,
        stage="species-identification" if is_species else "region-proposals",
        dataset="ImageWeeds v2 primary138",
        split="held-out",
        metrics=metrics,
        inputs=inputs | verify_models(context.data_root),
        configuration=config,
        limits=limits,
    )


def run_regions(context: RunContext) -> CheckResult:
    items, inputs, aliases = load_items(context)
    evidence_map, runtime = predict_items(context, items)
    metrics = hash_split_metrics(
        items,
        lambda members: region_metrics_v6(members, evidence_map),
        lambda item: item.source_id,
    )
    return _build_result(context, REGIONS_V6, items, inputs, aliases, metrics, runtime)


def run_species(context: RunContext) -> CheckResult:
    items, inputs, aliases = load_items(context)
    evidence_map, runtime = predict_items(context, items)
    metrics = hash_split_metrics(
        items,
        lambda members: species_metrics_v6(members, evidence_map),
        lambda item: item.source_id,
    )
    return _build_result(context, SPECIES_V6, items, inputs, aliases, metrics, runtime)


register(
    Check(
        REGIONS_V6,
        "region-proposals",
        "ImageWeeds v2",
        run_regions,
        "Point-seeded SAM 2.1 box recovery from development-fitted Patch-MIL peaks",
    )
)
register(
    Check(
        SPECIES_V6,
        "species-identification",
        "ImageWeeds v2",
        run_species,
        "Weakly-supervised Patch-MIL species recall and conditional SAM 2.1 box ID",
    )
)
