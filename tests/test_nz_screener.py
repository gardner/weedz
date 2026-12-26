"""Tests for production NZ cascade screener, trailcam bar masking, HTML triage export, and CLI."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import torch
import torch.nn as nn
from PIL import Image

from weedz.classification.nz_screener import (
    NZ_15_WATCHLIST,
    CascadeConfig,
    CascadeScreener,
    export_review_package,
    mask_trailcam_bars,
)
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.stage2_verifier import ContextVerifierHead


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


class _StubSiglip:
    def __init__(self, embed_dim: int = 32) -> None:
        self.embed_dim = embed_dim

    def encode(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray:
        return np.zeros((len(images), self.embed_dim), dtype=np.float32)


def test_mask_trailcam_bars_zeros_only_top_and_bottom_info_strips() -> None:
    arr = np.full((200, 300, 3), 200, dtype=np.uint8)
    img = Image.fromarray(arr, mode="RGB")
    masked = mask_trailcam_bars(img, top_fraction=0.05, bottom_fraction=0.06)
    out = np.asarray(masked)
    assert out.shape == (200, 300, 3)
    # Top 10 rows and bottom 12 rows filled with neutral letterbox grey (not bright green logos)
    assert tuple(out[0, 150]) == (124, 116, 104)
    assert tuple(out[199, 290]) == (124, 116, 104)
    # Center remains completely untouched
    assert tuple(out[100, 150]) == (200, 200, 200)


def test_nz_15_watchlist_contains_expected_priority_weeds() -> None:
    assert len(NZ_15_WATCHLIST) == 15
    for species in (
        "Clematis vitalba",
        "Cortaderia selloana",
        "Ulex europaeus",
        "Araujia sericifera",
        "Tradescantia fluminensis",
        "Hedychium gardnerianum",
        "Lupinus polyphyllus",
    ):
        assert species in NZ_15_WATCHLIST


def test_cascade_screener_screens_and_exports_review_package(tmp_path: Path) -> None:
    classes = NZ_15_WATCHLIST[:4]
    cfg = PatchMilConfig(
        classes=classes, watchlist=classes, image_size=80, pool_k=4, grid_rc=(2, 2)
    )
    det = PatchMilDetector(vit=_StubViT(), config=cfg, embed_dim=32, grid_size=5)
    head = ContextVerifierHead(embed_dim=32, num_classes=4, hidden_dim=16)
    screener = CascadeScreener(
        detector=det,
        siglip_encoder=_StubSiglip(),
        siglip_head=head,
        config=CascadeConfig(triage_threshold=0.0, mask_trailcam_bars=True),
        device="cpu",
    )
    img_path = tmp_path / "sample.jpg"
    Image.new("RGB", (400, 300), (50, 90, 40)).save(img_path)

    finding = screener.screen_file(img_path, sample_id="test-1", metadata={"source": "unit"})
    assert finding["sample_id"] == "test-1"
    assert finding["best_species"] in classes
    assert 0.0 <= finding["best_probability"] <= 1.0
    assert 0.0 <= finding["nonplant_probability"] <= 1.0
    assert finding["stage_reached"] == "stage2_verified"
    assert len(finding["best_box_px"]) == 4

    out_dir = tmp_path / "review_out"
    receipt = export_review_package([finding], out_dir, title="Unit Test Batch")
    assert (out_dir / "candidates.json").exists()
    assert (out_dir / "review_batch.html").exists()
    assert (out_dir / "crops" / "test-1_crop.jpg").exists()
    html = (out_dir / "review_batch.html").read_text(encoding="utf-8")
    assert "Unit Test Batch" in html
    assert "test-1" in html
    saved = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
    assert len(saved["candidates"]) == 1
    assert receipt["exported_candidates"] == 1


def test_nz_45_classes_and_cli_backbone_builder() -> None:
    from weedz.classification.nz_screener import NZ_45_CLASSES
    from weedz.classification.screener_cli import build_backbone_for_config

    assert len(NZ_45_CLASSES) == 45
    assert NZ_45_CLASSES[:15] == NZ_15_WATCHLIST
    for native_understory in (
        "Blechnum novae-zelandiae",
        "Asplenium bulbiferum",
        "Podocarpus",
        "Ripogonum scandens",
        "Coprosma",
    ):
        assert native_understory in NZ_45_CLASSES

    cfg_b = PatchMilConfig(image_size=518, backbone="plantclef_dinov2_vitb14")
    vit_b = build_backbone_for_config(cfg_b)
    assert int(vit_b.embed_dim) == 768  # type: ignore[arg-type]
    assert int(vit_b.grid) == 37  # type: ignore[arg-type]

    cfg_l = PatchMilConfig(image_size=512, backbone="plantdino_vitl16")
    vit_l = build_backbone_for_config(cfg_l)
    assert int(vit_l.embed_dim) == 1024  # type: ignore[arg-type]
    assert int(vit_l.grid) == 32  # type: ignore[arg-type]


def test_nz_65_classes_and_corner_watermark_masking() -> None:
    from weedz.classification.nz_screener import NZ_65_CLASSES

    assert len(NZ_65_CLASSES) == 65
    assert NZ_65_CLASSES[:15] == NZ_15_WATCHLIST
    for lookalike_v6 in (
        "Fuscospora cliffortioides",
        "Pseudopanax arboreus",
        "Schefflera digitata",
        "Aristotelia serrata",
        "Discaria toumatou",
        "Juncus",
        "Chionochloa",
    ):
        assert lookalike_v6 in NZ_65_CLASSES

    # 4:3 trailcam frame with a bright green RECONYX-style logo at (x=0.85, y=0.91)
    # and a white Browning/Bushnell-style corner logo at (x=0.05, y=0.92)
    arr = np.full((300, 400, 3), 200, dtype=np.uint8)
    arr[270:282, 320:380] = (0, 255, 0)
    arr[270:282, 10:36] = (255, 255, 255)
    masked = mask_trailcam_bars(Image.fromarray(arr, mode="RGB"), mask_corner_logo=True)
    out = np.asarray(masked)
    assert tuple(out[275, 350]) == (124, 116, 104)
    assert tuple(out[275, 20]) == (124, 116, 104)
    # Center forest floor at the same y=275 height stays untouched!
    assert tuple(out[275, 100]) == (200, 200, 200)


def test_cascade_screener_escalates_affine_shifted_candidate_and_tags_alert_tier(
    tmp_path: Path,
) -> None:
    from weedz.classification.patch_mil import CalibrationProfile

    classes = NZ_15_WATCHLIST[:2]
    cal = CalibrationProfile(
        temperatures=[0.5, 0.5],
        high_precision_thresholds={classes[0]: 0.03, classes[1]: 0.03},
        balanced_thresholds={classes[0]: 0.001, classes[1]: 0.001},
        shifts=[3.5, 3.5],
    )
    cfg = PatchMilConfig(
        classes=classes, watchlist=classes, image_size=80, pool_k=4, grid_rc=(2, 2)
    )
    det = PatchMilDetector(vit=_StubViT(), config=cfg, calibration=cal, embed_dim=32, grid_size=5)
    with torch.no_grad():
        for param in det.head.parameters():
            param.zero_()
        # Give class 0 a raw logit around +0.25:
        # shifted 1x1 prob = sigmoid((0.25 - 3.5)/0.5) = 0.0015 < triage_threshold=0.15,
        # but unshifted 1x1 triage score = sigmoid(0.25/0.5) = 0.622 >= 0.15 -> MUST escalate!
        det.head.prior_bias[0] = 0.25
        det.head.prior_bias[1] = -2.0

    screener = CascadeScreener(
        detector=det,
        siglip_encoder=_StubSiglip(),
        siglip_head=ContextVerifierHead(embed_dim=32, num_classes=2, hidden_dim=16),
        config=CascadeConfig(triage_threshold=0.15, nonplant_veto_threshold=0.99),
        device="cpu",
    )
    img_path = tmp_path / "affine_candidate.jpg"
    Image.new("RGB", (320, 240), (60, 110, 50)).save(img_path)

    finding = screener.screen_file(img_path, sample_id="aff-1")
    assert finding["stage_reached"] == "stage2_verified"
    assert finding["best_species"] == classes[0]
    assert finding["alert_tier"] == "balanced"

    with torch.no_grad():
        det.head.prior_bias[0] = -1.5
    low_finding = screener.screen_file(img_path, sample_id="aff-low")
    assert low_finding["stage_reached"] == "stage1a_triage_pass"
    assert low_finding["alert_tier"] == "below_threshold"
