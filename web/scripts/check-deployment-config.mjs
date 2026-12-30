import assert from "node:assert/strict";
import {
  backendOrigin,
  fetchWithHeaderTimeout,
  privateHeaders,
  reviewJson,
  sessionCanStartRuns,
  sessionOrigin,
} from "../lib/review-service.ts";

const deployed = (value) => backendOrigin({ WEEDZ_DEPLOYMENT: "beast", WEEDZ_API_URL: value });
assert.equal(backendOrigin({}), "http://127.0.0.1:8000");
assert.equal(backendOrigin({ WEEDZ_API_URL: "http://127.0.0.1:8022/" }), "http://127.0.0.1:8022");
assert.equal(deployed("https://api.example.test/"), "https://api.example.test");
for (const value of [
  undefined,
  "",
  "http://api.example.test",
  "https://localhost",
  "https://127.1",
  "https://[::1]",
  "https://0.0.0.0",
  "https://192.168.1.1",
  "https://api.example.test/path",
  "https://api.example.test/?token=hidden-secret",
  "https://hidden-secret@api.example.test",
  "https://api.example.test/#hidden-secret",
  "not-a-url",
  "https://api.example.test:bad",
]) {
  assert.throws(
    () => deployed(value),
    (error) => {
      assert(!error.message.includes("hidden-secret"));
      return true;
    },
    `must refuse ${value === undefined ? "missing origin" : "unsafe origin"}`,
  );
}
const headers = privateHeaders({
  "Content-Type": "image/png",
  "Content-Disposition": 'attachment; filename="evidence.png"',
});
assert.equal(headers.get("Cache-Control"), "private, no-store");
assert.equal(headers.get("Vary"), "Cookie");
assert.equal(headers.get("Content-Type"), "image/png");
assert.equal(headers.get("Content-Disposition"), 'attachment; filename="evidence.png"');
const response = reviewJson(
  { signed_out: true },
  { status: 401, headers: { "Set-Cookie": "redacted-test" } },
);
assert.equal(response.status, 401);
assert.equal(response.headers.get("Cache-Control"), "private, no-store");
assert.equal(response.headers.get("Set-Cookie"), "redacted-test");
console.log("Deployment origins fail closed; private review responses cannot enter shared caches.");

assert.equal(deployed("http://127.0.0.1:8058"), "http://127.0.0.1:8058");
assert.equal(sessionOrigin(new Request("https://review.example.test/api/session")).proto, "https");
assert.equal(
  sessionOrigin(
    new Request("http://127.0.0.1/api/session", { headers: { "x-forwarded-proto": "https" } }),
  ).proto,
  "https",
);
assert.equal(privateHeaders({ Vary: "Accept-Encoding" }).get("Vary"), "Accept-Encoding, Cookie");

const hosted = { WEEDZ_DEPLOYMENT: "beast", WEEDZ_RUN_CREATION: "enabled" };
assert.equal(sessionCanStartRuns({}, hosted), false);
assert.equal(sessionCanStartRuns({ can_start_runs: false }, hosted), false);
assert.equal(sessionCanStartRuns({ can_start_runs: "true" }, hosted), false);
assert.equal(sessionCanStartRuns({ can_start_runs: true }, hosted), true);
assert.equal(
  sessionCanStartRuns({ can_start_runs: true }, { ...hosted, WEEDZ_RUN_CREATION: "disabled" }),
  false,
);
assert.equal(sessionCanStartRuns({}, {}), true, "Local dev retains its existing worker contract");
assert.equal(
  sessionCanStartRuns({ mode: "public", can_start_runs: false }, {}),
  false,
  "Public mode must never advertise run creation even outside beast",
);

// Streaming video requests must clear their header timeout once headers arrive,
// while still timing out before headers arrive and forwarding client disconnects.
{
  let streamSignal;
  const client = new AbortController();
  const res = await fetchWithHeaderTimeout(
    "http://127.0.0.1:8000/public/video",
    { method: "GET" },
    {
      headerTimeoutMs: 25,
      clientSignal: client.signal,
      fetchImpl: async (_url, init) => {
        streamSignal = init?.signal;
        return new Response("video-bytes", { status: 200 });
      },
    },
  );
  assert.equal(res.status, 200);
  await new Promise((resolve) => setTimeout(resolve, 75));
  assert.equal(
    streamSignal?.aborted,
    false,
    "Header timeout must not abort an active video stream after headers arrive",
  );
  client.abort();
  assert.equal(
    streamSignal?.aborted,
    true,
    "Client disconnect must abort the upstream video stream",
  );
}

{
  let stalledSignal;
  await assert.rejects(
    () =>
      fetchWithHeaderTimeout(
        "http://127.0.0.1:8000/public/video",
        { method: "GET" },
        {
          headerTimeoutMs: 25,
          fetchImpl: (_url, init) =>
            new Promise((_resolve, reject) => {
              stalledSignal = init?.signal;
              init?.signal?.addEventListener("abort", () => reject(init.signal?.reason), {
                once: true,
              });
            }),
        },
      ),
    (error) => error?.name === "TimeoutError",
    "Stalled upstream must time out before headers arrive",
  );
  assert.equal(stalledSignal?.aborted, true);
}

{
  const abortedClient = new AbortController();
  abortedClient.abort(new Error("client-gone"));
  let immediateSignal;
  await fetchWithHeaderTimeout(
    "http://127.0.0.1:8000/public/video",
    { method: "GET" },
    {
      headerTimeoutMs: 500,
      clientSignal: abortedClient.signal,
      fetchImpl: async (_url, init) => {
        immediateSignal = init?.signal;
        return new Response(null, { status: 200 });
      },
    },
  );
  assert.equal(immediateSignal?.aborted, true);
}
