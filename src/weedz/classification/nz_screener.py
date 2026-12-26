"""Production two-stage NZ weed cascade screener, trail-camera masking, and triage export."""

from __future__ import annotations

import hashlib
import html
import json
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
    extract_peak_crop,
)
from weedz.classification.stage2_verifier import (
    ContextVerifierHead,
    extract_tight_and_context_crops,
    fuse_stage1_and_stage2,
)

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
        base = float(fast["best_probability"])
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
        if hp is not None and prob >= max(1e-5, hp):
            return "high_precision"
        if bal is not None and prob >= max(1e-5, bal):
            return "balanced"
        return "below_threshold"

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

    def _verify_watchlist(
        self, upright: Image.Image, watchlist: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], dict[str, Any], float]:
        ordered = sorted((dict(item) for item in watchlist), key=lambda r: -float(r["probability"]))
        if self.siglip_encoder is None or self.siglip_head is None:
            return ordered, ordered[0], 0.0
        peak_cache: dict[tuple[float, float], float] = {}
        best_key = (-1.0, False, -1.0)
        for entry in ordered:
            if best_key[:2] >= (float(entry["probability"]), True):
                break
            px, py = float(entry["peak_xy"][0]), float(entry["peak_xy"][1])
            np_prob = self._cached_nonplant(upright, (px, py), peak_cache)
            adj = round(
                self._apply_veto(float(entry["raw_logit"]), str(entry["species"]), np_prob), 5
            )
            entry["probability"] = adj
            entry["nonplant_probability"] = round(np_prob, 4)
            cand_key = (adj, np_prob < self.config.nonplant_veto_threshold, -np_prob)
            if cand_key > best_key:
                best_key = cand_key
        ranked = sorted(
            ordered,
            key=lambda r: (
                -float(r["probability"]),
                "nonplant_probability" not in r,
                float(r.get("nonplant_probability", 1.0)),
            ),
        )
        winner = ranked[0]
        return ranked, winner, float(winner.get("nonplant_probability", 0.0))

    def screen_file(
        self,
        path: Path,
        *,
        sample_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        force_deep: bool = False,
    ) -> dict[str, Any]:
        sid = sample_id or path.stem
        upright, model_img = self._prepare(path)
        fast = self.detector.predict_image(model_img, device=self.device, multiscale=False)
        if not force_deep and self._triage_score(fast) < self.config.triage_threshold:
            tier = self._alert_tier(str(fast["best_species"]), float(fast["best_probability"]))
            return _format_result(sid, path, fast, 0.0, "stage1a_triage_pass", metadata, tier)

        deep = self.detector.predict_image(model_img, device=self.device, multiscale=True)
        ranked_wl, winner, nonplant_p = self._verify_watchlist(upright, list(deep["watchlist"]))
        deep["watchlist"] = ranked_wl
        deep["best_species"] = winner["species"]
        deep["best_probability"] = winner["probability"]
        deep["best_peak_xy"] = winner["peak_xy"]
        deep["best_box_px"] = winner["box_px"]
        has_stage2 = self.siglip_encoder is not None and self.siglip_head is not None
        stage = "stage2_verified" if has_stage2 else "stage1b_multiscale"
        tier = self._alert_tier(str(winner["species"]), float(winner["probability"]))
        return _format_result(sid, path, deep, nonplant_p, stage, metadata, tier)


def _format_result(
    sample_id: str,
    path: Path,
    pred: dict[str, Any],
    nonplant_prob: float,
    stage: str,
    metadata: dict[str, Any] | None,
    alert_tier: str = "below_threshold",
) -> dict[str, Any]:
    return {
        "sample_id": sample_id,
        "image_path": str(path.resolve()),
        "width": int(pred["width"]),
        "height": int(pred["height"]),
        "best_species": str(pred["best_species"]),
        "common_name": COMMON_NAMES.get(str(pred["best_species"]), ""),
        "best_probability": round(float(pred["best_probability"]), 5),
        "alert_tier": alert_tier,
        "nonplant_probability": round(float(nonplant_prob), 4),
        "best_peak_xy": [round(float(v), 4) for v in pred["best_peak_xy"]],
        "best_box_px": [int(v) for v in pred["best_box_px"]],
        "stage_reached": stage,
        "top_watchlist": sorted(pred["watchlist"], key=lambda row: -float(row["probability"]))[:3],
        "metadata": metadata or {},
    }


