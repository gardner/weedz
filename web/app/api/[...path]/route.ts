import type { NextRequest } from "next/server";
import {
  backendOrigin,
  fetchWithHeaderTimeout,
  privateHeaders,
  reviewJson,
  runCreationEnabled,
} from "../../../lib/review-service";
import { bearerFrom, sameOrigin } from "../../../lib/session-cookie";

export const dynamic = "force-dynamic";

async function forward(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  const { path } = await context.params;
  const isPublic = path[0] === "public";
  const partPattern = isPublic ? /^[a-zA-Z0-9_.:-]+$/ : /^[a-zA-Z0-9_-]+$/;
  if (
    !["runs", "studies", "public"].includes(path[0]) ||
    path.some((part) => part === "." || part === ".." || !partPattern.test(part))
  ) {
    return reviewJson({ detail: "Unknown endpoint" }, { status: 404 });
  }
  // Writes come only from this app's own pages, never from a form on another site.
  if (request.method === "POST" && !sameOrigin(request)) {
    return reviewJson({ detail: "Cross-site request refused" }, { status: 403 });
  }
  if (
    request.method === "POST" &&
    path.length === 1 &&
    path[0] === "runs" &&
    !runCreationEnabled()
  ) {
    return reviewJson(
      {
        detail:
          "New collections are not enabled on this review service. Existing evidence can be reviewed.",
      },
      { status: 409 },
    );
  }
  try {
    const body = request.method === "POST" ? await request.text() : undefined;
    // A study version carries its whole definition, rationales included.
    if (body && body.length > (path[0] === "studies" ? 200_000 : 10_000)) {
      return reviewJson({ detail: "Request too large" }, { status: 413 });
    }
    const headersOut: Record<string, string> = {};
    if (request.method === "POST") headersOut["Content-Type"] = "application/json";
    const range = request.headers.get("range");
    if (range && isPublic) headersOut.Range = range;
    const cfIp = request.headers.get("cf-connecting-ip");
    const forwardedFor = request.headers.get("x-forwarded-for");
    if (cfIp) headersOut["cf-connecting-ip"] = cfIp;
    else if (forwardedFor) headersOut["x-forwarded-for"] = forwardedFor;

    // The signed-in reviewer's token, from a cookie page scripts cannot read (#31).
    const authorization = bearerFrom(request.headers.get("cookie"));
    if (authorization && !isPublic) headersOut.Authorization = authorization;

    const query = isPublic ? request.nextUrl.search : "";
    const upstreamUrl = `${backendOrigin()}/${path.join("/")}${query}`;
    const isPublicVideo = isPublic && path.length === 2 && path[1] === "video";
    const response = isPublicVideo
      ? await fetchWithHeaderTimeout(
          upstreamUrl,
          { method: request.method, headers: headersOut, body, cache: "no-store" },
          { headerTimeoutMs: 30_000, clientSignal: request.signal },
        )
      : await fetch(upstreamUrl, {
          method: request.method,
          headers: headersOut,
          body,
          cache: "no-store",
          // A follow-up package archive is built in full before it is sent; give it longer.
          signal: AbortSignal.timeout(path.at(-1) === "archive" ? 300_000 : 30_000),
        });
    const contentType = response.headers.get("Content-Type") ?? "application/json";
    const headers = isPublic
      ? new Headers({ "Content-Type": contentType, "Cache-Control": "no-store" })
      : privateHeaders({ "Content-Type": contentType });
    for (const key of ["Content-Disposition", "Content-Range", "Accept-Ranges", "Content-Length"]) {
      const value = response.headers.get(key);
      if (value) headers.set(key, value);
    }
    return new Response(response.body, { status: response.status, headers });
  } catch {
    return reviewJson(
      { detail: "The review service is temporarily unavailable. Please try again." },
      { status: 503 },
    );
  }
}

export const GET = forward;
export const POST = forward;
