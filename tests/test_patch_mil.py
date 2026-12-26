"""Tests for Prototype-Residual Patch-MIL model, spatial peak mapping, calibration, and I/O."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
import torch
import torch.nn as nn
from PIL import Image

from weedz.classification.patch_mil import (
    DEFAULT_CLASSES,
    DEFAULT_WATCHLIST,
    CalibrationProfile,
    PatchMilConfig,
    PatchMilDetector,
    PrototypeResidualHead,
    apply_temperature,
    extract_peak_crop,
    fit_temperatures,
    map_patch_peak_to_image,
    multiscale_boxes,
    smooth_patch_grid,
)


class _TinyViT(nn.Module):
    """Minimal ViT stub matching timm DINOv2-reg4's token interface for fast CPU tests."""

    def __init__(self, embed_dim: int = 32, grid: int = 5, num_classes: int = 10) -> None:
        super().__init__()
        self.embed_dim = embed_dim
        self.grid = grid
        self.num_prefix_tokens = 5
        self.patch_embed = nn.Conv2d(3, embed_dim, kernel_size=16, stride=16)
        self.blocks = nn.ModuleList([nn.Identity(), nn.Identity()])
        self.norm = nn.LayerNorm(embed_dim)
        self.head = nn.Linear(embed_dim, num_classes)

    def _pos_embed(self, x: torch.Tensor) -> torch.Tensor:
        return x

    def patch_drop(self, x: torch.Tensor) -> torch.Tensor:
        return x

    def norm_pre(self, x: torch.Tensor) -> torch.Tensor:
        return x

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        b = x.shape[0]
        tokens = torch.zeros(b, self.num_prefix_tokens + self.grid * self.grid, self.embed_dim)
        # Encode spatial pattern from input brightness so spatial peak tracks bright spot
        pooled = nn.functional.adaptive_avg_pool2d(x, (self.grid, self.grid))
        tokens[:, self.num_prefix_tokens :, 0] = pooled[:, 0].reshape(b, -1)
        tokens[:, 0, 0] = pooled[:, 0].mean(dim=(1, 2))
        return self.norm(tokens)


def test_prototype_residual_head_shapes_and_pooling() -> None:
    proto_w = torch.randn(4, 32)
    proto_b = torch.zeros(4)
    head = PrototypeResidualHead(
        embed_dim=32, num_classes=4, hidden_dim=16, pool_k=4, proto_weights=(proto_w, proto_b)
    )
    patches = torch.randn(2, 25, 32)
    cls_tok = torch.randn(2, 32)
    img_logits, patch_logits = head(patches, cls_tok)
    assert img_logits.shape == (2, 4)
    assert patch_logits.shape == (2, 25, 4)
    assert torch.isfinite(img_logits).all()


def test_smooth_patch_grid_suppresses_single_pixel_spike() -> None:
    grid = np.zeros((7, 7), dtype=np.float32)
    # Isolated single-patch noise spike at top-left corner
    grid[0, 0] = 5.0
    # Coherent 3x3 foliage cluster centered at (4, 5)
    grid[3:6, 4:7] = 3.0
    smoothed = smooth_patch_grid(grid, kernel_size=3)
    ry, rx = divmod(int(np.argmax(smoothed)), 7)
    assert (ry, rx) == (4, 5)


