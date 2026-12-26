"""Active-learning HTML review package export, native peak cropping, and collision-safe slugs."""

from __future__ import annotations

import hashlib
import html
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageOps

from weedz.classification.patch_mil import LETTERBOX_FILL, extract_peak_crop

_TIER_ORDER: dict[str, int] = {
    "below_threshold": 0,
    "balanced": 1,
    "high_precision": 2,
}


def finding_export_rank_key(item: dict[str, Any]) -> tuple[int, float, float]:
    """Rank findings across images by `(alert_tier_rank, hp_exceedance_ratio, best_probability)`."""
    prob = float(item["best_probability"])
    tier = _TIER_ORDER.get(str(item.get("alert_tier", "")), 0)
    exceedance = float(item.get("hp_exceedance_ratio", prob))
    return (tier, exceedance, prob)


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


def _open_upright_or_placeholder(image_path: str) -> Image.Image:
    try:
        with Image.open(image_path) as raw:
            return ImageOps.exif_transpose(raw).convert("RGB")
    except (OSError, ValueError, SyntaxError):
        return Image.new("RGB", (320, 240), LETTERBOX_FILL)


def _render_card_images(item: dict[str, Any], crops_dir: Path, thumbs_dir: Path) -> tuple[str, str]:
    slug = _safe_slug(str(item["sample_id"]), str(item["image_path"]))
    crop_rel = f"crops/{slug}_crop.jpg"
    thumb_rel = f"thumbs/{slug}_thumb.jpg"
    upright = _open_upright_or_placeholder(str(item["image_path"]))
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
    ranked = sorted(findings, key=finding_export_rank_key, reverse=True)[:max_items]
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
