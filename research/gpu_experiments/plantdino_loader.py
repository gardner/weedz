"""Load PlantNet/plantdino-vitl-290m (ViT-L/16 DINOv3, 289M plant images) into timm."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast

import numpy as np
import timm
import torch
import torch.nn as nn
import torch.nn.functional as F
from huggingface_hub import hf_hub_download
from safetensors.torch import load_file
from sklearn.metrics import average_precision_score
from torch.utils.data import DataLoader, Dataset

from research.gpu_experiments.v6_common import load_rgb
from weedz.classification.patch_geometry import (
    PLANTDINO_MEAN,
    PLANTDINO_STD,
    make_transform,
    pad_to_square,
)

PLANTDINO_REPO = "PlantNet/plantdino-vitl-290m"


def convert_hf_dinov3_to_timm(hf_state: dict[str, torch.Tensor], depth: int = 24) -> dict[str, Any]:
    """Map HuggingFace DINOv3ViTModel state_dict 1-to-1 into timm vit_large_patch16_dinov3_qkvb."""
    out: dict[str, torch.Tensor] = {
        "cls_token": hf_state["embeddings.cls_token"],
        "reg_token": hf_state["embeddings.register_tokens"],
        "patch_embed.proj.weight": hf_state["embeddings.patch_embeddings.weight"],
        "patch_embed.proj.bias": hf_state["embeddings.patch_embeddings.bias"],
        "norm.weight": hf_state["norm.weight"],
        "norm.bias": hf_state["norm.bias"],
    }
    for i in range(depth):
        src = f"layer.{i}"
        dst = f"blocks.{i}"
        out[f"{dst}.gamma_1"] = hf_state[f"{src}.layer_scale1.lambda1"]
        out[f"{dst}.gamma_2"] = hf_state[f"{src}.layer_scale2.lambda1"]
        out[f"{dst}.norm1.weight"] = hf_state[f"{src}.norm1.weight"]
        out[f"{dst}.norm1.bias"] = hf_state[f"{src}.norm1.bias"]
        out[f"{dst}.norm2.weight"] = hf_state[f"{src}.norm2.weight"]
        out[f"{dst}.norm2.bias"] = hf_state[f"{src}.norm2.bias"]
        qw = hf_state[f"{src}.attention.q_proj.weight"]
        kw = hf_state[f"{src}.attention.k_proj.weight"]
        vw = hf_state[f"{src}.attention.v_proj.weight"]
        out[f"{dst}.attn.qkv.weight"] = torch.cat([qw, kw, vw], dim=0)
        out[f"{dst}.attn.q_bias"] = hf_state[f"{src}.attention.q_proj.bias"]
        out[f"{dst}.attn.v_bias"] = hf_state[f"{src}.attention.v_proj.bias"]
        out[f"{dst}.attn.proj.weight"] = hf_state[f"{src}.attention.o_proj.weight"]
        out[f"{dst}.attn.proj.bias"] = hf_state[f"{src}.attention.o_proj.bias"]
        out[f"{dst}.mlp.fc1.weight"] = hf_state[f"{src}.mlp.up_proj.weight"]
        out[f"{dst}.mlp.fc1.bias"] = hf_state[f"{src}.mlp.up_proj.bias"]
        out[f"{dst}.mlp.fc2.weight"] = hf_state[f"{src}.mlp.down_proj.weight"]
        out[f"{dst}.mlp.fc2.bias"] = hf_state[f"{src}.mlp.down_proj.bias"]
    return out


def build_plantdino_vitl16(
    *,
    image_size: int = 512,
    weights_path: Path | None = None,
    pretrained: bool = True,
) -> nn.Module:
    """Instantiate timm vit_large_patch16_dinov3_qkvb and load PlantDINO-290M weights."""
    if image_size % 16 != 0:
        raise ValueError(
            f"Pl@ntDINO patch_size=16 requires image_size divisible by 16, got {image_size}"
        )
    vit: Any = timm.create_model(
        "vit_large_patch16_dinov3_qkvb",
        pretrained=False,
        num_classes=0,
        img_size=image_size,
        dynamic_img_size=True,
    )
    vit.grid = image_size // 16
    vit.embed_dim = 1024
    if pretrained:
        ckpt = (
            Path(weights_path)
            if weights_path is not None
            else Path(hf_hub_download(repo_id=PLANTDINO_REPO, filename="model.safetensors"))
        )
        hf_state = load_file(str(ckpt))
        mapped = convert_hf_dinov3_to_timm(hf_state, depth=24)
        vit.load_state_dict(mapped, strict=True)
    return vit


class _PathDS(Dataset[torch.Tensor]):
    def __init__(self, paths: list[Path], image_size: int = 512) -> None:
        self.paths = paths
        self.tf = make_transform(image_size, mean=PLANTDINO_MEAN, std=PLANTDINO_STD)

    def __len__(self) -> int:
        return len(self.paths)

    def __getitem__(self, idx: int) -> torch.Tensor:
        return cast(torch.Tensor, self.tf(pad_to_square(load_rgb(self.paths[idx]))))


def _run_self_test(device: str, image_size: int = 512) -> None:
    print(f"Downloading & loading {PLANTDINO_REPO} at {image_size}x{image_size} on {device}...")
    vit: Any = build_plantdino_vitl16(image_size=image_size, pretrained=True).to(device).eval()
    v2_dir = Path("data/gpu-experiments/nz_inat_v2")
    rows = json.loads((v2_dir / "manifest.json").read_text())
    bot_train = [r for r in rows if r["split"] == "train" and r["role"] != "background_wildlife"]
    bot_test = [r for r in rows if r["split"] == "test" and r["role"] != "background_wildlife"]
    classes = sorted({r["class_key"] for r in bot_train})
    cls_to_i = {c: i for i, c in enumerate(classes)}

    @torch.inference_mode()
    def encode_cls(sub: list[dict[str, Any]]) -> np.ndarray:
        dl = DataLoader(
            _PathDS([v2_dir / r["image_path"] for r in sub], image_size=image_size),
            batch_size=24,
            shuffle=False,
            num_workers=6,
            pin_memory=True,
        )
        embs = []
        for xb in dl:
            with torch.autocast("cuda", dtype=torch.bfloat16):
                toks = vit.forward_features(xb.to(device, non_blocking=True))
            cls_emb = F.normalize(toks[:, 0].float(), dim=-1)
            embs.append(cls_emb.cpu().numpy())
        return np.concatenate(embs, axis=0)

    tr_emb = encode_cls(bot_train)
    tr_lbl = np.array([cls_to_i[r["class_key"]] for r in bot_train])
    te_emb = encode_cls(bot_test)
    te_lbl = np.array([cls_to_i[r["class_key"]] for r in bot_test])

    # SimpleShot nearest-centroid zero-training test on 20 NZ botanical classes!
    centroids = np.zeros((len(classes), tr_emb.shape[1]), dtype=np.float32)
    for ci in range(len(classes)):
        m = tr_emb[tr_lbl == ci].mean(axis=0)
        centroids[ci] = m / max(float(np.linalg.norm(m)), 1e-8)
    scores = te_emb @ centroids.T
    top1 = float((scores.argmax(axis=1) == te_lbl).mean())
    aps = [
        float(average_precision_score((te_lbl == ci).astype(np.int32), scores[:, ci]))
        for ci in range(len(classes))
    ]
    print(
        json.dumps(
            {
                "backbone": PLANTDINO_REPO,
                "image_size": image_size,
                "patch_grid": f"{image_size // 16}x{image_size // 16}",
                "zero_train_centroid_20cls_top1": round(top1, 4),
                "zero_train_centroid_20cls_macro_mAP": round(float(np.mean(aps)), 4),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--image-size", type=int, default=512)
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        _run_self_test(args.device, args.image_size)