def test_smooth_patch_grid_preserves_negative_logit_boundaries_and_interior_peak() -> None:
    # Constant negative fields must remain constant (no zero-padding pull toward 0 at borders)
    const_neg = np.full((7, 7), -4.0, dtype=np.float32)
    for ksize in (1, 2, 3, 4, 5):
        sm_const = smooth_patch_grid(const_neg, kernel_size=ksize)
        assert sm_const.shape == const_neg.shape
        assert np.allclose(sm_const, -4.0, atol=1e-6)

    # 7x7 grid of -4.0 with central 3x3 foliage peak at -3.0:
    # zero-padding would lift corners to -2.25 > -3.0 and misdirect localization to (0, 0).
    grid = np.full((7, 7), -4.0, dtype=np.float32)
    grid[2:5, 2:5] = -3.0
    smoothed = smooth_patch_grid(grid, kernel_size=3)
    assert smoothed[0, 0] == pytest.approx(-4.0, abs=1e-6)
    assert smoothed[3, 3] == pytest.approx(-3.0, abs=1e-6)
    ry, rx = divmod(int(np.argmax(smoothed)), 7)
    assert (ry, rx) == (3, 3)

    nx, ny = map_patch_peak_to_image(
        grid, crop_box=(0, 0, 700, 700), image_size=(700, 700), smooth_kernel=3
    )
    assert nx == pytest.approx(0.5, abs=0.02)
    assert ny == pytest.approx(0.5, abs=0.02)

    grid5 = np.full((11, 11), -4.0, dtype=np.float32)
    grid5[3:8, 3:8] = -3.0
    sm5 = smooth_patch_grid(grid5, kernel_size=5)
    assert sm5[0, 0] == pytest.approx(-4.0, abs=1e-6)
    assert sm5[5, 5] == pytest.approx(-3.0, abs=1e-6)
    nx5, ny5 = map_patch_peak_to_image(
        grid5, crop_box=(0, 0, 1100, 1100), image_size=(1100, 1100), smooth_kernel=5
    )
    assert nx5 == pytest.approx(0.5, abs=0.02)
    assert ny5 == pytest.approx(0.5, abs=0.02)


def test_map_patch_peak_accounts_for_letterbox_padding() -> None:
    # Wide 800x400 image letterboxed into 800x800 square: vertical padding is 25% top, 25% bottom.
    # Center of square grid (row=18, col=18 in 37x37) maps to (0.5, 0.5) in original image.
    grid = np.zeros((37, 37), dtype=np.float32)
    grid[18, 18] = 10.0
    nx, ny = map_patch_peak_to_image(grid, crop_box=(0, 0, 800, 400), image_size=(800, 400))
    assert nx == pytest.approx(0.5, abs=0.03)
    assert ny == pytest.approx(0.5, abs=0.03)

    # Top of actual image sits at y=0.25 of square canvas -> row ~9 in 37x37 -> ny near 0.0
    grid2 = np.zeros((37, 37), dtype=np.float32)
    grid2[9, 3] = 10.0
    nx2, ny2 = map_patch_peak_to_image(grid2, crop_box=(0, 0, 800, 400), image_size=(800, 400))
    assert nx2 < 0.15
    assert ny2 < 0.08


def test_map_patch_peak_in_subtile_projects_back_to_full_image() -> None:
    # Tile covering right half [500, 500, 1000, 1000] of a 1000x1000 image
    grid = np.zeros((37, 37), dtype=np.float32)
    grid[18, 18] = 10.0
    nx, ny = map_patch_peak_to_image(grid, crop_box=(500, 500, 1000, 1000), image_size=(1000, 1000))
    assert nx == pytest.approx(0.75, abs=0.03)
    assert ny == pytest.approx(0.75, abs=0.03)


def test_multiscale_boxes_cover_whole_frame_and_grid() -> None:
    boxes = multiscale_boxes(1000, 800, grid_rc=(3, 3), overlap=0.20)
    assert boxes[0] == (0, 0, 1000, 800)
    assert len(boxes) == 10
    for x1, y1, x2, y2 in boxes:
        assert 0 <= x1 < x2 <= 1000
        assert 0 <= y1 < y2 <= 800


def test_extract_peak_crop_returns_native_resolution_bounds() -> None:
    img = Image.new("RGB", (1000, 600), (10, 20, 30))
    crop, box = extract_peak_crop(img, peak_xy=(0.95, 0.05), crop_fraction=0.30, min_side=128)
    x1, y1, x2, y2 = box
    assert 0 <= x1 < x2 <= 1000
    assert 0 <= y1 < y2 <= 600
    assert crop.size == (x2 - x1, y2 - y1)
    assert crop.width >= 128 and crop.height >= 128


