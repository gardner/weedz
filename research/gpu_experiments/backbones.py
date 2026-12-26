"""GPU vision backbones (PlantCLEF2024 DINOv2, BioCLIP 2, DINOv2-reg4) with spatial patch output."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import open_clip
import timm
import torch
import torch.nn.functional as F
from huggingface_hub import snapshot_download
from PIL import Image
from safetensors.torch import load_file
from timm.data.config import resolve_model_data_config
from timm.data.transforms_factory import create_transform
from torchvision import transforms

PLANTCLEF_WEIGHTS = Path("/home/gardner/.cache/weedz-plantclef/plantclef2024.safetensors")
PLANTCLEF_LABELS = Path("/home/gardner/.cache/weedz-plantclef/species_id_mapping.txt")
BIOCLIP2_REPO = "imageomics/bioclip-2"
BIOCLIP2_REV = "2957b322090f9cb17ae72c71981c7218a28d81e0"

IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)


def make_resize_transform(size: int) -> transforms.Compose:
    """Build a full-frame square resize transform without center-cropping out frame edges."""
    return transforms.Compose(
        [
            transforms.Resize((size, size), interpolation=transforms.InterpolationMode.BICUBIC),
            transforms.ToTensor(),
            transforms.Normalize(mean=IMAGENET_MEAN, std=IMAGENET_STD),
        ]
    )


def pad_square(image: Image.Image, fill: tuple[int, int, int] = (124, 116, 104)) -> Image.Image:
    w, h = image.size
    if w == h:
        return image
    side = max(w, h)
    out = Image.new("RGB", (side, side), fill)
    out.paste(image, ((side - w) // 2, (side - h) // 2))
    return out


class PlantClefBackbone:
    """Pinned PlantCLEF2024 DINOv2 ViT-B/14 reg4 (518x518 -> 37x37 spatial patches + 7806 head)."""

    def __init__(self, device: str = "cuda:0") -> None:
        self.device = device
        self.labels = tuple(PLANTCLEF_LABELS.read_text(encoding="utf-8").splitlines())
        self.label_to_idx = {name: i for i, name in enumerate(self.labels)}
        model = timm.create_model(
            "vit_base_patch14_reg4_dinov2", pretrained=False, num_classes=len(self.labels)
        )
        model.load_state_dict(load_file(PLANTCLEF_WEIGHTS), strict=True)
        self.model: Any = model.to(device).eval()
        cfg = resolve_model_data_config(self.model)
        self.official_transform: Any = create_transform(**cfg, is_training=False)
        self.dense_transform: Any = make_resize_transform(518)
        self.embed_dim = 768
        self.grid_size = 37

    def taxon_indices(self, names: list[str]) -> list[int]:
        """Match PlantCLEF species labels by exact binomial prefix (ignoring author citations)."""
        matched: list[int] = []
        for idx, label in enumerate(self.labels):
            norm_lbl = label.replace("×", "x")
            for name in names:
                norm_n = name.replace("×", "x")
                if norm_lbl == norm_n or norm_lbl.startswith(norm_n + " "):
                    matched.append(idx)
                    break
        if not matched:
            raise ValueError(f"No PlantCLEF taxonomy match found for {names}")
        return matched

    @torch.inference_mode()
    def predict_softmax(
        self, images: list[Image.Image], batch_size: int = 32, *, use_official: bool = True
    ) -> np.ndarray:
        tf = self.official_transform if use_official else self.dense_transform
        out = []
        for i in range(0, len(images), batch_size):
            batch = torch.stack([tf(im.convert("RGB")) for im in images[i : i + batch_size]]).to(
                self.device, non_blocking=True
            )
            with torch.autocast("cuda", dtype=torch.bfloat16):
                logits = self.model(batch)
            probs = F.softmax(logits.float(), dim=-1).cpu().numpy()
            out.append(probs)
        return np.concatenate(out, axis=0) if out else np.empty((0, len(self.labels)), np.float32)

    @torch.inference_mode()
    def extract_cls_and_patches(
        self, images: list[Image.Image], batch_size: int = 24, *, pad_to_square: bool = True
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return (cls_embeddings [N, 768], patch_tokens [N, 1369, 768]) in float16."""
        cls_list, patch_list = [], []
        n_prefix = int(self.model.num_prefix_tokens)
        for i in range(0, len(images), batch_size):
            views = [
                pad_square(im.convert("RGB")) if pad_to_square else im.convert("RGB")
                for im in images[i : i + batch_size]
            ]
            batch = torch.stack([self.dense_transform(v) for v in views]).to(
                self.device, non_blocking=True
            )
            with torch.autocast("cuda", dtype=torch.bfloat16):
                tokens = self.model.forward_features(batch)
            cls_list.append(tokens[:, 0].float().cpu().numpy())
            patch_list.append(tokens[:, n_prefix:].half().cpu().numpy())
        cls_arr = np.concatenate(cls_list, axis=0)
        patch_arr = np.concatenate(patch_list, axis=0)
        return cls_arr, patch_arr


