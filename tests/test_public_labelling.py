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


def test_public_store_handles_concurrent_cold_start_and_db_recreate(tmp_path: Path) -> None:
    import threading

    from weedz.discovery.public_labels import PublicLabelStore

    _seed_queue(tmp_path, count=2)
    store = PublicLabelStore(tmp_path)
    barrier = threading.Barrier(12)
    errors: list[Exception] = []

    def worker() -> None:
        try:
            barrier.wait()
            store.stats()
        except Exception as exc:  # pragma: no cover - regression assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []

    # Removing the SQLite file while the store lives must cleanly re-create schema.
    store.db_path.unlink()
    assert store.stats()["total_labels"] == 0


def test_public_queue_preserves_interleaved_manifest_order(tmp_path: Path) -> None:
    from weedz.discovery.public_labels import PublicLabelStore

    qdir = tmp_path / "public-queue"
    (qdir / "images").mkdir(parents=True)
    order = ["nz-inat-aaa", "nz-doc-bbb", "road-ccc", "nz-inat-ddd", "nz-doc-eee"]
    photos = []
    for pid in order:
        Image.new("RGB", (80, 60), (40, 90, 50)).save(qdir / "images" / f"{pid}.jpg")
        photos.append(
            {
                "id": pid,
                "image_file": f"images/{pid}.jpg",
                "width": 80,
                "height": 60,
                "source_label": "Mixed",
                "attribution": "Test",
                "license": "CC BY 4.0",
            }
        )
    (qdir / "manifest.json").write_text(json.dumps({"photos": photos}), encoding="utf-8")

    ids = [str(p["id"]) for p in PublicLabelStore(tmp_path).photos()]
    assert ids == order


def test_public_rate_limiter_is_thread_safe_and_strictly_bounded() -> None:
    import threading

    from weedz.discovery.public_labels import WriteRateLimiter

    limiter = WriteRateLimiter(max_requests=5, window_seconds=60.0, max_keys=16)
    errors: list[Exception] = []

    def worker(offset: int) -> None:
        try:
            for i in range(60):
                limiter.allow(f"ip-{offset}-{i}", now_ts=100.0)
        except Exception as exc:  # pragma: no cover - regression assertion
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert len(limiter._hits) <= 16


