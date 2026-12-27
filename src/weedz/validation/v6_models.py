"""Shared v6 Cascade model verification, SQLite prediction caching, and ensemble fusion."""

from __future__ import annotations

import gc
import importlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from weedz.classification.nz_screener import (
    NZ_15_WATCHLIST,
    CascadeConfig,
    CascadeScreener,
)
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.screener_cli import build_backbone_for_config
from weedz.classification.stage2_verifier import ContextVerifierHead, Siglip2VisionEncoder
from weedz.discovery.inference import file_sha256
from weedz.validation.fingerprint import imported_sources, pipeline_fingerprint
from weedz.validation.registry import RunContext

WEIGHT_A = 0.40
WEIGHT_B = 0.60
TRIAGE_THRESHOLD = 0.15
MODEL_ROOT = Path("v6-cascade/models")
V6A_DIR = MODEL_ROOT / "v6a-vitb14"
V6B_DIR = MODEL_ROOT / "v6b-plantdino"
SIGLIP_HEAD = MODEL_ROOT / "siglip2-verifier/head.pt"
SIGLIP_WEIGHTS = MODEL_ROOT / "siglip2-verifier/siglip2-so400m-patch14-384.safetensors"

V6_MODEL_INPUTS: dict[Path, str] = {
    V6A_DIR / "manifest.json": "cb73f6df312a3b8a3721efa9b9467413af007664b4b4a0aef334367f2893717a",
    V6A_DIR / "weights.pt": "13e78625fd85e2beb6b9283ec88d7c8344dd1a217995a55757c04377eff8d076",
    V6B_DIR / "manifest.json": "b8f58b4fc0c18fbfa07cfbfd3708fc3353b591f8c159089e50303f4c8eacb8b8",
    V6B_DIR / "weights.pt": "1995c46cfda63458e5a3e2df60923d9a1aa8f7ea8f299f750f82657471d66c81",
    SIGLIP_HEAD: "db5f140c1a0d62b2688c5850b79c3ea237e2b93effed54d0846ec617840229f7",
    SIGLIP_WEIGHTS: "9f4f4a49f908ef0c979bce8ff5a5c0e88882dc6c5dc4304387cbbd152558e2c2",
}
V6_LIBRARIES = ("torch", "torchvision", "timm", "pillow", "numpy", "safetensors", "pydantic")
logger = logging.getLogger(__name__)


class V6Evidence(BaseModel):
    """Per-photo calibrated probabilities and alert tiers for v6a, v6b, and v6-Ensemble."""

    model_config = ConfigDict(frozen=True)

    v6a_probs: dict[str, float]
    v6a_tiers: dict[str, str]
    v6b_probs: dict[str, float]
    v6b_tiers: dict[str, str]
    ensemble_probs: dict[str, float]
    ensemble_tiers: dict[str, str]
    v6a_exceedance: dict[str, float] = Field(default_factory=dict)
    v6b_exceedance: dict[str, float] = Field(default_factory=dict)
    ensemble_exceedance: dict[str, float] = Field(default_factory=dict)
    inference_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)

    def ranked_watchlist(self, source: str = "ensemble") -> tuple[str, ...]:
        probs: dict[str, float] = getattr(self, f"{source}_probs")
        tiers: dict[str, str] = getattr(self, f"{source}_tiers")
        exc: dict[str, float] = getattr(self, f"{source}_exceedance")
        tier_rank = {"below_threshold": 0, "balanced": 1, "high_precision": 2}
        ordered = sorted(
            probs,
            key=lambda sp: (
                -tier_rank.get(tiers.get(sp, "below_threshold"), 0),
                -exc.get(sp, probs[sp]),
                -probs[sp],
                sp,
            ),
        )
        return tuple(ordered)

    def top_alert(self, source: str = "ensemble", *, min_tier: str = "balanced") -> str | None:
        tiers = getattr(self, f"{source}_tiers")
        allowed = (
            {"high_precision"} if min_tier == "high_precision" else {"balanced", "high_precision"}
        )
        for sp in self.ranked_watchlist(source):
            if tiers.get(sp) in allowed:
                return sp
        return None


