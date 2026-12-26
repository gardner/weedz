"""Tests for `review_export.py` collision resistance, fallback placeholders, and `screener_cli`."""

from __future__ import annotations

import io
import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import torch
import torch.nn as nn
from PIL import Image, ImageFile

from weedz.classification import screener_cli
from weedz.classification.nz_screener import NZ_15_WATCHLIST
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.review_export import export_review_package


class _StubViT(nn.Module):
    def __init__(self, embed_dim: int = 32, grid: int = 5) -> None:
        super().__init__()
        self.embed_dim = embed_dim
        self.grid = grid
        self.num_prefix_tokens = 5
        self.blocks = nn.ModuleList([nn.Identity()])
        self.norm = nn.LayerNorm(embed_dim)

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        b = x.shape[0]
        tok = torch.zeros(b, self.num_prefix_tokens + self.grid * self.grid, self.embed_dim)
        pooled = nn.functional.adaptive_avg_pool2d(x, (self.grid, self.grid))
        tok[:, self.num_prefix_tokens :, 0] = pooled[:, 0].reshape(b, -1)
        return self.norm(tok)


def test_collect_inputs_and_review_export_prevent_subfolder_and_slug_collisions(
    tmp_path: Path,
) -> None:
    source_dir = tmp_path / "cameras"
    (source_dir / "cam1").mkdir(parents=True)
    (source_dir / "cam2").mkdir(parents=True)
    red_path = source_dir / "cam1" / "IMG_0001.jpg"
    blue_path = source_dir / "cam2" / "IMG_0001.jpg"
    Image.new("RGB", (240, 240), (230, 20, 20)).save(red_path, quality=95)
    Image.new("RGB", (240, 240), (20, 40, 230)).save(blue_path, quality=95)

    collected = screener_cli._collect_inputs(source_dir, limit=None)
    assert [sid for sid, _, _ in collected] == ["cam1/IMG_0001", "cam2/IMG_0001"]

    long_prefix = "site_alpha_" * 9
    base_finding: dict[str, Any] = {
        "width": 240,
        "height": 240,
        "best_species": "Ulex europaeus",
        "common_name": "Gorse",
        "alert_tier": "high_precision",
        "nonplant_probability": 0.01,
        "best_peak_xy": [0.5, 0.5],
        "best_box_px": [30, 30, 210, 210],
        "stage_reached": "stage2_verified",
        "top_watchlist": [],
        "metadata": {},
    }
    findings = [
        {
            **base_finding,
            "sample_id": "IMG_0001",
            "image_path": str(red_path),
            "best_probability": 0.95,
        },
        {
            **base_finding,
            "sample_id": "IMG_0001",
            "image_path": str(blue_path),
            "best_probability": 0.90,
        },
        {
            **base_finding,
            "sample_id": f"{long_prefix}_A",
            "image_path": str(red_path),
            "best_probability": 0.85,
        },
        {
            **base_finding,
            "sample_id": f"{long_prefix}_B",
            "image_path": str(blue_path),
            "best_probability": 0.80,
        },
    ]
    out_dir = tmp_path / "pkg"
    receipt = export_review_package(findings, out_dir)
    assert receipt["exported_candidates"] == 4

    payload = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
    candidates = payload["candidates"]
    exported_ids = [c["sample_id"] for c in candidates]
    crop_rels = [c["crop_rel"] for c in candidates]
    thumb_rels = [c["thumb_rel"] for c in candidates]
    assert len(set(exported_ids)) == 4
    assert len(set(crop_rels)) == 4
    assert len(set(thumb_rels)) == 4
    for cand in candidates:
        assert (out_dir / cand["crop_rel"]).exists()
        assert (out_dir / cand["thumb_rel"]).exists()

    crop_0 = np.asarray(Image.open(out_dir / candidates[0]["crop_rel"])).mean(axis=(0, 1))
    crop_1 = np.asarray(Image.open(out_dir / candidates[1]["crop_rel"])).mean(axis=(0, 1))
    assert crop_0[0] > 180 and crop_0[2] < 60
    assert crop_1[2] > 180 and crop_1[0] < 60

    html_text = (out_dir / "review_batch.html").read_text(encoding="utf-8")
    data_ids = re.findall(r'class="card" data-id="([^"]+)"', html_text)
    assert data_ids == exported_ids