def test_public_mode_blocks_all_http_methods_on_specialist_routes(tmp_path: Path) -> None:
    _seed_queue(tmp_path, count=1)
    client = TestClient(create_app(tmp_path, access="public"))
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
        for route in ("/runs", "/runs/demo", "/studies", "/studies/terms"):
            res = client.request(method, route)
            assert res.status_code == 403, f"{method} {route} returned {res.status_code}"

    missing = client.post(
        "/public/labels",
        json={"photo_id": "missing", "contributor_id": "kiwi-1234", "verdict": "no_weed"},
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Photo not found"


def test_seeder_spdx_licences_lila_edge_cases_and_atomic_rollback(tmp_path: Path) -> None:
    import subprocess
    import sys

    from weedz.discovery import public_queue_seed

    src = tmp_path / "src"
    src.mkdir()
    for idx, name in enumerate(("a.jpg", "b.jpg", "c.jpg", "d.jpg")):
        Image.new("RGB", (100, 80), (50 + idx * 30, 100, 60)).save(src / name, format="JPEG")
    corrupt = src / "corrupt.jpg"
    corrupt.write_bytes(b"not-a-valid-jpeg")

    inat_manifest = src / "inat.json"
    inat_manifest.write_text(
        json.dumps(
            [
                {
                    "class_key": "Cytisus scoparius",
                    "photo_license": "cc-by-4.0",
                    "observer": "alice",
                    "image_path": "a.jpg",
                },
                {
                    "class_key": "Ulex europaeus",
                    "photo_license": "cc0-1.0",
                    "observer": "bob",
                    "image_path": "b.jpg",
                },
                {
                    "class_key": "Clematis vitalba",
                    "photo_license": "cdla-permissive-1.0",
                    "observer": "carol",
                    "image_path": "c.jpg",
                },
            ]
        ),
        encoding="utf-8",
    )
    inat_items = public_queue_seed.collect_inat_items(inat_manifest, limit=10)
    assert len(inat_items) == 3

    lila_manifest = src / "lila.json"
    lila_manifest.write_text(
        json.dumps(
            [
                {"image_path": "a.jpg"},  # omitted is_color & location -> allowed
                {"image_path": "b.jpg"},  # second omitted location -> must not be dropped
                {"image_path": "c.jpg", "license": "cc-by-nc"},  # non-open -> skipped
                {"image_path": "d.jpg", "is_color": False},  # monochrome -> skipped
            ]
        ),
        encoding="utf-8",
    )
    lila_items = public_queue_seed.collect_lila_items(lila_manifest, limit=10)
    assert len(lila_items) == 2

    out = tmp_path / "site-data"
    written = public_queue_seed.build_public_queue(inat_items, out)
    assert len(written) == 3
    before_images = sorted(p.name for p in (out / "public-queue" / "images").glob("*.jpg"))
    before_manifest = (out / "public-queue" / "manifest.json").read_text(encoding="utf-8")

    # Failed build (corrupt second image) leaves live directory untouched.
    bad_items = [
        {**inat_items[0], "prefix": "should-not-leak", "src": src / "d.jpg"},
        {**inat_items[1], "src": corrupt},
    ]
    with pytest.raises(OSError):
        public_queue_seed.build_public_queue(bad_items, out)
    after_images = sorted(p.name for p in (out / "public-queue" / "images").glob("*.jpg"))
    assert after_images == before_images
    assert (out / "public-queue" / "manifest.json").read_text(encoding="utf-8") == before_manifest

    # CLI refuses missing input paths and never wipes the existing manifest.
    cli = subprocess.run(
        [
            sys.executable,
            "scripts/seed_public_queue.py",
            "--output",
            str(out),
            "--inat-manifest",
            str(tmp_path / "missing.json"),
        ],
        capture_output=True,
        text=True,
    )
    assert cli.returncode != 0
    assert (out / "public-queue" / "manifest.json").read_text(encoding="utf-8") == before_manifest


def test_seeder_commits_manifest_before_pruning_and_enforces_lila_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from weedz.discovery import public_queue_seed
    from weedz.discovery.public_labels import PublicLabelStore

    src = tmp_path / "src"
    src.mkdir()
    for idx, name in enumerate(("old.jpg", "new.jpg")):
        Image.new("RGB", (90, 70), (20 + idx * 80, 90, 40)).save(src / name, format="JPEG")

    out = tmp_path / "site-data"
    old_item = {
        "src": src / "old.jpg",
        "source_label": "NZ Field",
        "attribution": "Old",
        "license": "CC BY 4.0",
        "prefix": "nz-inat",
    }
    new_item = {
        "src": src / "new.jpg",
        "source_label": "NZ Field",
        "attribution": "New",
        "license": "CC BY 4.0",
        "prefix": "nz-inat",
    }
    [old_written] = public_queue_seed.build_public_queue([old_item], out)
    store = PublicLabelStore(out)
    assert store.image_path(str(old_written["id"])) is not None

    # Failing manifest write must NOT delete images still referenced by the live manifest.
    def _boom(_dst: Path, _content: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(public_queue_seed, "_atomic_write_text", _boom)
    with pytest.raises(OSError, match="disk full"):
        public_queue_seed.build_public_queue([new_item], out)
    assert store.image_path(str(old_written["id"])) is not None

    # LILA limit=0 returns empty; conflicting licences rejected; explicit attribution preserved.
    lila_manifest = src / "lila.json"
    lila_manifest.write_text(
        json.dumps(
            [
                {"image_path": "old.jpg", "license": "cc0", "photo_license": "cc-by-nc"},
                {"image_path": "new.jpg", "attribution": "Custom DOC Photographer"},
            ]
        ),
        encoding="utf-8",
    )
    assert public_queue_seed.collect_lila_items(lila_manifest, limit=0) == []
    lila_items = public_queue_seed.collect_lila_items(lila_manifest, limit=5)
    assert len(lila_items) == 1
    assert lila_items[0]["attribution"] == "Custom DOC Photographer"


def test_idempotent_submission_fail_closed_limiter_and_local_mode_isolation(
    tmp_path: Path,
) -> None:
    from weedz.discovery.public_labels import WriteRateLimiter

    # Limiter fails closed when saturated instead of evicting an active rate-limited IP.
    limiter = WriteRateLimiter(max_requests=2, window_seconds=60.0, max_keys=2)
    assert limiter.allow("A", now_ts=10.0) is True
    assert limiter.allow("A", now_ts=11.0) is True
    assert limiter.allow("A", now_ts=12.0) is False
    assert limiter.allow("B", now_ts=12.0) is True
    assert limiter.allow("C", now_ts=12.0) is False
    assert limiter.allow("A", now_ts=13.0) is False

    # Local mode does not mount public routes.
    _seed_queue(tmp_path, count=1)
    local_client = TestClient(create_app(tmp_path, access="local"))
    assert local_client.get("/public/queue").status_code == 404

    # Duplicate client_submission_id returns existing record without inserting a second row.
    pub_client = TestClient(create_app(tmp_path, access="public"))
    payload = {
        "photo_id": "nz-photo-1",
        "contributor_id": "kiwi-7777",
        "verdict": "no_weed",
        "client_submission_id": "sub-idempotent-1",
    }
    first = pub_client.post("/public/labels", json=payload)
    second = pub_client.post("/public/labels", json=payload)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["stats"]["total_labels"] == 1

    # Missing image file on disk is excluded from queue and refuses new submissions with 404,
    # while an idempotent retry for an already-committed submission still succeeds.
    for img_file in (tmp_path / "public-queue" / "images").iterdir():
        img_file.unlink()
    assert pub_client.get("/public/queue").json()["photos"] == []
    retry_after_prune = pub_client.post("/public/labels", json=payload)
    assert retry_after_prune.status_code == 201
    assert retry_after_prune.json()["id"] == first.json()["id"]

    # Reusing a submission ID with a different payload is rejected with 422.
    mismatched = pub_client.post(
        "/public/labels",
        json={**payload, "verdict": "unsure"},
    )
    assert mismatched.status_code == 422

    missing_img = pub_client.post(
        "/public/labels",
        json={"photo_id": "nz-photo-1", "contributor_id": "kiwi-7777", "verdict": "no_weed"},
    )
    assert missing_img.status_code == 404


def test_legacy_sqlite_migration_and_conflicting_open_licences(tmp_path: Path) -> None:
    import sqlite3

    from weedz.discovery import public_queue_seed
    from weedz.discovery.public_labels import PublicLabelStore

    # Simulate a pre-migration DB created before client_submission_id existed.
    legacy_db = tmp_path / "public_labels.sqlite3"
    conn = sqlite3.connect(legacy_db)
    conn.execute(
        "CREATE TABLE public_labels ("
        "id INTEGER PRIMARY KEY AUTOINCREMENT, photo_id TEXT NOT NULL, "
        "contributor_id TEXT NOT NULL, contributor_name TEXT NOT NULL DEFAULT '', "
        "verdict TEXT NOT NULL, species TEXT, other_species TEXT NOT NULL DEFAULT '', "
        "box_json TEXT, note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL)"
    )
    conn.commit()
    conn.close()

    _seed_queue(tmp_path, count=1)
    store = PublicLabelStore(tmp_path)
    assert store.stats()["total_labels"] == 0

    # Conflicting open licences (cc0 vs cc-by-4.0) are rejected as ambiguous.
    src = tmp_path / "src"
    src.mkdir()
    Image.new("RGB", (64, 48), (10, 80, 30)).save(src / "ambig.jpg", format="JPEG")
    manifest = src / "lila.json"
    manifest.write_text(
        json.dumps([{"image_path": "ambig.jpg", "license": "cc0", "photo_license": "cc-by-4.0"}]),
        encoding="utf-8",
    )
    assert public_queue_seed.collect_lila_items(manifest, limit=5) == []
