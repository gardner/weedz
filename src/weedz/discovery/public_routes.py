"""FastAPI routes for the token-free public weed labelling workflow."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse

from weedz.discovery.image_type import image_media_type
from weedz.discovery.public_labels import (
    PublicLabelIn,
    PublicLabelStore,
    WriteRateLimiter,
    watchlist_catalog,
)


def _client_key(request: Request) -> str:
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class PublicAPI:
    """Handlers for read-only public photos and append-only volunteer labels."""

    def __init__(self, root: Path) -> None:
        self.store = PublicLabelStore(root)
        self.limiter = WriteRateLimiter(max_requests=60, window_seconds=60.0)

    def queue(
        self,
        contributor_id: str | None = Query(
            default=None, min_length=3, max_length=40, pattern=r"^[a-zA-Z0-9_-]{3,40}$"
        ),
        limit: int = Query(default=200, ge=1, le=500),
    ) -> dict[str, object]:
        photos, stats = self.store.queue_snapshot(contributor_id=contributor_id, limit=limit)
        return {
            "photos": photos,
            "watchlist": watchlist_catalog(),
            "stats": stats,
            "has_video": self.store.video_path() is not None,
        }

    def stats(
        self,
        contributor_id: str | None = Query(
            default=None, min_length=3, max_length=40, pattern=r"^[a-zA-Z0-9_-]{3,40}$"
        ),
    ) -> dict[str, int]:
        return self.store.stats(contributor_id)

    def photo_image(self, photo_id: str) -> FileResponse:
        path = self.store.image_path(photo_id)
        if path is None:
            raise HTTPException(404, "Photo not found")
        try:
            media_type = image_media_type(path)
        except ValueError:
            raise HTTPException(404, "Image not available") from None
        return FileResponse(path, media_type=media_type)

    def video(self) -> FileResponse:
        path = self.store.video_path()
        if path is None:
            raise HTTPException(404, "Video not available")
        return FileResponse(path, media_type="video/mp4")

    def submit_label(self, label: PublicLabelIn, request: Request) -> dict[str, object]:
        if not self.limiter.allow(_client_key(request)):
            raise HTTPException(429, "Too many submissions; please pause a moment")
        try:
            return self.store.record(label)
        except KeyError as error:
            detail = str(error.args[0]) if error.args else "Photo not found"
            raise HTTPException(404, detail) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error


def register_public_routes(app: FastAPI, root: Path) -> PublicLabelStore:
    """Mount read-only queue/image/video endpoints and append-only label submission."""
    public_api = PublicAPI(root)
    app.get("/public/queue")(public_api.queue)
    app.get("/public/stats")(public_api.stats)
    app.get("/public/photos/{photo_id}/image")(public_api.photo_image)
    app.get("/public/video")(public_api.video)
    app.post("/public/labels", status_code=201)(public_api.submit_label)
    return public_api.store


def block_specialist_routes(app: FastAPI) -> None:
    """Refuse specialist desk endpoints when serving the public labelling site."""
    all_methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]

    @app.api_route("/runs", methods=all_methods)
    @app.api_route("/runs/{rest:path}", methods=all_methods)
    @app.api_route("/studies", methods=all_methods)
    @app.api_route("/studies/{rest:path}", methods=all_methods)
    def _refuse_specialist(rest: str = "") -> None:
        raise HTTPException(403, "Specialist desk endpoints are disabled in public mode")
