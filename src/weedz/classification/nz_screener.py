"""Production two-stage NZ weed cascade screener, trail-camera masking, and triage export."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import numpy as np
import torch
from PIL import Image, ImageDraw, ImageOps

from weedz.classification.patch_mil import (
    LETTERBOX_FILL,
    PatchMilDetector,
    apply_temperature,
)
from weedz.classification.review_export import export_review_package as export_review_package
from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    extract_tight_and_context_crops,
    fuse_stage1_and_stage2,
)

_TIER_RANK: dict[str, int] = {
    "below_threshold": 0,
    "balanced": 1,
    "high_precision": 2,
}

# 15 priority NZ DOC / regional invasive plants
NZ_15_WATCHLIST: tuple[str, ...] = (
    "Clematis vitalba",
    "Cortaderia selloana",
    "Cortaderia jubata",
    "Ulex europaeus",
    "Cytisus scoparius",
    "Araujia sericifera",
    "Passiflora tripartita",
    "Tradescantia fluminensis",
    "Hedychium gardnerianum",
    "Solanum mauritianum",
    "Asparagus scandens",
    "Berberis darwinii",
    "Pinus contorta",
    "Lonicera japonica",
    "Lupinus polyphyllus",
)

# 15 NZ native lookalikes & common non-target hard-negative flora
NZ_15_NEG_FLORA: tuple[str, ...] = (
    "Clematis paniculata",
    "Clematis forsteri",
    "Clematis foetida",
    "Austroderia",
    "Leptospermum scoparium",
    "Kunzea",
    "Phormium tenax",
    "Lotus pedunculatus",
    "Hypochaeris radicata",
    "Sophora",
    "Oxalis pes-caprae",
    "Muehlenbeckia",
    "Rubus",
    "Cordyline australis",
    "Pteridium esculentum",
)

NZ_30_CLASSES: tuple[str, ...] = NZ_15_WATCHLIST + NZ_15_NEG_FLORA

# 15 NZ native forest-understory ferns, podocarps, lianas, shrubs & strap-leaved clumps (v5)
NZ_15_UNDERSTORY_V5: tuple[str, ...] = (
    "Blechnum novae-zelandiae",
    "Blechnum discolor",
    "Asplenium bulbiferum",
    "Asplenium flaccidum",
    "Polystichum vestitum",
    "Microsorum pustulatum",
    "Dicksonia squarrosa",
    "Podocarpus",
    "Dacrydium cupressinum",
    "Coprosma",
    "Parsonsia",
    "Ripogonum scandens",
    "Melicytus ramiflorus",
    "Macropiper excelsum",
    "Astelia",
)

NZ_45_CLASSES: tuple[str, ...] = NZ_30_CLASSES + NZ_15_UNDERSTORY_V5

# 20 additional NZ native lookalikes (southern beech, palmate & serrated shrubs, rushes/tussocks)
NZ_20_LOOKALIKES_V6: tuple[str, ...] = (
    "Fuscospora cliffortioides",
    "Fuscospora fusca",
    "Lophozonia menziesii",
    "Myrsine divaricata",
    "Discaria toumatou",
    "Pseudopanax arboreus",
    "Schefflera digitata",
    "Aristotelia serrata",
    "Fuchsia excorticata",
    "Rubus cissoides",
    "Griselinia littoralis",
    "Hedycarya arborea",
    "Pseudowintera colorata",
    "Pittosporum tenuifolium",
    "Elatostema rugosum",
    "Juncus",
    "Carex secta",
    "Chionochloa",
    "Gahnia",
    "Microlaena avenacea",
)

NZ_65_CLASSES: tuple[str, ...] = NZ_45_CLASSES + NZ_20_LOOKALIKES_V6

COMMON_NAMES: dict[str, str] = {
    "Clematis vitalba": "Old man's beard",
    "Cortaderia selloana": "Pampas grass",
    "Cortaderia jubata": "Purple pampas",
    "Ulex europaeus": "Gorse",
    "Cytisus scoparius": "Scotch broom",
    "Araujia sericifera": "Moth plant",
    "Passiflora tripartita": "Banana passionfruit",
    "Tradescantia fluminensis": "Wandering willie",
    "Hedychium gardnerianum": "Kahili ginger",
    "Solanum mauritianum": "Woolly nightshade",
    "Asparagus scandens": "Climbing asparagus",
    "Berberis darwinii": "Darwin's barberry",
    "Pinus contorta": "Wilding lodgepole pine",
    "Lonicera japonica": "Japanese honeysuckle",
    "Lupinus polyphyllus": "Russell lupin",
}


class ImageEncoder(Protocol):
    def encode(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray: ...


@dataclass(frozen=True)
class CascadeConfig:
    triage_threshold: float = 0.15
    nonplant_veto_threshold: float = 0.80
    nonplant_penalty: float = 4.5
    mask_trailcam_bars: bool = False
    top_bar_fraction: float = 0.045
    bottom_bar_fraction: float = 0.055
    mask_corner_logo: bool = True


def mask_trailcam_bars(
    image: Image.Image,
    *,
    top_fraction: float = 0.045,
    bottom_fraction: float = 0.055,
    mask_corner_logo: bool = True,
) -> Image.Image:
    """Neutralize top/bottom trail-camera timestamp strips and high-mounted corner logos."""
    rgb = image.convert("RGB").copy()
    w, h = rgb.size
    draw = ImageDraw.Draw(rgb)
    top_h = max(0, round(h * top_fraction))
    bot_h = max(0, round(h * bottom_fraction))
    if top_h > 0:
        draw.rectangle([0, 0, w, top_h], fill=LETTERBOX_FILL)
    if bot_h > 0:
        draw.rectangle([0, h - bot_h, w, h], fill=LETTERBOX_FILL)
    if mask_corner_logo:
        corner_y = round(h * 0.885)
        draw.rectangle([0, corner_y, round(w * 0.12), h], fill=LETTERBOX_FILL)
        draw.rectangle([round(w * 0.70), corner_y, w, h], fill=LETTERBOX_FILL)
    return rgb


class CascadeScreener:
    """Fast two-stage screener: Stage-1a triage -> Stage-1b multiscale -> Stage-2 SigLIP2 veto."""

    def __init__(
        self,
        detector: PatchMilDetector,
        *,
        siglip_encoder: ImageEncoder | None = None,
        siglip_head: ContextVerifierHead | None = None,
        config: CascadeConfig | None = None,
        device: str = "cpu",
    ) -> None:
        self.detector = detector.to(device).eval()
        self.siglip_encoder = siglip_encoder
        self.siglip_head = siglip_head.to(device).eval() if siglip_head is not None else None
        self.config = config or CascadeConfig()
        self.device = device

    def _prepare(self, path: Path) -> tuple[Image.Image, Image.Image]:
        with Image.open(path) as raw:
            upright = ImageOps.exif_transpose(raw).convert("RGB")
        model_img = (
            mask_trailcam_bars(
                upright,
                top_fraction=self.config.top_bar_fraction,
                bottom_fraction=self.config.bottom_bar_fraction,
                mask_corner_logo=self.config.mask_corner_logo,
            )
            if self.config.mask_trailcam_bars
            else upright
        )
        return upright, model_img

    @torch.inference_mode()
    def _verify_nonplant(self, image: Image.Image, peak_xy: tuple[float, float]) -> float:
        if self.siglip_encoder is None or self.siglip_head is None:
            return 0.0
        tight, ctx, _, _ = extract_tight_and_context_crops(image, peak_xy)
        t_emb = torch.from_numpy(self.siglip_encoder.encode([tight], batch_size=2)).to(self.device)
        c_emb = torch.from_numpy(self.siglip_encoder.encode([ctx], batch_size=2)).to(self.device)
        _, np_logit = self.siglip_head(t_emb, c_emb)
        return float(torch.sigmoid(np_logit[0]).item())

    def _apply_veto(self, raw_logit: float, species: str, nonplant_prob: float) -> float:
        cal = self.detector.calibration
        ci = self.detector.config.classes.index(species)
        temp = cal.temperatures[ci] if cal is not None else 1.0
        shift = [cal.shifts[ci]] if (cal is not None and cal.shifts is not None) else None
        if nonplant_prob < self.config.nonplant_veto_threshold:
            return float(
                apply_temperature(np.array([[raw_logit]], np.float32), [temp], shifts=shift)[0, 0]
            )
        vetoed = fuse_stage1_and_stage2(
            np.array([[raw_logit]], np.float32),
            np.array([[raw_logit]], np.float32),
            np.array([nonplant_prob], np.float32),
            s2_weight=0.0,
            nonplant_penalty=self.config.nonplant_penalty,
        )
        return float(apply_temperature(vetoed, [temp], shifts=shift)[0, 0])

    def _triage_score(self, fast: dict[str, Any]) -> float:
        cal = self.detector.calibration
        base = max(float(r["probability"]) for r in fast["watchlist"])
        if cal is None or cal.shifts is None:
            return base
        classes = self.detector.config.classes
        logits = np.array([float(r["raw_logit"]) for r in fast["watchlist"]], dtype=np.float32)
        temps = [cal.temperatures[classes.index(str(r["species"]))] for r in fast["watchlist"]]
        unshifted = apply_temperature(logits[None, :], temps, shifts=None)[0]
        return float(max(base, float(unshifted.max())))

    def _alert_tier(self, species: str, prob: float) -> str:
        cal = self.detector.calibration
        if cal is None:
            if prob >= 0.75:
                return "high_precision"
            return "balanced" if prob >= 0.50 else "below_threshold"
        hp = cal.high_precision_thresholds.get(species)
        bal = cal.balanced_thresholds.get(species)
        if hp is not None and prob > max(1e-5, hp):
            return "high_precision"
        if bal is not None and prob > max(1e-5, bal):
            return "balanced"
        return "below_threshold"

    def _exceedance_ratio(self, species: str, prob: float) -> float:
        cal = self.detector.calibration
        if cal is None:
            return prob
        hp = cal.high_precision_thresholds.get(species)
        bal = cal.balanced_thresholds.get(species)
        ref = hp if hp is not None else bal
        return prob / max(1e-5, ref) if ref is not None else prob

    def _candidate_rank_key(self, species: str, prob: float) -> tuple[int, float, float]:
        return (
            _TIER_RANK[self._alert_tier(species, prob)],
            self._exceedance_ratio(species, prob),
            prob,
        )

    def _near_calibrated_threshold(self, species: str, prob: float) -> bool:
        cal = self.detector.calibration
        if cal is None:
            return False
        bal = cal.balanced_thresholds.get(species)
        ref = bal if bal is not None else cal.high_precision_thresholds.get(species)
        return ref is not None and prob > 0.20 * max(1e-5, ref)

    def _needs_deep_pass(self, fast: dict[str, Any]) -> bool:
        if self._triage_score(fast) >= self.config.triage_threshold:
            return True
        return any(
            self._alert_tier(str(r["species"]), float(r["probability"])) != "below_threshold"
            or self._near_calibrated_threshold(str(r["species"]), float(r["probability"]))
            for r in fast["watchlist"]
        )

    def _cached_nonplant(
        self,
        upright: Image.Image,
        peak_xy: tuple[float, float],
        cache: dict[tuple[float, float], float],
    ) -> float:
        qpeak = (round(peak_xy[0], 3), round(peak_xy[1], 3))
        if qpeak not in cache:
            cache[qpeak] = self._verify_nonplant(upright, peak_xy)
        return cache[qpeak]

    def _rank_entries(self, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            entries,
            key=lambda r: (
                *self._candidate_rank_key(str(r["species"]), float(r["probability"])),
                "nonplant_probability" in r,
                -float(r.get("nonplant_probability", 1.0)),
            ),
            reverse=True,
        )

    def _verify_watchlist(
        self,
        upright: Image.Image,
        watchlist: list[dict[str, Any]],
        *,
        verify_all_alerts: bool = False,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], float]:
        ordered = self._rank_entries([dict(item) for item in watchlist])
        if self.siglip_encoder is None or self.siglip_head is None:
            return ordered, ordered[0], 0.0
        peak_cache: dict[tuple[float, float], float] = {}
        best_key: tuple[int, float, float, bool, float] = (-1, -1.0, -1.0, False, -1.0)
        for entry in ordered:
            sp = str(entry["species"])
            pre_key = self._candidate_rank_key(sp, float(entry["probability"]))
            if best_key[:4] >= (*pre_key, True) and not (verify_all_alerts and pre_key[0] > 0):
                break
            px, py = float(entry["peak_xy"][0]), float(entry["peak_xy"][1])
            np_prob = self._cached_nonplant(upright, (px, py), peak_cache)
            adj = round(self._apply_veto(float(entry["raw_logit"]), sp, np_prob), 5)
            entry["probability"] = adj
            entry["nonplant_probability"] = round(np_prob, 4)
            cand_key = (
                *self._candidate_rank_key(sp, adj),
                np_prob < self.config.nonplant_veto_threshold,
                -np_prob,
            )
            if cand_key > best_key:
                best_key = cand_key
        ranked = self._rank_entries(ordered)
        winner = ranked[0]
        return ranked, winner, float(winner.get("nonplant_probability", 0.0))

    def screen_file(
        self,
        path: Path,
        *,
        sample_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        force_deep: bool = False,
        top_k: int = 3,
        verify_all_alerts: bool = False,
    ) -> dict[str, Any]:
        sid = sample_id or path.stem
        upright, model_img = self._prepare(path)
        fast = self.detector.predict_image(model_img, device=self.device, multiscale=False)
        if not force_deep and not self._needs_deep_pass(fast):
            ranked_fast = self._rank_entries([dict(item) for item in fast["watchlist"]])
            win_fast = ranked_fast[0]
            _assign_winner(fast, ranked_fast, win_fast)
            exc_fast = self._exceedance_ratio(
                str(win_fast["species"]), float(win_fast["probability"])
            )
            return _format_result(
                sid,
                path,
                fast,
                0.0,
                "stage1a_triage_pass",
                metadata,
                "below_threshold",
                exc_fast,
                top_k=top_k,
            )

        deep = self.detector.predict_image(model_img, device=self.device, multiscale=True)
        ranked_wl, winner, nonplant_p = self._verify_watchlist(
            upright, list(deep["watchlist"]), verify_all_alerts=verify_all_alerts
        )
        _assign_winner(deep, ranked_wl, winner)
        has_stage2 = self.siglip_encoder is not None and self.siglip_head is not None
        stage = "stage2_verified" if has_stage2 else "stage1b_multiscale"
        win_sp, win_prob = str(winner["species"]), float(winner["probability"])
        tier = self._alert_tier(win_sp, win_prob)
        exc = self._exceedance_ratio(win_sp, win_prob)
        return _format_result(sid, path, deep, nonplant_p, stage, metadata, tier, exc, top_k=top_k)


def _assign_winner(
    pred: dict[str, Any], ranked: list[dict[str, Any]], winner: dict[str, Any]
) -> None:
    pred["watchlist"] = ranked
    pred["best_species"] = winner["species"]
    pred["best_probability"] = winner["probability"]
    pred["best_peak_xy"] = winner["peak_xy"]
    pred["best_box_px"] = winner["box_px"]


def _format_result(
    sample_id: str,
    path: Path,
    pred: dict[str, Any],
    nonplant_prob: float,
    stage: str,
    metadata: dict[str, Any] | None,
    alert_tier: str = "below_threshold",
    exceedance: float | None = None,
    *,
    top_k: int = 3,
) -> dict[str, Any]:
    best_p = float(pred["best_probability"])
    exc = float(exceedance) if exceedance is not None else best_p
    return {
        "sample_id": sample_id,
        "image_path": str(path.resolve()),
        "width": int(pred["width"]),
        "height": int(pred["height"]),
        "best_species": str(pred["best_species"]),
        "common_name": COMMON_NAMES.get(str(pred["best_species"]), ""),
        "best_probability": round(best_p, 5),
        "alert_tier": alert_tier,
        "hp_exceedance_ratio": round(exc, 4),
        "nonplant_probability": round(float(nonplant_prob), 4),
        "best_peak_xy": [round(float(v), 4) for v in pred["best_peak_xy"]],
        "best_box_px": [int(v) for v in pred["best_box_px"]],
        "stage_reached": stage,
        "top_watchlist": list(pred["watchlist"])[: max(1, top_k)],
        "metadata": metadata or {},
    }