def _unique_sample_id(raw_id: str, used_ids: set[str]) -> str:
    candidate = raw_id
    idx = 2
    while candidate in used_ids:
        candidate = f"{raw_id}__{idx}"
        idx += 1
    used_ids.add(candidate)
    return candidate


def _safe_slug(sample_id: str, image_path: str = "") -> str:
    base = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in sample_id)[:71].strip("_")
    digest = hashlib.sha256(f"{sample_id}:{image_path}".encode()).hexdigest()[:8]
    return f"{base}_{digest}" if base else digest


def _render_card_images(item: dict[str, Any], crops_dir: Path, thumbs_dir: Path) -> tuple[str, str]:
    slug = _safe_slug(str(item["sample_id"]), str(item["image_path"]))
    crop_rel = f"crops/{slug}_crop.jpg"
    thumb_rel = f"thumbs/{slug}_thumb.jpg"
    with Image.open(item["image_path"]) as raw:
        upright = ImageOps.exif_transpose(raw).convert("RGB")
    px, py = float(item["best_peak_xy"][0]), float(item["best_peak_xy"][1])
    crop, box = extract_peak_crop(upright, (px, py), crop_fraction=0.28, min_side=180)
    crop.save(crops_dir / f"{slug}_crop.jpg", quality=92)
    thumb = upright.copy()
    thumb.thumbnail((560, 420), Image.Resampling.BICUBIC)
    sx, sy = thumb.width / max(1, upright.width), thumb.height / max(1, upright.height)
    draw = ImageDraw.Draw(thumb)
    draw.rectangle(
        [box[0] * sx, box[1] * sy, box[2] * sx, box[3] * sy], outline=(255, 220, 40), width=3
    )
    thumb.save(thumbs_dir / f"{slug}_thumb.jpg", quality=88)
    return thumb_rel, crop_rel


def _html_card(item: dict[str, Any], thumb_rel: str, crop_rel: str) -> str:
    sid = html.escape(str(item["sample_id"]))
    sp = html.escape(str(item["best_species"]))
    cn = html.escape(str(item.get("common_name") or ""))
    meta = html.escape(json.dumps(item.get("metadata", {}))[:120])
    prob = float(item["best_probability"])
    np_p = float(item.get("nonplant_probability", 0.0))
    return (
        f'<div class="card" data-id="{sid}" data-species="{sp}">'
        f'<div class="hdr"><strong>{sp}</strong> ({cn}) '
        f'<span class="badge">p={prob:.3f}</span> '
        f'<span class="muted">nonplant={np_p:.2f}</span></div>'
        f'<div class="sub">{sid} · {meta}</div>'
        f'<div class="imgs"><img src="{thumb_rel}" loading="lazy"/>'
        f'<img src="{crop_rel}" class="crop" loading="lazy"/></div>'
        f'<div class="btns">'
        f"<button onclick=\"mark(this,'confirm')\">Confirm weed</button>"
        f"<button onclick=\"mark(this,'lookalike')\">Lookalike / other plant</button>"
        f"<button onclick=\"mark(this,'nonplant')\">Non-plant</button>"
        f"<button onclick=\"mark(this,'unsure')\">Unsure</button>"
        f"</div></div>"
    )