class BioClip2Backbone:
    """Pinned BioCLIP 2 ViT-L/14 on GPU for zero-shot replay and image/text feature extraction."""

    def __init__(self, device: str = "cuda:0") -> None:
        self.device = device
        snap = Path(
            snapshot_download(
                BIOCLIP2_REPO,
                revision=BIOCLIP2_REV,
                allow_patterns=["open_clip_config.json", "open_clip_model.safetensors"],
                local_files_only=True,
            )
        )
        model, _, transform = open_clip.create_model_and_transforms(f"local-dir:{snap}")
        self.model: Any = model.to(device).eval()
        self.transform: Any = transform
        self.tokenizer: Any = open_clip.get_tokenizer("ViT-L-14")
        self.embed_dim = 768

    @torch.inference_mode()
    def encode_texts(self, prompts: list[str]) -> np.ndarray:
        tokens = self.tokenizer(prompts).to(self.device)
        with torch.autocast("cuda", dtype=torch.bfloat16):
            feats = self.model.encode_text(tokens, normalize=True)
        return feats.float().cpu().numpy()

    @torch.inference_mode()
    def encode_images(
        self, images: list[Image.Image], batch_size: int = 64, *, pad_to_square: bool = True
    ) -> np.ndarray:
        out = []
        for i in range(0, len(images), batch_size):
            views = [
                pad_square(im.convert("RGB")) if pad_to_square else im.convert("RGB")
                for im in images[i : i + batch_size]
            ]
            batch = torch.stack([self.transform(v) for v in views]).to(
                self.device, non_blocking=True
            )
            with torch.autocast("cuda", dtype=torch.bfloat16):
                feats = self.model.encode_image(batch, normalize=True)
            out.append(feats.float().cpu().numpy())
        return np.concatenate(out, axis=0) if out else np.empty((0, self.embed_dim), np.float32)


def grid_crops(
    image: Image.Image, rows: int, cols: int, overlap: float = 0.0
) -> list[tuple[tuple[int, int, int, int], Image.Image]]:
    """Slice an image into rows x cols crops with optional fractional overlap."""
    w, h = image.size
    step_x = w / (cols - overlap * (cols - 1)) if cols > 1 else float(w)
    step_y = h / (rows - overlap * (rows - 1)) if rows > 1 else float(h)
    stride_x = step_x * (1.0 - overlap)
    stride_y = step_y * (1.0 - overlap)
    crops = []
    for r in range(rows):
        for c in range(cols):
            x1 = max(0, min(w - 1, round(c * stride_x)))
            y1 = max(0, min(h - 1, round(r * stride_y)))
            x2 = min(w, max(x1 + 1, round(x1 + step_x)))
            y2 = min(h, max(y1 + 1, round(y1 + step_y)))
            crops.append(((x1, y1, x2, y2), image.crop((x1, y1, x2, y2))))
    return crops
