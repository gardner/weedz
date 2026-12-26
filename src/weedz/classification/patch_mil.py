"""Prototype-Residual Dense Patch-MIL detector for NZ invasive plants.

Combines multi-label sigmoid heads over NZ targets + lookalikes + hard negatives,
spatial patch-token Top-K LogSumExp MIL pooling, centered 3x3 Gaussian-smoothed peak
localization, temperature calibration, and DINOv2 / DINOv3 RoPE ViT support.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
from PIL import Image, ImageOps

from weedz.classification.patch_geometry import (
    IMAGENET_MEAN,
    IMAGENET_STD,
    LETTERBOX_FILL,
    PLANTDINO_MEAN,
    PLANTDINO_STD,
    apply_temperature,
    extract_heatmap_boxes,
    extract_peak_crop,
    fit_affine_calibration,
    fit_temperatures,
    make_transform,
    map_patch_peak_to_image,
    multiscale_boxes,
    pad_to_square,
    smooth_patch_grid,
)

__all__ = [
    "CalibrationProfile",
    "DEFAULT_CLASSES",
    "DEFAULT_WATCHLIST",
    "IMAGENET_MEAN",
    "IMAGENET_STD",
    "LETTERBOX_FILL",
    "PLANTDINO_MEAN",
    "PLANTDINO_STD",
    "PatchMilConfig",
    "PatchMilDetector",
    "PrototypeResidualHead",
    "apply_temperature",
    "extract_heatmap_boxes",
    "extract_peak_crop",
    "fit_affine_calibration",
    "fit_temperatures",
    "make_transform",
    "map_patch_peak_to_image",
    "multiscale_boxes",
    "pad_to_square",
    "smooth_patch_grid",
]

DEFAULT_WATCHLIST: tuple[str, ...] = (
    "Clematis vitalba",
    "Cortaderia selloana",
    "Ulex europaeus",
)
DEFAULT_CLASSES: tuple[str, ...] = (
    "Clematis vitalba",
    "Cortaderia selloana",
    "Ulex europaeus",
    "Cortaderia jubata",
    "Cytisus scoparius",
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


@dataclass(frozen=True)
class PatchMilConfig:
    classes: tuple[str, ...] = DEFAULT_CLASSES
    watchlist: tuple[str, ...] = DEFAULT_WATCHLIST
    image_size: int = 518
    pool_k: int = 16
    smooth_kernel: int = 3
    grid_rc: tuple[int, int] = (3, 3)
    overlap: float = 0.20
    unfreeze_blocks: int = 4
    hidden_dim: int = 256
    dropout: float = 0.25
    backbone: str = "plantclef_dinov2_vitb14"
    mean: tuple[float, float, float] = IMAGENET_MEAN
    std: tuple[float, float, float] = IMAGENET_STD

    def to_dict(self) -> dict[str, Any]:
        raw = asdict(self)
        raw["classes"] = list(self.classes)
        raw["watchlist"] = list(self.watchlist)
        raw["grid_rc"] = list(self.grid_rc)
        raw["mean"] = list(self.mean)
        raw["std"] = list(self.std)
        return raw

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PatchMilConfig:
        grid = data["grid_rc"]
        mean_raw = data.get("mean", IMAGENET_MEAN)
        std_raw = data.get("std", IMAGENET_STD)
        return cls(
            classes=tuple(data["classes"]),
            watchlist=tuple(data["watchlist"]),
            image_size=int(data["image_size"]),
            pool_k=int(data["pool_k"]),
            smooth_kernel=int(data["smooth_kernel"]),
            grid_rc=(int(grid[0]), int(grid[1])),
            overlap=float(data["overlap"]),
            unfreeze_blocks=int(data["unfreeze_blocks"]),
            hidden_dim=int(data["hidden_dim"]),
            dropout=float(data["dropout"]),
            backbone=str(data.get("backbone", "plantclef_dinov2_vitb14")),
            mean=(float(mean_raw[0]), float(mean_raw[1]), float(mean_raw[2])),
            std=(float(std_raw[0]), float(std_raw[1]), float(std_raw[2])),
        )


@dataclass(frozen=True)
class CalibrationProfile:
    temperatures: list[float]
    high_precision_thresholds: dict[str, float]
    balanced_thresholds: dict[str, float]
    notes: str = "Post-hoc per-class temperature scaling fit on observer-disjoint validation split."
    shifts: list[float] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CalibrationProfile:
        raw_shifts = data.get("shifts")
        return cls(
            temperatures=[float(t) for t in data["temperatures"]],
            high_precision_thresholds={
                str(k): float(v) for k, v in data["high_precision_thresholds"].items()
            },
            balanced_thresholds={str(k): float(v) for k, v in data["balanced_thresholds"].items()},
            notes=str(data.get("notes", "")),
            shifts=[float(s) for s in raw_shifts] if raw_shifts is not None else None,
        )


class PrototypeResidualHead(nn.Module):
    """Spatial patch-token prototype + residual MLP with coherent Top-K LogSumExp MIL pooling."""

    def __init__(
        self,
        embed_dim: int,
        num_classes: int,
        *,
        hidden_dim: int = 256,
        dropout: float = 0.25,
        pool_k: int = 16,
        init_tau: float = 3.5,
        proto_weights: tuple[torch.Tensor, torch.Tensor] | None = None,
    ) -> None:
        super().__init__()
        self.pool_k = pool_k
        self.proto_proj = nn.Linear(embed_dim, num_classes)
        nn.init.normal_(self.proto_proj.weight, std=0.02)
        nn.init.constant_(self.proto_proj.bias, -2.5)
        if proto_weights is not None:
            w, b = proto_weights
            with torch.no_grad():
                self.proto_proj.weight.copy_(w)
                self.proto_proj.bias.copy_(b)
        self.res_mlp = nn.Sequential(
            nn.LayerNorm(embed_dim),
            nn.Linear(embed_dim, hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim, num_classes),
        )
        final_layer = cast(nn.Linear, self.res_mlp[-1])
        nn.init.zeros_(final_layer.weight)
        nn.init.zeros_(final_layer.bias)
        self.prior_scale = nn.Parameter(torch.full((num_classes,), 0.45))
        self.prior_bias = nn.Parameter(torch.full((num_classes,), -2.0))
        self.log_tau = nn.Parameter(torch.full((num_classes,), math.log(init_tau)))
        self.cls_weight = nn.Parameter(torch.full((num_classes,), -1.5))

    def score_tokens(self, tokens: torch.Tensor) -> torch.Tensor:
        scale = self.prior_scale.view(*([1] * (tokens.ndim - 1)), -1)
        bias = self.prior_bias.view(*([1] * (tokens.ndim - 1)), -1)
        return self.proto_proj(tokens) * scale + bias + self.res_mlp(tokens)

    def pool_patches(self, patch_logits: torch.Tensor) -> torch.Tensor:
        tau = self.log_tau.exp().clamp(0.5, 25.0).view(1, 1, -1)
        k = min(self.pool_k, patch_logits.shape[1])
        topk_vals, _ = torch.topk(patch_logits, k=k, dim=1)
        return (torch.logsumexp(topk_vals * tau, dim=1) - math.log(k)) / tau.squeeze(1)

    def forward(
        self, patches: torch.Tensor, cls_token: torch.Tensor | None = None
    ) -> tuple[torch.Tensor, torch.Tensor]:
        p_logits = self.score_tokens(patches)
        pooled = self.pool_patches(p_logits)
        if cls_token is None:
            return pooled, p_logits
        c_logits = self.score_tokens(cls_token)
        w = torch.sigmoid(self.cls_weight).view(1, -1)
        return (1.0 - w) * pooled + w * c_logits, p_logits


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _forward_block(blk: Any, tokens: torch.Tensor, rope: torch.Tensor | None) -> torch.Tensor:
    return blk(tokens) if rope is None else blk(tokens, rope=rope)


def _infer_grid_size(manifest: dict[str, Any], vit: nn.Module, cfg: PatchMilConfig) -> int:
    if manifest.get("grid_size") is not None:
        return int(manifest["grid_size"])
    vit_grid = getattr(vit, "grid", None)
    if vit_grid is not None:
        return int(vit_grid)
    ps = getattr(getattr(vit, "patch_embed", None), "patch_size", None)
    if ps is not None:
        step = int(ps[0] if isinstance(ps, (tuple, list)) else ps)
        return cfg.image_size // max(1, step)
    return cfg.image_size // (16 if cfg.backbone == "plantdino_vitl16" else 14)


class PatchMilDetector(nn.Module):
    """ViT backbone + PrototypeResidualHead with multiscale inference and checksummed I/O."""

    def __init__(
        self,
        vit: nn.Module,
        config: PatchMilConfig,
        *,
        calibration: CalibrationProfile | None = None,
        proto_weights: tuple[torch.Tensor, torch.Tensor] | None = None,
        embed_dim: int = 768,
        grid_size: int = 37,
    ) -> None:
        super().__init__()
        self.vit: Any = vit
        self.config = config
        self.calibration = calibration
        self.grid_size = grid_size
        self.num_prefix_tokens = int(self.vit.num_prefix_tokens)
        self._configure_trainable_blocks()
        self.head = PrototypeResidualHead(
            embed_dim=embed_dim,
            num_classes=len(config.classes),
            hidden_dim=config.hidden_dim,
            dropout=config.dropout,
            pool_k=config.pool_k,
            proto_weights=proto_weights,
        )

    def _configure_trainable_blocks(self) -> None:
        for param in self.vit.parameters():
            param.requires_grad = False
        blocks = list(self.vit.blocks)
        if self.config.unfreeze_blocks > 0:
            for blk in blocks[-self.config.unfreeze_blocks :]:
                for param in blk.parameters():
                    param.requires_grad = True
            for param in self.vit.norm.parameters():
                param.requires_grad = True

    def _embed_prefix(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor | None]:
        pos_out = self.vit._pos_embed(self.vit.patch_embed(x))
        if isinstance(pos_out, tuple):
            tokens, rope = pos_out
        else:
            tokens, rope = pos_out, None
        patch_drop = getattr(self.vit, "patch_drop", None)
        if patch_drop is not None:
            tokens = patch_drop(tokens)
        return self.vit.norm_pre(tokens), rope

    def forward(self, x: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
        blocks = list(self.vit.blocks)
        unfreeze = self.config.unfreeze_blocks
        if unfreeze <= 0 or not self.training:
            with torch.no_grad():
                tokens = self.vit.forward_features(x)
        else:
            split = max(0, len(blocks) - unfreeze)
            with torch.no_grad():
                t, rope = self._embed_prefix(x)
                for blk in blocks[:split]:
                    t = _forward_block(blk, t, rope)
            t = t.detach()
            if rope is not None:
                rope = rope.detach()
            for blk in blocks[split:]:
                t = _forward_block(blk, t, rope)
            tokens = self.vit.norm(t)
        return self.head(tokens[:, self.num_prefix_tokens :], tokens[:, 0])

    @torch.inference_mode()
    def predict_image(
        self,
        image: Image.Image,
        *,
        device: str = "cpu",
        multiscale: bool = True,
    ) -> dict[str, Any]:
        """Screen one image and return calibrated watchlist probabilities, peaks, and boxes."""
        self.eval()
        upright = ImageOps.exif_transpose(image).convert("RGB")
        w, h = upright.size
        grid_rc = self.config.grid_rc if multiscale else (1, 1)
        boxes = multiscale_boxes(w, h, grid_rc=grid_rc, overlap=self.config.overlap)
        tf = make_transform(self.config.image_size, mean=self.config.mean, std=self.config.std)
        views = [pad_to_square(upright.crop(bx)) for bx in boxes]
        batch = torch.stack([cast(torch.Tensor, tf(v)) for v in views]).to(
            device, non_blocking=True
        )
        use_bf16 = device.startswith("cuda") and torch.cuda.is_available()
        with torch.autocast("cuda", dtype=torch.bfloat16, enabled=use_bf16):
            view_logits, patch_logits = self(batch)
        vl = view_logits.float()
        pl = patch_logits.float()
        pooled = self.head.pool_patches(pl.reshape(1, -1, len(self.config.classes)))[0]
        fused = (0.5 * vl.max(dim=0).values + 0.5 * pooled).cpu().numpy()

        temps = (
            self.calibration.temperatures if self.calibration else [1.0] * len(self.config.classes)
        )
        shifts = self.calibration.shifts if self.calibration else None
        probs = apply_temperature(fused[None, :], temps, shifts=shifts)[0]
        pl_np = pl.cpu().numpy()

        watchlist_out = self._watchlist_findings(upright, boxes, probs, fused, pl_np)
        best = max(watchlist_out, key=lambda item: item["probability"])
        return {
            "width": w,
            "height": h,
            "best_species": best["species"],
            "best_probability": best["probability"],
            "best_peak_xy": best["peak_xy"],
            "best_box_px": best["box_px"],
            "watchlist": watchlist_out,
            "whole_heatmap": pl_np[0].reshape(self.grid_size, self.grid_size, -1),
        }

    def _watchlist_findings(
        self,
        upright: Image.Image,
        boxes: list[tuple[int, int, int, int]],
        probs: np.ndarray,
        logits: np.ndarray,
        pl_np: np.ndarray,
    ) -> list[dict[str, Any]]:
        w, h = upright.size
        findings: list[dict[str, Any]] = []
        for sp in self.config.watchlist:
            ci = self.config.classes.index(sp)
            best_view, best_val, best_grid = (
                0,
                -1e9,
                pl_np[0, :, ci].reshape(self.grid_size, self.grid_size),
            )
            for vi in range(len(boxes)):
                g = pl_np[vi, :, ci].reshape(self.grid_size, self.grid_size)
                sm = smooth_patch_grid(g, kernel_size=self.config.smooth_kernel)
                val = float(sm.max())
                if val > best_val:
                    best_view, best_val, best_grid = vi, val, g
            px, py = map_patch_peak_to_image(
                best_grid, boxes[best_view], (w, h), smooth_kernel=self.config.smooth_kernel
            )
            _, box_px = extract_peak_crop(upright, (px, py))
            findings.append(
                {
                    "species": sp,
                    "probability": round(float(probs[ci]), 5),
                    "raw_logit": round(float(logits[ci]), 5),
                    "peak_xy": [round(px, 4), round(py, 4)],
                    "box_px": list(box_px),
                }
            )
        return findings

    def save(
        self, directory: Path, *, extra_metadata: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        directory.mkdir(parents=True, exist_ok=True)
        weights_path = directory / "weights.pt"
        torch.save(self.state_dict(), weights_path)
        sha = _file_sha256(weights_path)
        manifest: dict[str, Any] = {
            "schema": 1,
            "model_kind": "prototype-residual-patch-mil-v2",
            "weights_file": "weights.pt",
            "weights_sha256": sha,
            "grid_size": self.grid_size,
            "config": self.config.to_dict(),
            "calibration": self.calibration.to_dict() if self.calibration else None,
            "metadata": extra_metadata or {},
        }
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        return manifest

    @classmethod
    def from_saved(
        cls,
        directory: Path,
        *,
        vit: nn.Module,
        device: str = "cpu",
    ) -> PatchMilDetector:
        manifest = json.loads((directory / "manifest.json").read_text())
        weights_path = directory / manifest["weights_file"]
        if _file_sha256(weights_path) != manifest["weights_sha256"]:
            raise ValueError("PatchMilDetector weights checksum mismatch")
        cfg = PatchMilConfig.from_dict(manifest["config"])
        cal = (
            CalibrationProfile.from_dict(manifest["calibration"])
            if manifest.get("calibration")
            else None
        )
        grid = _infer_grid_size(manifest, vit, cfg)
        embed_dim = int(getattr(vit, "embed_dim", 768))
        detector = cls(vit=vit, config=cfg, calibration=cal, embed_dim=embed_dim, grid_size=grid)
        state = torch.load(weights_path, map_location=device, weights_only=True)
        if isinstance(getattr(vit, "head", None), nn.Identity):
            state = {k: v for k, v in state.items() if not k.startswith("vit.head.")}
        detector.load_state_dict(state, strict=True)
        return detector.to(device).eval()