def export_review_package(
    findings: list[dict[str, Any]],
    out_dir: Path,
    *,
    title: str = "Weedz Active-Learning Review Batch",
    max_items: int = 200,
) -> dict[str, Any]:
    """Export top-ranked findings as native crops, JSON manifest, and interactive triage HTML."""
    out_dir.mkdir(parents=True, exist_ok=True)
    crops_dir, thumbs_dir = out_dir / "crops", out_dir / "thumbs"
    crops_dir.mkdir(exist_ok=True)
    thumbs_dir.mkdir(exist_ok=True)
    ranked = sorted(findings, key=lambda r: -float(r["best_probability"]))[:max_items]
    cards: list[str] = []
    exported: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for item in ranked:
        uid = _unique_sample_id(str(item["sample_id"]), used_ids)
        record = {**item, "sample_id": uid}
        thumb_rel, crop_rel = _render_card_images(record, crops_dir, thumbs_dir)
        enriched = {**record, "thumb_rel": thumb_rel, "crop_rel": crop_rel}
        exported.append(enriched)
        cards.append(_html_card(enriched, thumb_rel, crop_rel))

    payload = {"schema": 1, "title": title, "count": len(exported), "candidates": exported}
    (out_dir / "candidates.json").write_text(json.dumps(payload, indent=2) + "\n")
    page = _build_review_html(title, len(exported), "\n".join(cards))
    (out_dir / "review_batch.html").write_text(page, encoding="utf-8")
    return {
        "out_dir": str(out_dir.resolve()),
        "exported_candidates": len(exported),
        "review_html": str((out_dir / "review_batch.html").resolve()),
        "candidates_json": str((out_dir / "candidates.json").resolve()),
    }


def _build_review_html(title: str, count: int, cards_html: str) -> str:
    safe_title = html.escape(title)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{safe_title}</title>
<style>
body{{font-family:system-ui,sans-serif;background:#101318;color:#e8edf2;margin:18px}}
.bar{{display:flex;gap:12px;align-items:center;margin-bottom:16px;position:sticky;top:0;
background:#101318;padding:10px 0;border-bottom:1px solid #2b323d;z-index:10}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(560px,1fr));gap:14px}}
.card{{background:#181d25;border:1px solid #2b323d;border-radius:8px;padding:10px}}
.card.done{{border-color:#38a169}}.hdr{{font-size:15px;margin-bottom:4px}}
.sub{{font-size:12px;color:#9aa7b8;margin-bottom:8px;word-break:break-all}}
.badge{{background:#2b6cb0;padding:2px 6px;border-radius:4px;font-size:12px}}
.muted{{color:#9aa7b8;font-size:12px}}
.imgs{{display:flex;gap:8px;align-items:center}}.imgs img{{max-height:220px;border-radius:4px}}
.imgs img.crop{{width:200px;height:200px;object-fit:cover;border:2px solid #f6e05e}}
.btns{{display:flex;gap:6px;margin-top:8px}}
button{{background:#252d3a;color:#e8edf2;border:1px solid #3c4657;border-radius:4px;
padding:5px 10px;cursor:pointer}}button.active{{background:#2f855a;border-color:#48bb78}}
</style></head><body>
<div class="bar"><h2 style="margin:0">{safe_title} ({count} candidates)</h2>
<span id="prog" class="muted">0 reviewed</span>
<button onclick="downloadJson()">Export reviewed JSON</button></div>
<div class="grid">{cards_html}</div>
<script>
const decisions={{}};
function mark(btn,val){{
  const c=btn.closest('.card'),id=c.dataset.id;
  decisions[id]={{decision:val,suggested_species:c.dataset.species,ts:new Date().toISOString()}};
  c.classList.add('done');
  c.querySelectorAll('button').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');
  document.getElementById('prog').textContent=Object.keys(decisions).length+' reviewed';
}}
function downloadJson(){{
  const blob=new Blob([JSON.stringify(decisions,null,2)],{{type:'application/json'}});
  const a=document.createElement('a');
  a.href=URL.createObjectURL(blob);
  a.download='weedz-review-decisions.json';
  a.click();
}}
</script></body></html>"""
