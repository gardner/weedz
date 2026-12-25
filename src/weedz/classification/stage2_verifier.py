"""Stage-2 SigLIP 2 tight+context verifier and stationary camera multi-frame spatial consensus."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import numpy as np
import torch
import torch.nn as nn
from PIL import Image
from torchvision import transforms

from weedz.classification.patch_mil import map_patch_peak_to_image, pad_to_square

SIGLIP2_MEAN = (0.5, 0.5, 0.5)
SIGLIP2_STD = (0.5, 0.5, 0.5)
SIGLIP2_SIZE = 384


@dataclass(frozen=True)
class SiteConsensusConfig:
    quantile: float = 0.50
    smooth_kernel: int = 3
    heatmap_weight: float = 0.45


def make_siglip_transform(size: int = SIGLIP2_SIZE) -> transforms.Compose:
    resize = transforms.Resize((size, size), transforms.InterpolationMode.BICUBIC)
    return transforms.Compose(
        [resize, transforms.ToTensor(), transforms.Normalize(SIGLIP2_MEAN, SIGLIP2_STD)]
    )


def _crop_window(
    image: Image.Image, peak_xy: tuple[float, float], side: int
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    w, h = image.size
    clamped = min(w, h, max(32, side))
    px, py = peak_xy[0] * w, peak_xy[1] * h
    x1 = max(0, min(w - clamped, round(px - clamped / 2.0)))
    y1 = max(0, min(h - clamped, round(py - clamped / 2.0)))
    x2, y2 = min(w, x1 + clamped), min(h, y1 + clamped)
    return image.crop((x1, y1, x2, y2)), (x1, y1, x2, y2)


def extract_tight_and_context_crops(
    image: Image.Image,
    peak_xy: tuple[float, float],
    *,
    tight_fraction: float = 0.25,
    context_scale: float = 2.5,
    min_side: int = 160,
) -> tuple[Image.Image, Image.Image, tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Extract concentric native-resolution tight plant crop and wider scene context crop."""
    short = min(image.size)
    tight_side = max(min_side, round(short * tight_fraction))
    ctx_side = round(tight_side * context_scale)
    tight_img, tight_box = _crop_window(image, peak_xy, tight_side)
    ctx_img, ctx_box = _crop_window(image, peak_xy, ctx_side)
    return tight_img, ctx_img, tight_box, ctx_box


