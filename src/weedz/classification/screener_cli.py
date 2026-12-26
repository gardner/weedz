"""CLI command `uv run main.py screen-weeds` for local GPU/CPU NZ cascade screening."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import timm
import torch
import torch.nn as nn
from PIL import ImageFile

from weedz.classification.nz_screener import CascadeConfig, CascadeScreener, export_review_package
from weedz.classification.patch_mil import PatchMilConfig, PatchMilDetector
from weedz.classification.review_export import finding_export_rank_key
from weedz.classification.stage2_verifier import ContextVerifierHead, Siglip2VisionEncoder

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def build_backbone_for_config(cfg: PatchMilConfig) -> nn.Module:
    """Instantiate the matching timm ViT architecture for a saved PatchMilConfig."""
    if cfg.backbone == "plantdino_vitl16":
        vit: Any = timm.create_model(
            "vit_large_patch16_dinov3_qkvb",
            pretrained=False,
            num_classes=0,
            img_size=cfg.image_size,
            dynamic_img_size=True,
        )
        vit.grid = cfg.image_size // 16
        vit.embed_dim = 1024
        return vit
    vit = timm.create_model("vit_base_patch14_reg4_dinov2", pretrained=False, num_classes=0)
    vit.grid = cfg.image_size // 14
    vit.embed_dim = 768
    return vit


def _folder_inputs(source: Path) -> list[tuple[str, Path, dict[str, Any]]]:
    paths = sorted(p for p in source.rglob("*") if p.suffix.lower() in IMAGE_EXTS)
    rels = [p.relative_to(source) for p in paths]
    stems = [r.with_suffix("").as_posix() for r in rels]
    counts = Counter(stems)
    return [
        (
            r.as_posix() if counts[s] > 1 else s,
            p.resolve(),
            {"relative_path": r.as_posix()},
        )
        for p, r, s in zip(paths, rels, stems, strict=True)
    ]


def _default_manifest_id(image_path: str) -> str:
    raw = Path(image_path)
    if raw.is_absolute():
        return raw.stem
    cleaned = raw.with_suffix("").as_posix().lstrip("./")
    return cleaned or raw.stem


def _collect_inputs(source: Path, limit: int | None) -> list[tuple[str, Path, dict[str, Any]]]:
    if source.is_file() and source.suffix.lower() == ".json":
        rows = json.loads(source.read_text(encoding="utf-8"))
        base = source.parent
        items = [
            (
                str(r.get("sample_id") or _default_manifest_id(str(r["image_path"]))),
                (base / r["image_path"]).resolve(),
                {k: v for k, v in r.items() if k not in {"image_path", "sha256"}},
            )
            for r in rows
            if r.get("image_path")
        ]
    elif source.is_dir():
        items = _folder_inputs(source)
    else:
        items = [(source.stem, source.resolve(), {})]
    return items[:limit] if limit is not None else items


def _screen_inputs(
    screener: CascadeScreener,
    inputs: list[tuple[str, Path, dict[str, Any]]],
    *,
    force_deep: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    findings: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for sid, path, meta in inputs:
        try:
            findings.append(
                screener.screen_file(path, sample_id=sid, metadata=meta, force_deep=force_deep)
            )
        except (OSError, ValueError, SyntaxError) as exc:
            print(f"warning: skipping unreadable image {path}: {exc}", file=sys.stderr)
            skipped.append({"sample_id": sid, "image_path": str(path), "error": str(exc)})
    return findings, skipped


def _load_stage2(
    weights: Path | None, head_path: Path | None, device: str
) -> tuple[Siglip2VisionEncoder | None, ContextVerifierHead | None]:
    if not (weights and head_path):
        return None, None
    enc = Siglip2VisionEncoder(weights, device=device)
    head_state = torch.load(head_path, map_location=device, weights_only=True)
    head_classes = int(head_state["species_head.weight"].shape[0])
    head = ContextVerifierHead(embed_dim=1152, num_classes=head_classes, hidden_dim=512)
    head.load_state_dict(head_state)
    return enc, head


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="weedz screen-weeds",
        description="Screen NZ photos with calibrated Patch-MIL + optional SigLIP2 non-plant veto.",
    )
    parser.add_argument("--model-dir", type=Path, required=True, help="Saved PatchMilDetector dir")
    parser.add_argument("--input", type=Path, required=True, help="Image file, folder, or manifest")
    parser.add_argument("--output", type=Path, required=True, help="Output review package dir")
    parser.add_argument("--device", default="cuda:0" if torch.cuda.is_available() else "cpu")
    parser.add_argument("--triage-threshold", type=float, default=0.15)
    parser.add_argument("--deep", action="store_true", help="Run multiscale 3x3 on every image")
    parser.add_argument("--trailcam-bars", action="store_true", help="Mask trail-camera info bars")
    parser.add_argument(
        "--allow-truncated", action="store_true", help="Decode truncated JPEG/PNG image files"
    )
    parser.add_argument("--siglip-weights", type=Path, help="Optional cached SigLIP2 safetensors")
    parser.add_argument("--siglip-head", type=Path, help="Optional trained ContextVerifierHead .pt")
    parser.add_argument("--max-export", type=int, default=200)
    parser.add_argument("--limit", type=int, help="Optional cap on input images")
    args = parser.parse_args(argv)

    prev_truncated = ImageFile.LOAD_TRUNCATED_IMAGES
    if args.allow_truncated:
        ImageFile.LOAD_TRUNCATED_IMAGES = True
    try:
        manifest = json.loads((args.model_dir / "manifest.json").read_text(encoding="utf-8"))
        cfg = PatchMilConfig.from_dict(manifest["config"])
        vit = build_backbone_for_config(cfg)
        detector = PatchMilDetector.from_saved(args.model_dir, vit=vit, device=args.device)
        enc, head = _load_stage2(args.siglip_weights, args.siglip_head, args.device)

        screener = CascadeScreener(
            detector=detector,
            siglip_encoder=enc,
            siglip_head=head,
            config=CascadeConfig(
                triage_threshold=args.triage_threshold, mask_trailcam_bars=args.trailcam_bars
            ),
            device=args.device,
        )
        inputs = _collect_inputs(args.input, args.limit)
        findings, skipped = _screen_inputs(screener, inputs, force_deep=args.deep)
        receipt = export_review_package(
            findings,
            args.output,
            title="Weedz NZ Screening Review Batch",
            max_items=args.max_export,
        )
    finally:
        ImageFile.LOAD_TRUNCATED_IMAGES = prev_truncated

    all_findings = sorted(findings, key=finding_export_rank_key, reverse=True)
    all_findings_path = args.output / "all_findings.json"
    all_findings_path.write_text(json.dumps(all_findings, indent=2) + "\n")
    if skipped:
        (args.output / "unreadable.json").write_text(json.dumps(skipped, indent=2) + "\n")
    print(
        json.dumps(
            {
                "screened": len(findings),
                "skipped_unreadable": len(skipped),
                "all_findings_json": str(all_findings_path.resolve()),
                **receipt,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