def v6_library_versions() -> dict[str, str]:
    result: dict[str, str] = {}
    for package in V6_LIBRARIES:
        try:
            dist = version(package)
            mod = importlib.import_module("PIL" if package == "pillow" else package)
            result[f"{package}_version"] = str(getattr(mod, "__version__", dist))
        except (ImportError, PackageNotFoundError):
            result[f"{package}_version"] = "not installed"
    return result


def verify_v6_models(data_root: Path) -> dict[str, str]:
    verified: dict[str, str] = {}
    for rel_path, expected in V6_MODEL_INPUTS.items():
        full = data_root / rel_path
        if not full.is_file():
            raise FileNotFoundError(f"Link v6 model file at {rel_path} under --data-root")
        if file_sha256(full) != expected:
            raise ValueError(f"v6 model checksum mismatch: {rel_path}")
        verified[rel_path.as_posix()] = expected
    return verified


def v6_fingerprint(adapter_rel: Path, device: str, *, force_deep: bool = False) -> str:
    return pipeline_fingerprint(
        imported_sources(adapter_rel),
        V6_LIBRARIES,
        v6_library_versions(),
        device,
        WEIGHT_A,
        WEIGHT_B,
        TRIAGE_THRESHOLD,
        force_deep,
        tuple(sorted((p.as_posix(), d) for p, d in V6_MODEL_INPUTS.items())),
    )


def _load_detector(model_dir: Path, device: str) -> PatchMilDetector:
    manifest = json.loads((model_dir / "manifest.json").read_text(encoding="utf-8"))
    cfg = PatchMilConfig.from_dict(manifest["config"])
    vit = build_backbone_for_config(cfg)
    return PatchMilDetector.from_saved(model_dir, vit=vit, device=device)


def _ensemble_tier_and_exc(
    species: str,
    prob: float,
    det_a: PatchMilDetector,
    det_b: PatchMilDetector,
) -> tuple[str, float]:
    cal_a, cal_b = det_a.calibration, det_b.calibration
    if cal_a is None or cal_b is None:
        tier = (
            "high_precision" if prob > 0.75 else ("balanced" if prob > 0.50 else "below_threshold")
        )
        return tier, round(prob, 5)
    hp = (
        WEIGHT_A * cal_a.high_precision_thresholds[species]
        + WEIGHT_B * cal_b.high_precision_thresholds[species]
    )
    bal = (
        WEIGHT_A * cal_a.balanced_thresholds[species]
        + WEIGHT_B * cal_b.balanced_thresholds[species]
    )
    exc = round(prob / max(1e-5, hp), 5)
    if prob > max(1e-5, hp):
        return "high_precision", exc
    if prob > max(1e-5, bal):
        return "balanced", exc
    return "below_threshold", exc


def _extract_probs_tiers_exc(
    result: dict, screener: CascadeScreener
) -> tuple[dict[str, float], dict[str, str], dict[str, float]]:
    probs: dict[str, float] = {}
    tiers: dict[str, str] = {}
    exc: dict[str, float] = {}
    for entry in result["top_watchlist"]:
        sp = str(entry["species"])
        p = float(entry["probability"])
        probs[sp] = round(p, 5)
        tiers[sp] = screener._alert_tier(sp, p)
        exc[sp] = round(screener._exceedance_ratio(sp, p), 5)
    return probs, tiers, exc


