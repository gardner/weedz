"use client";

import { useRef, useState } from "react";
import { type PublicPhoto, publicPhotoImageUrl, safeHttpsUrl } from "../lib/public-labelling";

export type PixelBox = [number, number, number, number];

interface PublicPhotoCanvasProps {
  photo: PublicPhoto;
  box: PixelBox | null;
  onBoxChange: (box: PixelBox | null) => void;
}

/** Convert a pointer event into clamped image-pixel coordinates on a letterboxed SVG. */
function clientToImagePoint(
  svg: SVGSVGElement,
  clientX: number,
  clientY: number,
  imgWidth: number,
  imgHeight: number,
): [number, number] {
  const rect = svg.getBoundingClientRect();
  if (rect.width <= 0 || rect.height <= 0) return [0, 0];
  const scale = Math.min(rect.width / imgWidth, rect.height / imgHeight);
  const renderedWidth = imgWidth * scale;
  const renderedHeight = imgHeight * scale;
  const offsetX = rect.left + (rect.width - renderedWidth) / 2;
  const offsetY = rect.top + (rect.height - renderedHeight) / 2;
  const x = Math.max(0, Math.min(imgWidth, (clientX - offsetX) / scale));
  const y = Math.max(0, Math.min(imgHeight, (clientY - offsetY) / scale));
  return [x, y];
}

function normalizeBox(
  start: [number, number],
  end: [number, number],
  imgWidth: number,
  imgHeight: number,
): PixelBox | null {
  const x1 = Math.max(0, Math.round(Math.min(start[0], end[0])));
  const y1 = Math.max(0, Math.round(Math.min(start[1], end[1])));
  const x2 = Math.min(imgWidth, Math.round(Math.max(start[0], end[0])));
  const y2 = Math.min(imgHeight, Math.round(Math.max(start[1], end[1])));
  if (x2 - x1 < 6 || y2 - y1 < 6) return null;
  return [x1, y1, x2, y2];
}

function defaultCentreBox(width: number, height: number): PixelBox {
  const x1 = Math.round(width * 0.25);
  const y1 = Math.round(height * 0.25);
  const x2 = Math.max(x1 + 6, Math.round(width * 0.75));
  const y2 = Math.max(y1 + 6, Math.round(height * 0.75));
  return [x1, y1, Math.min(width, x2), Math.min(height, y2)];
}