class ContextVerifierHead(nn.Module):
    """Fuses tight and wider-context embeddings to score species and reject non-plant textures."""

    def __init__(
        self,
        embed_dim: int = 1152,
        num_classes: int = 20,
        hidden_dim: int = 512,
        dropout: float = 0.3,
    ) -> None:
        super().__init__()
        in_dim = embed_dim * 3
        self.trunk = nn.Sequential(
            nn.LayerNorm(in_dim),
            nn.Linear(in_dim, hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Linear(hidden_dim, hidden_dim // 2),
            nn.GELU(),
            nn.Dropout(dropout),
        )
        self.species_head = nn.Linear(hidden_dim // 2, num_classes)
        self.nonplant_head = nn.Linear(hidden_dim // 2, 1)

    def forward(
        self, tight_emb: torch.Tensor, context_emb: torch.Tensor
    ) -> tuple[torch.Tensor, torch.Tensor]:
        fused = torch.cat([tight_emb, context_emb, tight_emb - context_emb], dim=-1)
        hidden = self.trunk(fused)
        return self.species_head(hidden), self.nonplant_head(hidden).squeeze(-1)


def fuse_stage1_and_stage2(
    stage1_logits: np.ndarray,
    stage2_logits: np.ndarray,
    nonplant_prob: np.ndarray,
    *,
    s2_weight: float = 0.45,
    nonplant_penalty: float = 3.5,
) -> np.ndarray:
    """Combine Stage-1 Patch-MIL logits with Stage-2 SigLIP2 logits and non-plant suppression."""
    s1 = np.asarray(stage1_logits, dtype=np.float32)
    s2 = np.asarray(stage2_logits, dtype=np.float32)
    np_p = np.asarray(nonplant_prob, dtype=np.float32).reshape(-1, 1)
    # Only penalize clearly non-plant crops (above 0.5 non-plant probability) smoothly
    penalty = nonplant_penalty * np.maximum(0.0, np_p - 0.35) / 0.65
    return (1.0 - s2_weight) * s1 + s2_weight * s2 - penalty


def aggregate_site_consensus(
    heatmaps: np.ndarray,
    frame_logits: np.ndarray,
    image_size: tuple[int, int],
    *,
    config: SiteConsensusConfig | None = None,
) -> dict[str, Any]:
    """Aggregate spatial heatmaps across stationary camera frames via pixelwise quantile consensus.

    Transient false alarms (flying birds, passing animals, glare in 1-2 frames) vanish under
    pixelwise median/quantile consensus, while stationary weeds persist at fixed (x, y).
    """
    cfg = config or SiteConsensusConfig()
    hm = np.asarray(heatmaps, dtype=np.float32)  # [F, H, W, C]
    fl = np.asarray(frame_logits, dtype=np.float32)  # [F, C]
    if hm.ndim != 4 or fl.ndim != 2 or hm.shape[0] != fl.shape[0]:
        raise ValueError("Expected heatmaps [F, H, W, C] and frame_logits [F, C]")
    consensus_map = np.quantile(hm, cfg.quantile, axis=0)  # [H, W, C]
    frame_consensus = np.quantile(fl, cfg.quantile, axis=0)  # [C]
    map_peaks = consensus_map.max(axis=(0, 1))  # [C]
    consensus_logits = (1.0 - cfg.heatmap_weight) * frame_consensus + cfg.heatmap_weight * map_peaks
    best_idx = int(np.argmax(consensus_logits))
    px, py = map_patch_peak_to_image(
        consensus_map[:, :, best_idx],
        (0, 0, image_size[0], image_size[1]),
        image_size,
        smooth_kernel=cfg.smooth_kernel,
    )
    return {
        "consensus_logits": consensus_logits.astype(np.float32),
        "consensus_heatmap": consensus_map.astype(np.float32),
        "best_index": best_idx,
        "best_peak_xy": (px, py),
        "frame_count": int(hm.shape[0]),
    }


def _remap_hf_siglip2_vision(hf: dict[str, torch.Tensor]) -> dict[str, torch.Tensor]:
    """Map HuggingFace google/siglip2-so400m-patch14-384 vision weights to timm layout."""
    mapped: dict[str, torch.Tensor] = {
        "pos_embed": hf["vision_model.embeddings.position_embedding.weight"].unsqueeze(0),
        "patch_embed.proj.weight": hf["vision_model.embeddings.patch_embedding.weight"],
        "patch_embed.proj.bias": hf["vision_model.embeddings.patch_embedding.bias"],
        "norm.weight": hf["vision_model.post_layernorm.weight"],
        "norm.bias": hf["vision_model.post_layernorm.bias"],
    }
    for i in range(27):
        p = f"vision_model.encoder.layers.{i}"
        mapped[f"blocks.{i}.norm1.weight"] = hf[f"{p}.layer_norm1.weight"]
        mapped[f"blocks.{i}.norm1.bias"] = hf[f"{p}.layer_norm1.bias"]
        mapped[f"blocks.{i}.norm2.weight"] = hf[f"{p}.layer_norm2.weight"]
        mapped[f"blocks.{i}.norm2.bias"] = hf[f"{p}.layer_norm2.bias"]
        qkv_w = [hf[f"{p}.self_attn.{k}_proj.weight"] for k in ("q", "k", "v")]
        qkv_b = [hf[f"{p}.self_attn.{k}_proj.bias"] for k in ("q", "k", "v")]
        mapped[f"blocks.{i}.attn.qkv.weight"] = torch.cat(qkv_w, dim=0)
        mapped[f"blocks.{i}.attn.qkv.bias"] = torch.cat(qkv_b, dim=0)
        mapped[f"blocks.{i}.attn.proj.weight"] = hf[f"{p}.self_attn.out_proj.weight"]
        mapped[f"blocks.{i}.attn.proj.bias"] = hf[f"{p}.self_attn.out_proj.bias"]
        for fc in ("fc1", "fc2"):
            mapped[f"blocks.{i}.mlp.{fc}.weight"] = hf[f"{p}.mlp.{fc}.weight"]
            mapped[f"blocks.{i}.mlp.{fc}.bias"] = hf[f"{p}.mlp.{fc}.bias"]
    mapped["attn_pool.latent"] = hf["vision_model.head.probe"]
    mapped["attn_pool.q.weight"] = hf["vision_model.head.attention.in_proj_weight"][:1152]
    mapped["attn_pool.q.bias"] = hf["vision_model.head.attention.in_proj_bias"][:1152]
    mapped["attn_pool.kv.weight"] = hf["vision_model.head.attention.in_proj_weight"][1152:]
    mapped["attn_pool.kv.bias"] = hf["vision_model.head.attention.in_proj_bias"][1152:]
    mapped["attn_pool.proj.weight"] = hf["vision_model.head.attention.out_proj.weight"]
    mapped["attn_pool.proj.bias"] = hf["vision_model.head.attention.out_proj.bias"]
    mapped["attn_pool.norm.weight"] = hf["vision_model.head.layernorm.weight"]
    mapped["attn_pool.norm.bias"] = hf["vision_model.head.layernorm.bias"]
    for fc in ("fc1", "fc2"):
        mapped[f"attn_pool.mlp.{fc}.weight"] = hf[f"vision_model.head.mlp.{fc}.weight"]
        mapped[f"attn_pool.mlp.{fc}.bias"] = hf[f"vision_model.head.mlp.{fc}.bias"]
    return mapped


class Siglip2VisionEncoder:
    """Loads cached google/siglip2-so400m-patch14-384 vision tower via timm with strict=True."""

    def __init__(self, safetensors_path: Path, device: str = "cuda:0") -> None:
        import timm
        from safetensors.torch import load_file

        self.device = device
        model = timm.create_model("vit_so400m_patch14_siglip_384", pretrained=False, num_classes=0)
        mapped = _remap_hf_siglip2_vision(load_file(safetensors_path))
        model.load_state_dict(mapped, strict=True)
        self.model: Any = model.to(device).eval()
        self.tf = make_siglip_transform(SIGLIP2_SIZE)

    @torch.inference_mode()
    def encode(self, images: list[Image.Image], batch_size: int = 32) -> np.ndarray:
        if not images:
            return np.empty((0, 1152), dtype=np.float32)
        use_bf16 = self.device.startswith("cuda") and torch.cuda.is_available()
        out = []
        for i in range(0, len(images), batch_size):
            views = [pad_to_square(im) for im in images[i : i + batch_size]]
            batch = torch.stack([cast(torch.Tensor, self.tf(v)) for v in views]).to(
                self.device, non_blocking=True
            )
            with torch.autocast("cuda", dtype=torch.bfloat16, enabled=use_bf16):
                feats = self.model(batch)
            feats = torch.nn.functional.normalize(feats.float(), dim=-1)
            out.append(feats.cpu().numpy())
        return np.concatenate(out, axis=0)