def load_v6_predictor(
    data_root: Path, device: str, *, force_deep: bool = False
) -> Callable[[Path], V6Evidence]:
    import torch

    det_a = _load_detector(data_root / V6A_DIR, device)
    det_b = _load_detector(data_root / V6B_DIR, device)
    enc = Siglip2VisionEncoder(data_root / SIGLIP_WEIGHTS, device=device)
    head_state = torch.load(data_root / SIGLIP_HEAD, map_location=device, weights_only=True)
    head_classes = int(head_state["species_head.weight"].shape[0])
    head = ContextVerifierHead(embed_dim=1152, num_classes=head_classes, hidden_dim=512)
    head.load_state_dict(head_state)

    cfg = CascadeConfig(triage_threshold=TRIAGE_THRESHOLD, mask_trailcam_bars=False)
    scr_a = CascadeScreener(det_a, siglip_encoder=enc, siglip_head=head, config=cfg, device=device)
    scr_b = CascadeScreener(det_b, siglip_encoder=enc, siglip_head=head, config=cfg, device=device)

    def predict(path: Path) -> V6Evidence:
        t0 = time.monotonic()
        res_a = scr_a.screen_file(
            path, force_deep=force_deep, top_k=len(NZ_15_WATCHLIST), verify_all_alerts=True
        )
        res_b = scr_b.screen_file(
            path, force_deep=force_deep, top_k=len(NZ_15_WATCHLIST), verify_all_alerts=True
        )
        pa, ta, ea = _extract_probs_tiers_exc(res_a, scr_a)
        pb, tb, eb = _extract_probs_tiers_exc(res_b, scr_b)
        pe: dict[str, float] = {}
        te: dict[str, str] = {}
        ee: dict[str, float] = {}
        for sp in NZ_15_WATCHLIST:
            blended = round(WEIGHT_A * pa.get(sp, 0.0) + WEIGHT_B * pb.get(sp, 0.0), 5)
            pe[sp] = blended
            te[sp], ee[sp] = _ensemble_tier_and_exc(sp, blended, det_a, det_b)
        return V6Evidence(
            v6a_probs=pa,
            v6a_tiers=ta,
            v6b_probs=pb,
            v6b_tiers=tb,
            ensemble_probs=pe,
            ensemble_tiers=te,
            v6a_exceedance=ea,
            v6b_exceedance=eb,
            ensemble_exceedance=ee,
            inference_seconds=round(time.monotonic() - t0, 6),
        )

    return predict


def predict_v6_cached(
    context: RunContext,
    cache_subdir: str,
    identity: str,
    paths: list[Path],
    *,
    force_deep: bool = False,
) -> list[V6Evidence]:
    """Verify v6 checkpoints and score paths with SQLite evidence caching."""
    verify_v6_models(context.data_root)
    cache_dir = context.cache_dir / cache_subdir
    cache_dir.mkdir(parents=True, exist_ok=True)
    predictor: Callable[[Path], V6Evidence] | None = None
    results: list[V6Evidence] = []
    started = time.monotonic()
    try:
        with closing(sqlite3.connect(cache_dir / "v6_predictions.sqlite3", timeout=60)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS evidence (identity TEXT, source TEXT, value TEXT, "
                "PRIMARY KEY(identity, source))"
            )
            for index, path in enumerate(paths, 1):
                key = (identity, file_sha256(path))
                row = db.execute(
                    "SELECT value FROM evidence WHERE identity=? AND source=?", key
                ).fetchone()
                if row is None:
                    if predictor is None:
                        predictor = load_v6_predictor(
                            context.data_root, context.device, force_deep=force_deep
                        )
                    ev = predictor(path)
                    with db:
                        db.execute(
                            "INSERT INTO evidence VALUES (?, ?, ?)", (*key, ev.model_dump_json())
                        )
                else:
                    ev = V6Evidence.model_validate_json(row[0])
                results.append(ev)
                if index % 50 == 0 or index == len(paths):
                    logger.info(
                        "v6 %s scored %d/%d (%.1fs)",
                        cache_subdir,
                        index,
                        len(paths),
                        time.monotonic() - started,
                    )
    finally:
        predictor = None
        gc.collect()
        torch_mod = importlib.import_module("torch")
        if torch_mod.cuda.is_available():
            torch_mod.cuda.empty_cache()
    return results
