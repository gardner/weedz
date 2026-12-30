"""Open-licensed, EXIF-free public labelling queue builder."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

from weedz.classification.nz_screener import mask_trailcam_bars
from weedz.discovery.public_labels import is_open_public_licence

MAX_EDGE = 1600
_LICENCE_DISPLAY = {
    "cc0": "CC0",
    "cc0-1.0": "CC0 1.0",
    "cc0 1.0": "CC0 1.0",
    "cc by": "CC BY",
    "cc-by": "CC BY",
    "cc by 4.0": "CC BY 4.0",
    "cc-by-4.0": "CC BY 4.0",
    "cc by 3.0": "CC BY 3.0",
    "cc-by-3.0": "CC BY 3.0",
    "cdla-permissive-1.0": "CDLA-Permissive-1.0",
    "cdla permissive 1.0": "CDLA-Permissive-1.0",
}


def format_public_licence(value: str) -> str:
    """Return a canonical display label for a verified open licence."""
    key = value.strip().casefold()
    return _LICENCE_DISPLAY.get(key, value.strip())


def export_clean_jpeg(
    src: Path, dst: Path, *, max_edge: int = MAX_EDGE, mask_bars: bool = False
) -> tuple[int, int]:
    """Decode upright RGB pixels, strip all EXIF/GPS metadata, and write a clean JPEG."""
    with Image.open(src) as raw:
        rgb = ImageOps.exif_transpose(raw).convert("RGB")
    if mask_bars:
        rgb = mask_trailcam_bars(rgb)
    w, h = rgb.size
    if max(w, h) > max_edge:
        scale = max_edge / max(w, h)
        new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
        rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
    clean = Image.fromarray(np.asarray(rgb), mode="RGB")
    dst.parent.mkdir(parents=True, exist_ok=True)
    clean.save(dst, format="JPEG", quality=88, optimize=True)
    return clean.size


def _interleave_buckets(buckets: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    picked: list[dict[str, Any]] = []
    idx = 0
    while len(picked) < limit and any(idx < len(b) for b in buckets):
        for bucket in buckets:
            if idx < len(bucket):
                picked.append(bucket[idx])
                if len(picked) >= limit:
                    break
        idx += 1
    return picked


def _inat_attribution(row: dict[str, Any]) -> str:
    raw = row.get("attribution")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    observer = str(row.get("observer") or "iNaturalist contributor")
    return f"Photo by {observer} via iNaturalist NZ"


def collect_inat_items(manifest_path: Path, *, limit: int) -> list[dict[str, Any]]:
    """Collect CC0 and CC BY New Zealand observations (refusing CC BY-NC / ARR)."""
    root = manifest_path.parent
    rows = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_species: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        lic = str(row.get("photo_license", ""))
        if not is_open_public_licence(lic):
            continue
        img_path = root / str(row.get("image_path", ""))
        if not img_path.is_file():
            continue
        obs_id = row.get("observation_id")
        by_species.setdefault(str(row.get("class_key", "")), []).append(
            {
                "src": img_path,
                "source_label": "New Zealand Field Observation",
                "attribution": _inat_attribution(row),
                "license": format_public_licence(lic),
                "source_url": f"https://www.inaturalist.org/observations/{obs_id}"
                if obs_id
                else None,
                "ai_hint_species": None,
                "mask_bars": False,
                "prefix": "nz-inat",
            }
        )
    return _interleave_buckets([by_species[k] for k in sorted(by_species)], limit)


def collect_lila_items(manifest_path: Path, *, limit: int) -> list[dict[str, Any]]:
    """Collect colour NZ Department of Conservation trail-camera scenes (CDLA-Permissive-1.0)."""
    root = manifest_path.parent
    rows = json.loads(manifest_path.read_text(encoding="utf-8"))
    seen_sites: set[str] = set()
    picked: list[dict[str, Any]] = []
    for row in rows:
        lic = str(row.get("license") or row.get("photo_license") or "CDLA-Permissive-1.0")
        if not is_open_public_licence(lic):
            continue
        loc = str(row.get("location") or "").strip()
        img_path = root / str(row.get("image_path", ""))
        if not row.get("is_color", True) or (loc and loc in seen_sites) or not img_path.is_file():
            continue
        if loc:
            seen_sites.add(loc)
        picked.append(
            {
                "src": img_path,
                "source_label": "NZ DOC Trail Camera",
                "attribution": "New Zealand Department of Conservation via LILA BC",
                "license": format_public_licence(lic),
                "source_url": "https://lila.science/datasets/nz-trailcams/",
                "ai_hint_species": None,
                "mask_bars": True,
                "prefix": "nz-doc",
            }
        )
        if len(picked) >= limit:
            break
    return picked


def collect_roadside_items(roadside_test_dir: Path, *, limit: int) -> list[dict[str, Any]]:
    """Collect CC BY 4.0 roadside driving frames without leaking route-coordinate filenames."""
    folders = (
        roadside_test_dir / "2_cytisus_scoparius",
        roadside_test_dir / "5_lupinus_polyphyllus",
        roadside_test_dir / "7_no_species",
    )
    pools: list[list[dict[str, Any]]] = []
    for folder in folders:
        if not folder.is_dir():
            continue
        pools.append(
            [
                {
                    "src": path,
                    "source_label": "Roadside Driving Survey",
                    "attribution": "Pl@ntNet Roadside Dataset (Botella et al., 2024)",
                    "license": "CC BY 4.0",
                    "source_url": "https://zenodo.org/records/14013930",
                    "ai_hint_species": None,
                    "mask_bars": False,
                    "prefix": "road",
                }
                for path in sorted(folder.glob("*.jpg"))
            ]
        )
    return _interleave_buckets(pools, limit)


def _atomic_write_text(dst: Path, content: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=dst.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        tmp_path.replace(dst)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _publish_staged_images(staged_images: Path, live_images: Path, keep_names: set[str]) -> None:
    live_images.mkdir(parents=True, exist_ok=True)
    for src in sorted(staged_images.glob("*.jpg")):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{src.name}.", dir=live_images)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copyfile(src, tmp_path)
            tmp_path.replace(live_images / src.name)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise
    for existing in live_images.glob("*.jpg"):
        if existing.name not in keep_names:
            existing.unlink(missing_ok=True)


def build_public_queue(items: list[dict[str, Any]], output_data_dir: Path) -> list[dict[str, Any]]:
    """Atomically stage and publish admissible photos to <output>/public-queue/."""
    for item in items:
        if not is_open_public_licence(str(item["license"])):
            raise ValueError(f"Unsupported public licence: {item['license']}")
    output_data_dir.mkdir(parents=True, exist_ok=True)
    qdir = output_data_dir / "public-queue"
    manifest_photos: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    keep_names: set[str] = set()

    with tempfile.TemporaryDirectory(prefix=".public-queue-stage-", dir=output_data_dir) as tmp:
        stage_images = Path(tmp) / "images"
        for item in items:
            src = Path(item["src"])
            digest = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            pid = f"{item['prefix']}-{digest}"
            filename = f"{pid}.jpg"
            w, h = export_clean_jpeg(
                src, stage_images / filename, mask_bars=bool(item.get("mask_bars"))
            )
            keep_names.add(filename)
            manifest_photos.append(
                {
                    "id": pid,
                    "image_file": f"images/{filename}",
                    "width": w,
                    "height": h,
                    "source_label": str(item["source_label"]),
                    "attribution": str(item["attribution"]),
                    "license": format_public_licence(str(item["license"])),
                    "source_url": item.get("source_url"),
                    "ai_hint_species": item.get("ai_hint_species"),
                }
            )
        _publish_staged_images(stage_images, qdir / "images", keep_names)
        payload = json.dumps({"photos": manifest_photos}, indent=2, ensure_ascii=False) + "\n"
        _atomic_write_text(qdir / "manifest.json", payload)
    return manifest_photos