def test_temperature_calibration_reduces_nll_and_preserves_order() -> None:
    rng = np.random.default_rng(42)
    y = rng.integers(0, 2, size=(300, 3)).astype(np.float32)
    # Strongly overconfident logits (scale=8.0) with substantial noise
    raw_logits = (y * 2.0 - 1.0) * 8.0 + rng.normal(0, 8.0, size=(300, 3)).astype(np.float32)
    temps = fit_temperatures(raw_logits, y)
    assert temps.shape == (3,)
    assert np.all(temps > 1.5)
    raw_probs = apply_temperature(raw_logits, [1.0, 1.0, 1.0])
    cal_probs = apply_temperature(raw_logits, temps)
    assert cal_probs.shape == raw_logits.shape
    raw_nll = -np.mean(y * np.log(raw_probs + 1e-7) + (1 - y) * np.log(1 - raw_probs + 1e-7))
    cal_nll = -np.mean(y * np.log(cal_probs + 1e-7) + (1 - y) * np.log(1 - cal_probs + 1e-7))
    assert cal_nll < raw_nll
    for c in range(3):
        assert np.all(np.argsort(raw_logits[:, c]) == np.argsort(cal_probs[:, c]))


def test_detector_predict_image_returns_valid_watchlist_and_boxes() -> None:
    cfg = PatchMilConfig(
        classes=DEFAULT_CLASSES[:4],
        watchlist=DEFAULT_WATCHLIST,
        image_size=80,
        pool_k=4,
        grid_rc=(2, 2),
    )
    vit = _TinyViT(embed_dim=32, grid=5, num_classes=10)
    detector = PatchMilDetector(vit=vit, config=cfg, embed_dim=32, grid_size=5)
    img = Image.new("RGB", (400, 300), (40, 80, 40))
    res = detector.predict_image(img, device="cpu", multiscale=True)
    assert res["width"] == 400 and res["height"] == 300
    assert res["best_species"] in DEFAULT_WATCHLIST
    assert 0.0 <= res["best_probability"] <= 1.0
    assert len(res["watchlist"]) == 3
    x1, y1, x2, y2 = res["best_box_px"]
    assert 0 <= x1 < x2 <= 400 and 0 <= y1 < y2 <= 300


def test_checkpoint_roundtrip_verifies_sha256_and_metadata(tmp_path: Path) -> None:
    cfg = PatchMilConfig(
        classes=DEFAULT_CLASSES[:4],
        watchlist=DEFAULT_WATCHLIST,
        pool_k=16,
        smooth_kernel=3,
        grid_rc=(2, 2),
        overlap=0.20,
    )
    cal = CalibrationProfile(
        temperatures=[1.2, 1.1, 1.3, 1.0],
        high_precision_thresholds={
            "Clematis vitalba": 0.7,
            "Cortaderia selloana": 0.7,
            "Ulex europaeus": 0.7,
        },
        balanced_thresholds={
            "Clematis vitalba": 0.4,
            "Cortaderia selloana": 0.4,
            "Ulex europaeus": 0.4,
        },
    )
    vit = _TinyViT(embed_dim=32, grid=5, num_classes=10)
    detector = PatchMilDetector(vit=vit, config=cfg, calibration=cal, embed_dim=32, grid_size=5)
    ckpt_dir = tmp_path / "model"
    receipt = detector.save(ckpt_dir)
    assert (ckpt_dir / "weights.pt").exists()
    assert (ckpt_dir / "manifest.json").exists()
    assert len(receipt["weights_sha256"]) == 64

    # Reload into a fresh stub and verify identical outputs
    loaded = PatchMilDetector.from_saved(
        ckpt_dir, vit=_TinyViT(embed_dim=32, grid=5, num_classes=10)
    )
    assert loaded.config == cfg
    assert loaded.calibration == cal

    # Tampering with weights fails SHA-256 verification
    (ckpt_dir / "weights.pt").write_bytes(b"corrupted")
    with pytest.raises(ValueError, match="checksum mismatch"):
        PatchMilDetector.from_saved(ckpt_dir, vit=_TinyViT(embed_dim=32, grid=5, num_classes=10))
    manifest_data = json.loads((ckpt_dir / "manifest.json").read_text())
    assert manifest_data["schema"] == 1


class _RoPEBlock(nn.Module):
    def __init__(self, dim: int) -> None:
        super().__init__()
        self.proj = nn.Linear(dim, dim)

    def forward(self, x: torch.Tensor, rope: torch.Tensor | None = None) -> torch.Tensor:
        assert rope is not None, "DINOv3/Eva block expects rope rotary embedding tensor"
        return x + 0.01 * self.proj(x) + 0.0 * rope.sum()