def test_cli_skips_corrupt_images_supports_truncated_and_export_placeholder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    classes = NZ_15_WATCHLIST[:3]
    cfg = PatchMilConfig(
        classes=classes,
        watchlist=classes,
        image_size=70,
        pool_k=4,
        grid_rc=(2, 2),
        backbone="plantclef_dinov2_vitb14",
    )
    model_dir = tmp_path / "saved_model"
    det = PatchMilDetector(vit=_StubViT(), config=cfg, embed_dim=32, grid_size=5)
    det.save(model_dir)
    monkeypatch.setattr(screener_cli, "build_backbone_for_config", lambda _c: _StubViT())

    in_dir = tmp_path / "photos"
    in_dir.mkdir()
    good_path = in_dir / "01_good.jpg"
    Image.new("RGB", (240, 240), (40, 140, 50)).save(good_path, format="JPEG")
    (in_dir / "02_corrupt.jpg").write_bytes(b"not-an-image-payload")

    buf = io.BytesIO()
    rng = np.random.default_rng(0)
    noisy = Image.fromarray(rng.integers(0, 255, size=(320, 320, 3), dtype=np.uint8), mode="RGB")
    noisy.save(buf, format="JPEG", quality=95)
    raw_jpeg = buf.getvalue()
    (in_dir / "03_truncated.jpg").write_bytes(raw_jpeg[: int(len(raw_jpeg) * 0.65)])

    out_strict = tmp_path / "out_strict"
    screener_cli.main(
        ["--model-dir", str(model_dir), "--input", str(in_dir), "--output", str(out_strict)]
    )
    unreadable_strict = json.loads((out_strict / "unreadable.json").read_text(encoding="utf-8"))
    assert len(unreadable_strict) == 2
    cands_strict = json.loads((out_strict / "candidates.json").read_text(encoding="utf-8"))
    assert cands_strict["count"] == 1

    out_trunc = tmp_path / "out_trunc"
    screener_cli.main(
        [
            "--model-dir",
            str(model_dir),
            "--input",
            str(in_dir),
            "--output",
            str(out_trunc),
            "--allow-truncated",
        ]
    )
    assert ImageFile.LOAD_TRUNCATED_IMAGES is False
    unreadable_trunc = json.loads((out_trunc / "unreadable.json").read_text(encoding="utf-8"))
    assert len(unreadable_trunc) == 1
    assert unreadable_trunc[0]["sample_id"] == "02_corrupt"
    cands_trunc = json.loads((out_trunc / "candidates.json").read_text(encoding="utf-8"))
    assert cands_trunc["count"] == 2

    missing_finding = {**cands_strict["candidates"][0], "image_path": str(tmp_path / "gone.jpg")}
    fallback_dir = tmp_path / "out_fallback"
    receipt = export_review_package([missing_finding], fallback_dir)
    assert receipt["exported_candidates"] == 1


def test_review_export_ranks_by_alert_tier_and_cli_writes_all_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    img_path = tmp_path / "leaf.jpg"
    Image.new("RGB", (200, 200), (50, 120, 40)).save(img_path)
    base: dict[str, Any] = {
        "image_path": str(img_path),
        "width": 200,
        "height": 200,
        "common_name": "",
        "nonplant_probability": 0.0,
        "best_peak_xy": [0.5, 0.5],
        "best_box_px": [20, 20, 180, 180],
        "stage_reached": "stage2_verified",
        "top_watchlist": [],
        "metadata": {},
    }
    below_high_p = {
        **base,
        "sample_id": "cortaderia_below",
        "best_species": "Cortaderia selloana",
        "best_probability": 0.20,
        "alert_tier": "below_threshold",
        "hp_exceedance_ratio": 0.65,
    }
    hp_low_p = {
        **base,
        "sample_id": "lonicera_alert",
        "best_species": "Lonicera japonica",
        "best_probability": 0.01,
        "alert_tier": "high_precision",
        "hp_exceedance_ratio": 9.5,
    }
    pkg_dir = tmp_path / "ranked_pkg"
    export_review_package([below_high_p, hp_low_p], pkg_dir, max_items=1)
    saved = json.loads((pkg_dir / "candidates.json").read_text(encoding="utf-8"))
    assert [c["sample_id"] for c in saved["candidates"]] == ["lonicera_alert"]

    # CLI with --max-export 1 still persists every screened image in all_findings.json
    classes = NZ_15_WATCHLIST[:3]
    cfg = PatchMilConfig(classes=classes, watchlist=classes, image_size=70, pool_k=4)
    model_dir = tmp_path / "cli_model"
    PatchMilDetector(vit=_StubViT(), config=cfg, embed_dim=32, grid_size=5).save(model_dir)
    monkeypatch.setattr(screener_cli, "build_backbone_for_config", lambda _c: _StubViT())

    photos_dir = tmp_path / "three_photos"
    photos_dir.mkdir()
    for idx in range(3):
        Image.new("RGB", (200, 200), (40 + idx * 10, 130, 50)).save(photos_dir / f"p{idx}.jpg")

    cli_out = tmp_path / "cli_out"
    screener_cli.main(
        [
            "--model-dir",
            str(model_dir),
            "--input",
            str(photos_dir),
            "--output",
            str(cli_out),
            "--max-export",
            "1",
        ]
    )
    exported_cands = json.loads((cli_out / "candidates.json").read_text(encoding="utf-8"))
    all_findings = json.loads((cli_out / "all_findings.json").read_text(encoding="utf-8"))
    assert exported_cands["count"] == 1
    assert len(all_findings) == 3
