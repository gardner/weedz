"""TDD tests for token-free public weed labelling store, API routes, and queue seeding."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from weedz.discovery.api import create_app


def _make_png(path: Path, size: tuple[int, int] = (320, 240)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (44, 92, 61)).save(path, format="PNG")


def _seed_queue(root: Path, count: int = 3) -> None:
    qdir = root / "public-queue"
    items = []
    for idx in range(1, count + 1):
        img = qdir / "images" / f"p{idx}.png"
        _make_png(img, (400, 300))
        items.append(
            {
                "id": f"nz-photo-{idx}",
                "image_file": f"images/p{idx}.png",
                "width": 400,
                "height": 300,
                "source_label": "NZ Field Survey",
                "attribution": f"Photographer {idx}",
                "license": "CC BY 4.0",
                "source_url": None,
                "ai_hint_species": "Cytisus scoparius" if idx == 1 else None,
            }
        )
    (qdir / "manifest.json").write_text(json.dumps({"photos": items}), encoding="utf-8")


def test_public_session_and_queue_require_no_token(tmp_path: Path) -> None:
    _seed_queue(tmp_path, count=2)
    app = create_app(tmp_path, access="public")
    client = TestClient(app)

    sess = client.get("/session")
    assert sess.status_code == 200
    assert sess.json()["mode"] == "public"
    assert sess.json()["can_start_runs"] is False

    q = client.get("/public/queue", params={"contributor_id": "kiwi-101"})
    assert q.status_code == 200
    body = q.json()
    assert len(body["photos"]) == 2
    assert len(body["watchlist"]) == 15
    assert body["stats"]["total_photos"] == 2
    assert body["stats"]["total_labels"] == 0
    assert body["has_video"] is False

    img = client.get("/public/photos/nz-photo-1/image")
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"


def test_public_mode_blocks_specialist_routes(tmp_path: Path) -> None:
    _seed_queue(tmp_path, count=1)
    app = create_app(tmp_path, access="public")
    client = TestClient(app)

    assert client.get("/runs").status_code == 403
    assert client.post("/runs", json={}).status_code == 403
    assert client.get("/studies").status_code == 403


def test_public_label_submission_groups_by_contributor_and_prioritizes_unseen(
    tmp_path: Path,
) -> None:
    _seed_queue(tmp_path, count=3)
    app = create_app(tmp_path, access="public")
    client = TestClient(app)

    res = client.post(
        "/public/labels",
        json={
            "photo_id": "nz-photo-1",
            "contributor_id": "kiwi-42",
            "contributor_name": "Aroha",
            "verdict": "weed",
            "species": "Cytisus scoparius",
            "box": [20, 30, 180, 220],
            "note": "Green broom stems on bank",
        },
    )
    assert res.status_code == 201
    data = res.json()
    assert data["saved"] is True
    assert data["stats"]["total_labels"] == 1
    assert data["stats"]["your_labels"] == 1
    assert data["stats"]["contributors"] == 1

    # Queue for kiwi-42 should put unlabelled photos first and nz-photo-1 last
    q = client.get("/public/queue", params={"contributor_id": "kiwi-42"}).json()
    ordered_ids = [p["id"] for p in q["photos"]]
    assert ordered_ids[-1] == "nz-photo-1"
    assert q["photos"][-1]["already_labelled_by_you"] is True
    assert q["photos"][0]["already_labelled_by_you"] is False

    # Another contributor sees nz-photo-2/3 first (fewest total labels) and your_labels == 0
    q2 = client.get("/public/queue", params={"contributor_id": "tama-99"}).json()
    assert q2["stats"]["your_labels"] == 0
    assert q2["stats"]["total_labels"] == 1
    assert q2["photos"][0]["id"] in {"nz-photo-2", "nz-photo-3"}


@pytest.mark.parametrize(
    ("payload", "expected_status"),
    [
        (
            {
                "photo_id": "nz-photo-1",
                "contributor_id": "kiwi-42",
                "verdict": "weed",
                "species": "Cytisus scoparius",
                "box": [10, 10, 500, 200],  # x2 > width 400
            },
            422,
        ),
        (
            {
                "photo_id": "nz-photo-1",
                "contributor_id": "kiwi-42",
                "verdict": "no_weed",
                "species": "Cytisus scoparius",  # species only allowed for verdict='weed'
            },
            422,
        ),
        (
            {
                "photo_id": "missing-photo",
                "contributor_id": "kiwi-42",
                "verdict": "no_weed",
            },
            404,
        ),
        (
            {
                "photo_id": "nz-photo-1",
                "contributor_id": "bad id with spaces!",
                "verdict": "no_weed",
            },
            422,
        ),
        (
            {
                "photo_id": "nz-photo-1",
                "contributor_id": "kiwi-42",
                "verdict": "weed",
                "species": "other",
                "other_species": "   ",
            },
            422,
        ),
        (
            {
                "photo_id": "nz-photo-1",
                "contributor_id": "kiwi-42",
                "verdict": "weed",
                "species": "Cytisus scoparius",
                "other_species": "Not allowed with watchlist species",
            },
            422,
        ),
    ],
)
def test_public_label_validation_rejects_bad_inputs(
    tmp_path: Path, payload: dict[str, object], expected_status: int
) -> None:
    _seed_queue(tmp_path, count=1)
    client = TestClient(create_app(tmp_path, access="public"))
    res = client.post("/public/labels", json=payload)
    assert res.status_code == expected_status
    assert client.get("/public/queue", params={"contributor_id": "bad id!"}).status_code == 422


def test_public_video_endpoint_streams_when_present(tmp_path: Path) -> None:
    _seed_queue(tmp_path, count=1)
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / "explainer.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

    client = TestClient(create_app(tmp_path, access="public"))
    assert client.get("/public/queue").json()["has_video"] is True
    vid = client.get("/public/video")
    assert vid.status_code == 200
    assert vid.headers["content-type"] == "video/mp4"


def test_public_rate_limiter_blocks_burst_writes(tmp_path: Path) -> None:
    from weedz.discovery.public_labels import WriteRateLimiter

    limiter = WriteRateLimiter(max_requests=2, window_seconds=60.0)
    assert limiter.allow("1.2.3.4", now_ts=10.0) is True
    assert limiter.allow("1.2.3.4", now_ts=11.0) is True
    assert limiter.allow("1.2.3.4", now_ts=12.0) is False
    assert limiter.allow("1.2.3.4", now_ts=71.0) is True


def test_seed_public_queue_enforces_open_licences_and_strips_exif(tmp_path: Path) -> None:
    from weedz.discovery import public_queue_seed

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    good_jpg = src_dir / "good.jpg"
    bad_jpg = src_dir / "bad.jpg"
    img = Image.new("RGB", (200, 150), (30, 80, 45))
    exif = img.getexif()
    exif[271] = "SecretCameraMake"
    img.save(good_jpg, format="JPEG", exif=exif)
    img.save(bad_jpg, format="JPEG")

    manifest = src_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "class_key": "Cytisus scoparius",
                    "photo_license": "cc-by",
                    "observer": "alice",
                    "observation_id": 123,
                    "image_path": "good.jpg",
                },
                {
                    "class_key": "Cytisus scoparius",
                    "photo_license": "cc-by-nc",
                    "observer": "bob",
                    "observation_id": 456,
                    "image_path": "bad.jpg",
                },
            ]
        ),
        encoding="utf-8",
    )
    items = public_queue_seed.collect_inat_items(manifest, limit=10)
    assert len(items) == 1
    out_dir = tmp_path / "site-data"
    written = public_queue_seed.build_public_queue(items, out_dir)
    assert len(written) == 1
    exported = out_dir / "public-queue" / written[0]["image_file"]
    with Image.open(exported) as checked:
        assert len(checked.getexif()) == 0


def test_collect_inat_items_preserves_photo_attribution_with_observer_fallback(
    tmp_path: Path,
) -> None:
    from weedz.discovery import public_queue_seed

    src_dir = tmp_path / "src"
    src_dir.mkdir()
    for name in ("credited.jpg", "blank.jpg", "missing.jpg"):
        Image.new("RGB", (64, 48), (30, 80, 45)).save(src_dir / name, format="JPEG")

    manifest = src_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "class_key": "Cytisus scoparius",
                    "photo_license": "cc-by",
                    "observer": "uploader_alice",
                    "attribution": "  (c) Jane Photographer, some rights reserved (CC BY)  ",
                    "observation_id": 101,
                    "image_path": "credited.jpg",
                },
                {
                    "class_key": "Lupinus polyphyllus",
                    "photo_license": "cc-by",
                    "observer": "bob",
                    "attribution": "   ",
                    "observation_id": 102,
                    "image_path": "blank.jpg",
                },
                {
                    "class_key": "Clematis vitalba",
                    "photo_license": "cc0",
                    "observer": "carol",
                    "observation_id": 103,
                    "image_path": "missing.jpg",
                },
            ]
        ),
        encoding="utf-8",
    )

    items = public_queue_seed.collect_inat_items(manifest, limit=10)
    by_src = {Path(item["src"]).name: item["attribution"] for item in items}
    assert by_src == {
        "credited.jpg": "(c) Jane Photographer, some rights reserved (CC BY)",
        "blank.jpg": "Photo by bob via iNaturalist NZ",
        "missing.jpg": "Photo by carol via iNaturalist NZ",
    }