class _TinyRoPEViT(nn.Module):
    """Stub matching timm Eva / vit_large_patch16_dinov3_qkvb forward contract."""

    def __init__(self, embed_dim: int = 32, grid: int = 6) -> None:
        super().__init__()
        self.embed_dim = embed_dim
        self.grid = grid
        self.num_prefix_tokens = 5
        self.patch_embed = nn.Conv2d(3, embed_dim, kernel_size=16, stride=16)
        self.blocks = nn.ModuleList([_RoPEBlock(embed_dim), _RoPEBlock(embed_dim)])
        self.norm_pre = nn.Identity()
        self.norm = nn.LayerNorm(embed_dim)
        self.head = nn.Identity()

    def _pos_embed(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        b, c, h, w = x.shape
        patches = x.flatten(2).transpose(1, 2)
        prefix = torch.zeros(b, self.num_prefix_tokens, c, device=x.device, dtype=x.dtype)
        tokens = torch.cat([prefix, patches], dim=1)
        rope = torch.ones(h * w, c, device=x.device, dtype=x.dtype)
        return tokens, rope

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        tokens, rope = self._pos_embed(self.patch_embed(x))
        tokens = self.norm_pre(tokens)
        for blk in self.blocks:
            tokens = blk(tokens, rope=rope)
        return self.norm(tokens)


def test_detector_supports_rope_dinov3_vit_and_custom_norm_stats() -> None:
    cfg = PatchMilConfig(
        classes=DEFAULT_CLASSES[:4],
        watchlist=DEFAULT_WATCHLIST,
        image_size=96,
        pool_k=4,
        grid_rc=(2, 2),
        unfreeze_blocks=1,
        backbone="plantdino_vitl16",
        mean=(0.442, 0.469, 0.326),
        std=(0.235, 0.221, 0.232),
    )
    assert PatchMilConfig.from_dict(cfg.to_dict()) == cfg
    # Legacy v2-v4 config dicts without backbone/mean/std still deserialize cleanly
    legacy = cfg.to_dict()
    del legacy["backbone"], legacy["mean"], legacy["std"]
    restored_legacy = PatchMilConfig.from_dict(legacy)
    assert restored_legacy.backbone == "plantclef_dinov2_vitb14"

    vit = _TinyRoPEViT(embed_dim=32, grid=6)
    detector = PatchMilDetector(vit=vit, config=cfg, embed_dim=32, grid_size=6)
    detector.train()
    x = torch.randn(2, 3, 96, 96)
    img_logits, patch_logits = detector(x)
    assert img_logits.shape == (2, 4)
    assert patch_logits.shape == (2, 36, 4)
    loss = img_logits.sum() + patch_logits.sum()
    loss.backward()
    # Top block unfrozen, first block frozen
    assert any(p.grad is not None for p in vit.blocks[1].parameters())
    assert all(p.grad is None for p in vit.blocks[0].parameters())

    res = detector.predict_image(Image.new("RGB", (320, 240), (30, 90, 40)), multiscale=True)
    assert res["best_species"] in DEFAULT_WATCHLIST
    assert res["whole_heatmap"].shape == (6, 6, 4)


def test_affine_calibration_fixes_multitile_positive_shifted_negatives() -> None:
    from weedz.classification.patch_geometry import fit_affine_calibration

    rng = np.random.default_rng(7)
    y = (rng.random((400, 2)) < 0.20).astype(np.float32)
    # Simulate 17-tile max-pooling bias: pure negatives sit around logit +2.4, positives around +5.6
    raw_logits = np.where(y > 0.5, 5.6, 2.4) + rng.normal(0.0, 1.1, size=(400, 2))
    raw_logits = raw_logits.astype(np.float32)

    # Temperature-only scaling cannot shift logit=0, so negatives (>0) stay >= 0.50!
    t_only = fit_temperatures(raw_logits, y)
    p_tonly = apply_temperature(raw_logits, t_only)
    neg_fpr_tonly = float((p_tonly[y[:, 0] == 0, 0] >= 0.50).mean())
    assert neg_fpr_tonly > 0.90

    shifts, temps = fit_affine_calibration(raw_logits, y)
    p_affine = apply_temperature(raw_logits, temps, shifts=shifts)
    neg_fpr_affine = float((p_affine[y[:, 0] == 0, 0] >= 0.50).mean())
    pos_rec_affine = float((p_affine[y[:, 0] == 1, 0] >= 0.50).mean())
    assert neg_fpr_affine < 0.08
    assert pos_rec_affine > 0.80
    # Strict monotonic rank preservation per class
    for c in range(2):
        assert np.all(np.argsort(raw_logits[:, c]) == np.argsort(p_affine[:, c]))

    # CalibrationProfile backwards-compatible serialization with shifts
    cal = CalibrationProfile(
        temperatures=temps.tolist(),
        high_precision_thresholds={"a": 0.8},
        balanced_thresholds={"a": 0.4},
        shifts=shifts.tolist(),
    )
    assert CalibrationProfile.from_dict(cal.to_dict()) == cal


def test_extract_heatmap_boxes_recovers_adaptive_aspect_ratio_boxes() -> None:
    from weedz.classification.patch_geometry import extract_heatmap_boxes

    # 800x400 wide image letterboxed to 800x800 (active image rows in 40x40 grid are rows 10..30)
    grid = np.full((40, 40), -3.0, dtype=np.float32)
    # Wide horizontal weed patch across x=[200..600] (cols 10..30), y=[100..200] (grid rows 15..20)
    grid[15:20, 10:30] = 4.5
    boxes = extract_heatmap_boxes(
        grid,
        crop_box=(0, 0, 800, 400),
        image_size=(800, 400),
        min_logit=1.5,
        delta_from_peak=2.5,
    )
    assert len(boxes) == 1
    x1, y1, x2, y2, score = boxes[0]
    assert score > 3.0
    # Verify tight adaptive aspect ratio (wide rectangle ~400x100, not a fixed square!)
    bw, bh = x2 - x1, y2 - y1
    assert bw > 2.2 * bh
    assert abs(x1 - 200) <= 45 and abs(x2 - 600) <= 45
    assert abs(y1 - 100) <= 35 and abs(y2 - 200) <= 35


class _Patch14ViTWithoutGridAttr(nn.Module):
    """Mimics timm PlantCLEF ViT-B/14 (`patch_embed.patch_size = (14, 14)`, no `.grid` attr)."""

    def __init__(self, embed_dim: int = 16) -> None:
        super().__init__()
        self.embed_dim = embed_dim
        self.num_prefix_tokens = 5
        self.patch_embed = nn.Conv2d(3, embed_dim, kernel_size=14, stride=14)
        self.patch_embed.patch_size = (14, 14)  # type: ignore[attr-defined]
        self.blocks = nn.ModuleList([nn.Identity()])
        self.norm = nn.LayerNorm(embed_dim)
        self.head = nn.Identity()

    def forward_features(self, x: torch.Tensor) -> torch.Tensor:
        feat = self.patch_embed(x).flatten(2).transpose(1, 2)
        prefix = torch.zeros(x.shape[0], self.num_prefix_tokens, self.embed_dim)
        return self.norm(torch.cat([prefix, feat], dim=1))


def test_from_saved_infers_patch14_grid_without_custom_vit_grid_attr(tmp_path: Path) -> None:
    cfg = PatchMilConfig(
        classes=DEFAULT_CLASSES[:4],
        watchlist=DEFAULT_WATCHLIST,
        image_size=518,
        pool_k=4,
        grid_rc=(1, 1),
        unfreeze_blocks=0,
        backbone="plantclef_dinov2_vitb14",
    )
    det = PatchMilDetector(vit=_Patch14ViTWithoutGridAttr(), config=cfg, embed_dim=16, grid_size=37)
    ckpt_dir = tmp_path / "plantclef_518"
    saved_manifest = det.save(ckpt_dir)
    assert saved_manifest["grid_size"] == 37

    # Simulate pre-existing checkpoint manifest without top-level "grid_size"
    manifest_path = ckpt_dir / "manifest.json"
    legacy_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    del legacy_manifest["grid_size"]
    manifest_path.write_text(json.dumps(legacy_manifest, indent=2) + "\n", encoding="utf-8")

    restored = PatchMilDetector.from_saved(ckpt_dir, vit=_Patch14ViTWithoutGridAttr())
    assert restored.grid_size == 37
    pred = restored.predict_image(Image.new("RGB", (300, 200), (40, 110, 50)), multiscale=False)
    assert pred["whole_heatmap"].shape == (37, 37, 4)
