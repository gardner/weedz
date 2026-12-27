"""Cached development-fitted Patch-MIL + point-seeded SAM 2.1 inference for ImageWeeds v2."""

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
from weedz.discovery.inference import file_sha256
from weedz.region_evaluation.geometry import Box, box_iou
from weedz.segmentation import sam2 as sam2_meta
from weedz.validation.agri import LIBRARIES, installed
from weedz.validation.agri_models import release_cuda
from weedz.validation.cocostuff_data import atomic_file
from weedz.validation.fingerprint import (
    imported_sources,
    pipeline_fingerprint,
    require_stored_orientation,
)
from weedz.validation.imageweeds import Item
from weedz.validation.registry import RunContext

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
PROPOSAL_CAP = 48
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
        if len(kept) >= PROPOSAL_CAP:
            break
    return kept


def _infer_one(det: PatchMilDetector, sam2: Any, item: Item, device: str) -> ImageWeedsV6Evidence:
    require_stored_orientation(item.image)
    if file_sha256(item.image) != item.sha256:
        raise ValueError("ImageWeeds image changed during v6 inference")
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


def evidence_stamp(context: RunContext) -> str:
    all_libs = (*LIBRARIES, "sam-2")
    libs = tuple(name for name in all_libs if installed(name) != "not installed")
    return pipeline_fingerprint(
        imported_sources(Path("validation/imageweeds_v6_models.py")),
        libs,
        context.device,
        PEAK_PROPOSAL_FLOOR,
        PEAK_PER_SPECIES,
        NMS_IOU,
        PROPOSAL_CAP,
        tuple(sorted((p.as_posix(), d) for p, d in MODEL_INPUTS.items())),
    )


def predict_items(
    context: RunContext, items: Sequence[Item]
) -> tuple[dict[str, ImageWeedsV6Evidence], dict[str, str]]:
    if context.device != "cuda:0":
        raise ValueError("ImageWeeds v6 SAM 2.1 check requires --device cuda:0")
    verify_models(context.data_root)
    cache_dir = context.cache_dir / "agri" / f"imageweeds-v6-{evidence_stamp(context)}"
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