export default function PublicPhotoCanvas({ photo, box, onBoxChange }: PublicPhotoCanvasProps) {
  const svgRef = useRef<SVGSVGElement | null>(null);
  const [dragStart, setDragStart] = useState<[number, number] | null>(null);
  const [dragCurrent, setDragCurrent] = useState<[number, number] | null>(null);
  const [firstCorner, setFirstCorner] = useState<[number, number] | null>(null);
  const [imageError, setImageError] = useState(false);
  const [coordLeft, setCoordLeft] = useState("0");
  const [coordTop, setCoordTop] = useState("0");
  const [coordRight, setCoordRight] = useState(String(Math.round(photo.width / 2)));
  const [coordBottom, setCoordBottom] = useState(String(Math.round(photo.height / 2)));
  const [coordError, setCoordError] = useState<string | null>(null);

  const activeBox =
    dragStart && dragCurrent
      ? normalizeBox(dragStart, dragCurrent, photo.width, photo.height)
      : box;
  const sourceHref = safeHttpsUrl(photo.source_url);
  const strokeWidth = Math.max(2, Math.round(Math.max(photo.width, photo.height) / 220));
  const markerRadius = Math.max(4, strokeWidth * 2);

  function syncCoordInputs(next: PixelBox | null) {
    if (!next) return;
    setCoordLeft(String(next[0]));
    setCoordTop(String(next[1]));
    setCoordRight(String(next[2]));
    setCoordBottom(String(next[3]));
    setCoordError(null);
  }

  function applyBox(next: PixelBox | null) {
    onBoxChange(next);
    syncCoordInputs(next);
  }

  function handlePointerDown(event: React.PointerEvent<SVGSVGElement>) {
    if (event.button !== 0 && event.pointerType === "mouse") return;
    const svg = svgRef.current;
    if (!svg) return;
    svg.setPointerCapture(event.pointerId);
    const point = clientToImagePoint(svg, event.clientX, event.clientY, photo.width, photo.height);
    setDragStart(point);
    setDragCurrent(point);
  }

  function handlePointerMove(event: React.PointerEvent<SVGSVGElement>) {
    if (!dragStart || !svgRef.current) return;
    setDragCurrent(
      clientToImagePoint(svgRef.current, event.clientX, event.clientY, photo.width, photo.height),
    );
  }

  function finishDrag(event: React.PointerEvent<SVGSVGElement>) {
    if (!dragStart || !svgRef.current) return;
    if (svgRef.current.hasPointerCapture(event.pointerId)) {
      svgRef.current.releasePointerCapture(event.pointerId);
    }
    const end = clientToImagePoint(
      svgRef.current,
      event.clientX,
      event.clientY,
      photo.width,
      photo.height,
    );
    const dragged = normalizeBox(dragStart, end, photo.width, photo.height);
    setDragStart(null);
    setDragCurrent(null);
    if (dragged) {
      setFirstCorner(null);
      applyBox(dragged);
      return;
    }
    // Single-pointer two-click alternative to dragging (WCAG 2.2 SC 2.5.7).
    if (!firstCorner) {
      setFirstCorner(end);
      return;
    }
    const clickedBox = normalizeBox(firstCorner, end, photo.width, photo.height);
    setFirstCorner(null);
    if (clickedBox) applyBox(clickedBox);
  }

  function handleApplyCoords() {
    const x1 = Number(coordLeft);
    const y1 = Number(coordTop);
    const x2 = Number(coordRight);
    const y2 = Number(coordBottom);
    if (
      !Number.isFinite(x1) ||
      !Number.isFinite(y1) ||
      !Number.isFinite(x2) ||
      !Number.isFinite(y2)
    ) {
      setCoordError("Enter valid pixel numbers.");
      return;
    }
    const parsed = normalizeBox([x1, y1], [x2, y2], photo.width, photo.height);
    if (!parsed) {
      setCoordError("Box must be at least 6 × 6 px inside the photo.");
      return;
    }
    setFirstCorner(null);
    applyBox(parsed);
  }

  return (
    <div className="public-canvas-col">
      <div className="public-canvas">
        {imageError ? (
          <div className="public-done-box" role="alert">
            <p className="public-error-note">
              This photo failed to load. You can mark &ldquo;Can&apos;t tell / Skip&rdquo; to move
              to the next photo.
            </p>
          </div>
        ) : (
          <svg
            ref={svgRef}
            viewBox={`0 0 ${photo.width} ${photo.height}`}
            preserveAspectRatio="xMidYMid meet"
            role="img"
            aria-label={`Field photo from ${photo.source_label}. Drag or click two corners to mark an invasive weed, or use the keyboard box controls below.`}
            onPointerDown={handlePointerDown}
            onPointerMove={handlePointerMove}
            onPointerUp={finishDrag}
            onPointerCancel={() => {
              setDragStart(null);
              setDragCurrent(null);
            }}
          >
            <image
              href={publicPhotoImageUrl(photo.id)}
              x="0"
              y="0"
              width={photo.width}
              height={photo.height}
              onError={() => setImageError(true)}
            />
            {firstCorner ? (
              <circle
                cx={firstCorner[0]}
                cy={firstCorner[1]}
                r={markerRadius}
                fill="#b84a27"
                stroke="#f4f1ea"
                strokeWidth={strokeWidth}
                pointerEvents="none"
              />
            ) : null}
            {activeBox ? (
              <g pointerEvents="none">
                <rect
                  x={activeBox[0]}
                  y={activeBox[1]}
                  width={activeBox[2] - activeBox[0]}
                  height={activeBox[3] - activeBox[1]}
                  fill="rgba(33, 77, 56, 0.16)"
                  stroke="#f4f1ea"
                  strokeWidth={strokeWidth * 2}
                />
                <rect
                  x={activeBox[0]}
                  y={activeBox[1]}
                  width={activeBox[2] - activeBox[0]}
                  height={activeBox[3] - activeBox[1]}
                  fill="none"
                  stroke="#b84a27"
                  strokeWidth={strokeWidth}
                />
              </g>
            ) : null}
          </svg>
        )}
      </div>
      <div className="public-canvas-bar">
        <div className="public-inline-actions">
          <span>
            {firstCorner
              ? "Click opposite corner to finish box."
              : box
                ? `Marked area: ${box[2] - box[0]} × ${box[3] - box[1]} px`
                : "Drag or click two corners on the photo to box a weed (optional)."}
          </span>
          {box ? (
            <button
              type="button"
              className="public-link-btn"
              onClick={() => {
                setFirstCorner(null);
                onBoxChange(null);
              }}
            >
              Clear box
            </button>
          ) : (
            <button
              type="button"
              className="public-link-btn"
              onClick={() => {
                setFirstCorner(null);
                applyBox(defaultCentreBox(photo.width, photo.height));
              }}
            >
              Mark centre box
            </button>
          )}
        </div>
        <span>
          {photo.source_label} · {photo.attribution} ({photo.license})
          {sourceHref ? (
            <>
              {" · "}
              <a
                className="public-subtle-link"
                href={sourceHref}
                target="_blank"
                rel="noreferrer noopener"
              >
                Source
              </a>
            </>
          ) : null}
        </span>
      </div>
      <details className="public-box-coords">
        <summary>
          Keyboard box coordinates (optional, 0–{photo.width} × 0–{photo.height} px)
        </summary>
        <div className="public-coords-grid">
          <label className="public-field" htmlFor="public-box-left">
            <span>Left</span>
            <input
              id="public-box-left"
              type="number"
              min={0}
              max={photo.width}
              value={coordLeft}
              onChange={(event) => setCoordLeft(event.target.value)}
            />
          </label>
          <label className="public-field" htmlFor="public-box-top">
            <span>Top</span>
            <input
              id="public-box-top"
              type="number"
              min={0}
              max={photo.height}
              value={coordTop}
              onChange={(event) => setCoordTop(event.target.value)}
            />
          </label>
          <label className="public-field" htmlFor="public-box-right">
            <span>Right</span>
            <input
              id="public-box-right"
              type="number"
              min={0}
              max={photo.width}
              value={coordRight}
              onChange={(event) => setCoordRight(event.target.value)}
            />
          </label>
          <label className="public-field" htmlFor="public-box-bottom">
            <span>Bottom</span>
            <input
              id="public-box-bottom"
              type="number"
              min={0}
              max={photo.height}
              value={coordBottom}
              onChange={(event) => setCoordBottom(event.target.value)}
            />
          </label>
          <button type="button" className="public-link-btn" onClick={handleApplyCoords}>
            Apply box
          </button>
        </div>
        {coordError ? (
          <p className="public-error-note" role="alert">
            {coordError}
          </p>
        ) : null}
      </details>
    </div>
  );
}
