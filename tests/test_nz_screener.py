"""Tests for production NZ cascade screener, trailcam bar masking, HTML triage export, and CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np
import pytest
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
    html = (out_dir / "review_batch.html").read_text(encoding="utf-8")
    assert "Unit Test Batch" in html
    assert "test-1" in html
    saved = json.loads((out_dir / "candidates.json").read_text(encoding="utf-8"))
    assert len(saved["candidates"]) == 1
    cand = saved["candidates"][0]
    assert re.fullmatch(r"crops/test-1_[0-9a-f]{8}_crop\.jpg", cand["crop_rel"])
    assert (out_dir / cand["crop_rel"]).exists()
    assert (out_dir / cand["thumb_rel"]).exists()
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


class _ColorCountingSiglip:
    """Stub SigLIP2 encoder distinguishing red hardware crops (+1) from green plant crops (-1)."""

    def __init__(self, embed_dim: int = 16) -> None:
        self.embed_dim = embed_dim
        self.encode_calls = 0

    def encode(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray:
        self.encode_calls += 1
        out = np.zeros((len(images), self.embed_dim), dtype=np.float32)
        for idx, im in enumerate(images):
            rgb = np.asarray(im.convert("RGB"), dtype=np.float32).mean(axis=(0, 1))
            out[idx, 0] = 1.0 if rgb[0] > rgb[1] else -1.0
        return out


class _PeakVerifierHead(ContextVerifierHead):
    def forward(
        self, tight_emb: torch.Tensor, context_emb: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        species = torch.zeros(tight_emb.shape[0], self.species_head.out_features)
        return species, tight_emb[:, 0] * 6.0


class _ControlledDetector(PatchMilDetector):
    def __init__(self, classes: tuple[str, ...], rows: list[dict[str, Any]]) -> None:
        cfg = PatchMilConfig(classes=classes, watchlist=classes, image_size=80, pool_k=4)
        super().__init__(vit=_StubViT(), config=cfg, embed_dim=32, grid_size=5)
        self._rows = rows

    def predict_image(
        self, image: Image.Image, *, device: str = "cpu", multiscale: bool = True
    ) -> dict[str, Any]:
        watchlist = [dict(r) for r in self._rows]
        best = max(watchlist, key=lambda item: float(item["probability"]))
        return {
            "width": image.width,
            "height": image.height,
            "best_species": best["species"],
            "best_probability": best["probability"],
            "best_peak_xy": list(best["peak_xy"]),
            "best_box_px": list(best["box_px"]),
            "watchlist": watchlist,
            "whole_heatmap": np.zeros((5, 5, len(self.config.classes)), dtype=np.float32),
        }


def test_stage2_veto_promotes_clean_runner_up_and_keeps_top_watchlist_consistent(
    tmp_path: Path,
) -> None:
    classes = NZ_15_WATCHLIST[:4]
    rows: list[dict[str, Any]] = [
        {
            "species": classes[0],
            "probability": 0.92,
            "raw_logit": 2.44235,
            "peak_xy": [0.9002, 0.9001],
            "box_px": [288, 288, 400, 400],
        },
        {
            "species": classes[1],
            "probability": 0.88,
            "raw_logit": 1.99243,
            "peak_xy": [0.8999, 0.9004],
            "box_px": [288, 288, 400, 400],
        },
        {
            "species": classes[2],
            "probability": 0.82,
            "raw_logit": 1.51635,
            "peak_xy": [0.20, 0.20],
            "box_px": [24, 24, 136, 136],
        },
        {
            "species": classes[3],
            "probability": 0.45,
            "raw_logit": -0.20067,
            "peak_xy": [0.50, 0.50],
            "box_px": [144, 144, 256, 256],
        },
    ]
    det = _ControlledDetector(classes, rows)
    siglip = _ColorCountingSiglip(embed_dim=16)
    head = _PeakVerifierHead(embed_dim=16, num_classes=4, hidden_dim=16)
    screener = CascadeScreener(
        detector=det,
        siglip_encoder=siglip,
        siglip_head=head,
        config=CascadeConfig(triage_threshold=0.15, nonplant_veto_threshold=0.80),
        device="cpu",
    )

    # Top-left green foliage at (0.20, 0.20); bottom-right red trap hardware at (0.90, 0.90)
    arr = np.full((400, 400, 3), 120, dtype=np.uint8)
    arr[:200, :200] = (20, 220, 40)
    arr[200:, 200:] = (240, 20, 20)
    img_path = tmp_path / "trap_plus_weed.png"
    Image.fromarray(arr, mode="RGB").save(img_path)

    finding = screener.screen_file(img_path, sample_id="veto-runner-up")
    # classes[0] and classes[1] share quantized peak (0.9, 0.9) -> 2 encode calls;
    # classes[2] at (0.2, 0.2) is clean -> 2 encode calls, then early stop before classes[3].
    assert siglip.encode_calls == 4
    assert finding["best_species"] == classes[2]
    assert finding["best_probability"] == pytest.approx(0.82, abs=1e-4)
    assert finding["best_peak_xy"] == [0.2, 0.2]
    assert finding["best_box_px"] == [24, 24, 136, 136]
    assert finding["alert_tier"] == "high_precision"
    assert finding["nonplant_probability"] < 0.01

    top = finding["top_watchlist"]
    assert top[0]["species"] == finding["best_species"]
    assert top[0]["probability"] == finding["best_probability"]
    assert top[0]["nonplant_probability"] == finding["nonplant_probability"]
    assert top[1]["species"] == classes[3]
    assert "nonplant_probability" not in top[1]
    assert top[2]["species"] == classes[0]
    assert top[2]["probability"] < 0.20
    assert top[2]["nonplant_probability"] > 0.99


def test_per_species_thresholds_strict_inequality_and_alert_ranking(tmp_path: Path) -> None:
    from weedz.classification.patch_mil import CalibrationProfile
    from weedz.classification.review_export import export_review_package as export_from_module

    assert export_from_module is export_review_package
    classes = NZ_15_WATCHLIST[:3]
    cal = CalibrationProfile(
        temperatures=[1.0, 1.0, 1.0],
        high_precision_thresholds={classes[0]: 0.30, classes[1]: 0.05, classes[2]: 0.10},
        balanced_thresholds={classes[0]: 0.25, classes[1]: 0.04, classes[2]: 0.05},
    )
    rows: list[dict[str, Any]] = [
        {
            "species": classes[0],
            "probability": 0.20,
            "raw_logit": -1.38629,
            "peak_xy": [0.50, 0.50],
            "box_px": [144, 144, 256, 256],
        },
        {
            "species": classes[1],
            "probability": 0.10,
            "raw_logit": -2.19722,
            "peak_xy": [0.90, 0.90],
            "box_px": [288, 288, 400, 400],
        },
        {
            "species": classes[2],
            "probability": 0.07,
            "raw_logit": -2.58669,
            "peak_xy": [0.20, 0.20],
            "box_px": [24, 24, 136, 136],
        },
    ]
    det = _ControlledDetector(classes, rows)
    det.calibration = cal

    # Without Stage 2: strict '>' comparison at threshold ties, and qualifying species[1] beats [0]
    s1_screener = CascadeScreener(
        detector=det, config=CascadeConfig(triage_threshold=0.50), device="cpu"
    )
    assert s1_screener._alert_tier(classes[1], 0.05) == "balanced"
    assert s1_screener._alert_tier(classes[1], 0.04) == "below_threshold"

    arr = np.full((400, 400, 3), 120, dtype=np.uint8)
    arr[:200, :200] = (20, 220, 40)
    arr[200:, 200:] = (240, 20, 20)
    img_path = tmp_path / "per_species.png"
    Image.fromarray(arr, mode="RGB").save(img_path)

    # Alert-eligible species[1] (p=0.10 > hp=0.05) MUST escalate past Stage-1a triage
    # even when raw probability (0.20) is below triage_threshold (0.50)!
    f_escalated = s1_screener.screen_file(img_path, sample_id="escalate-alert")
    assert f_escalated["stage_reached"] == "stage1b_multiscale"
    assert f_escalated["best_species"] == classes[1]
    assert f_escalated["alert_tier"] == "high_precision"
    assert f_escalated["hp_exceedance_ratio"] == pytest.approx(2.0, abs=1e-3)
    assert f_escalated["top_watchlist"][0]["species"] == classes[1]

    # Near-balanced candidate (p=0.01 > 0.20 * bal=0.008) also escalates for verification
    near_rows = [
        {**rows[0], "probability": 0.02, "raw_logit": -3.89182},
        {**rows[1], "probability": 0.01, "raw_logit": -4.59512},
        {**rows[2], "probability": 0.005, "raw_logit": -5.29330},
    ]
    near_det = _ControlledDetector(classes, near_rows)
    near_det.calibration = cal
    near_screener = CascadeScreener(
        detector=near_det, config=CascadeConfig(triage_threshold=0.50), device="cpu"
    )
    f_near = near_screener.screen_file(img_path, sample_id="near-bal")
    assert f_near["stage_reached"] == "stage1b_multiscale"

    # Far-below-threshold candidate stays in stage1a_triage_pass and is strictly below_threshold
    quiet_rows = [
        {**rows[0], "probability": 0.02, "raw_logit": -3.89182},
        {**rows[1], "probability": 0.005, "raw_logit": -5.29330},
        {**rows[2], "probability": 0.005, "raw_logit": -5.29330},
    ]
    quiet_det = _ControlledDetector(classes, quiet_rows)
    quiet_det.calibration = cal
    quiet_screener = CascadeScreener(
        detector=quiet_det, config=CascadeConfig(triage_threshold=0.50), device="cpu"
    )
    f_quiet = quiet_screener.screen_file(img_path, sample_id="quiet-pass")
    assert f_quiet["stage_reached"] == "stage1a_triage_pass"
    assert f_quiet["alert_tier"] == "below_threshold"

    # With Stage 2: species[1] (tier 2) is vetoed on red hardware, species[2] (tier 1) wins cleanly,
    # and below-threshold species[0] (tier 0) is skipped without extra SigLIP2 calls.
    siglip = _ColorCountingSiglip(embed_dim=16)
    s2_screener = CascadeScreener(
        detector=det,
        siglip_encoder=siglip,
        siglip_head=_PeakVerifierHead(embed_dim=16, num_classes=3, hidden_dim=16),
        config=CascadeConfig(triage_threshold=0.50, nonplant_veto_threshold=0.80),
        device="cpu",
    )
    f_s2 = s2_screener.screen_file(img_path, sample_id="s2-rank")
    assert f_s2["stage_reached"] == "stage2_verified"
    assert siglip.encode_calls == 4
    assert f_s2["best_species"] == classes[2]
    assert f_s2["alert_tier"] == "balanced"
    assert f_s2["top_watchlist"][0]["species"] == classes[2]
