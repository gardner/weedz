// Public visitors label weeds without invite tokens; submissions group by browser contributor ID.
import assert from "node:assert/strict";
import AxeBuilder from "@axe-core/playwright";
import { chromium } from "@playwright/test";
import { getContributorId, getSavedNickname, saveNickname } from "../lib/public-labelling.ts";

// Restricted browsing fallback: throwing localStorage must still keep one stable ID & nickname.
{
  const prevWindow = globalThis.window;
  globalThis.window = /** @type {any} */ ({
    localStorage: {
      getItem() {
        throw new Error("QuotaExceededError");
      },
      setItem() {
        throw new Error("QuotaExceededError");
      },
    },
  });
  try {
    const id1 = getContributorId();
    const id2 = getContributorId();
    assert.equal(id1, id2, "Restricted storage fallback must reuse one stable contributor ID");
    saveNickname("Tane");
    assert.equal(getSavedNickname(), "Tane", "Restricted storage fallback must retain nickname");
  } finally {
    globalThis.window = prevWindow;
  }
}

const browser = await chromium.launch({
  headless: true,
  ...(process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE
    ? { executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE }
    : {}),
});

const svgBytes = Buffer.from(
  '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"><rect width="400" height="300" fill="#2d4c3b"/></svg>',
);

try {
  const context = await browser.newContext({ viewport: { width: 1280, height: 800 } });
  const page = await context.newPage();
  const posted = [];
  let failQueueOnce = true;
  let releaseFirstSave = null;
  let firstSaveStartedResolve = null;
  const firstSaveStarted = new Promise((resolve) => {
    firstSaveStartedResolve = resolve;
  });
  let holdFirstSave = true;
  const photos = [
    {
      id: "nz-photo-1",
      width: 400,
      height: 300,
      source_label: "NZ Field Observation",
      attribution: "Photo by alice via iNaturalist NZ",
      license: "CC BY 4.0",
      source_url: "https://www.inaturalist.org/observations/123",
      ai_hint_species: null,
      ai_hint_common_name: null,
      label_count: 0,
      already_labelled_by_you: false,
    },
    {
      id: "nz-photo-2",
      width: 400,
      height: 300,
      source_label: "NZ DOC Trail Camera",
      attribution: "NZ Department of Conservation via LILA BC",
      license: "CDLA-Permissive-1.0",
      source_url: null,
      ai_hint_species: null,
      ai_hint_common_name: null,
      label_count: 0,
      already_labelled_by_you: false,
    },
  ];
  const watchlist = [
    { species: "Cytisus scoparius", common_name: "Scotch broom" },
    { species: "Clematis vitalba", common_name: "Old man's beard" },
    { species: "Lupinus polyphyllus", common_name: "Russell lupin" },
  ];

  await page.route("**/api/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    if (path === "/api/session") {
      return route.fulfill({ json: { mode: "public", can_start_runs: false } });
    }
    if (path === "/api/public/queue") {
      if (failQueueOnce) {
        failQueueOnce = false;
        return route.fulfill({ status: 503, json: { detail: "Temporary outage" } });
      }
      return route.fulfill({
        json: {
          photos,
          watchlist,
          stats: {
            total_photos: photos.length,
            labelled_photos: posted.length,
            total_labels: posted.length,
            contributors: posted.length ? 1 : 0,
            your_labels: posted.length,
          },
          has_video: false,
        },
      });
    }
    if (path.endsWith("/image")) {
      return route.fulfill({ status: 200, contentType: "image/svg+xml", body: svgBytes });
    }
    if (path === "/api/public/labels" && request.method() === "POST") {
      const payload = request.postDataJSON();
      if (payload.verdict !== "weed" && (payload.box !== null || payload.species !== null)) {
        return route.fulfill({
          status: 422,
          json: { detail: "Species and box are only valid when verdict is 'weed'" },
        });
      }
      if (holdFirstSave) {
        holdFirstSave = false;
        firstSaveStartedResolve?.();
        await new Promise((resolve) => {
          releaseFirstSave = resolve;
        });
      }
      posted.push(payload);
      return route.fulfill({
        status: 201,
        json: {
          saved: true,
          id: posted.length,
          stats: {
            total_photos: photos.length,
            labelled_photos: posted.length,
            total_labels: posted.length,
            contributors: 1,
            your_labels: posted.length,
          },
        },
      });
    }
    return route.fulfill({ status: 404, json: { detail: "Unexpected route" } });
  });

  await page.goto(process.env.WEEDZ_WEB_URL ?? "http://127.0.0.1:3001");
  // Transient initial queue failure offers a working "Try again" recovery path
  await page.getByRole("button", { name: "Try again" }).click();

  // Landing page loads cleanly with no token wall, omits video caption when has_video=false,
  // links CC BY sample source URL, and passes WCAG 2.2 AA
  await page.getByRole("heading", { name: /Help spot invasive weeds early/i }).waitFor();
  assert.equal(await page.getByLabel("Reviewer token").count(), 0);
  assert.equal(await page.getByText(/Two-minute field briefing/i).count(), 0);
  await page.locator(".public-photo-preview").getByRole("link", { name: "Source" }).waitFor();
  const landingAxe = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  assert.deepEqual(
    landingAxe.violations.map((v) => v.id),
    [],
    "Public landing page must meet WCAG 2.2 AA",
  );

  await page.getByRole("button", { name: /Start labelling photos/i }).click();
  await page.getByText("Photo 1 of 2").waitFor();

  // Optional nickname + direct drag-to-box on the photo
  await page.getByLabel("Nickname (optional)").fill("Aroha");
  const svg = page.locator(".public-canvas svg");
  const rect = await svg.boundingBox();
  assert(rect, "Expected photo SVG canvas");
  await page.mouse.move(rect.x + 60, rect.y + 50);
  await page.mouse.down();
  await page.mouse.move(rect.x + 190, rect.y + 170);
  await page.mouse.up();

  await page.getByRole("button", { name: "Invasive weed", exact: true }).click();
  await page.getByRole("button", { name: /Scotch broom/i }).click();
  const labellerAxe = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  assert.deepEqual(
    labellerAxe.violations.map((v) => v.id),
    [],
    "Public labeller must meet WCAG 2.2 AA",
  );
  await page.getByRole("button", { name: "Save & next photo" }).click();
  await firstSaveStarted;

  // Navigating to Overview while a save is pending and returning must preserve the saving guard
  await page.getByRole("button", { name: "Overview" }).click();
  await page.getByRole("heading", { name: /Help spot invasive weeds early/i }).waitFor();
  await page.getByRole("button", { name: "Label photos" }).click();
  await page.getByText("Photo 1 of 2").waitFor();
  const savingButton = page.getByRole("button", { name: "Saving..." });
  await savingButton.waitFor();
  assert.equal(
    await savingButton.isDisabled(),
    true,
    "Save button must stay disabled while in flight",
  );
  await page.getByRole("button", { name: "No invasive weed" }).click();
  assert.equal(
    await savingButton.isDisabled(),
    true,
    "Selecting a verdict while saving must not bypass the submission guard",
  );

  releaseFirstSave?.();
  await page.getByText("Photo 2 of 2").waitFor();
  await page.getByText(/NZ DOC Trail Camera/).waitFor();
  assert.equal(posted.length, 1);
  assert.equal(
    await page.getByRole("button", { name: "No invasive weed" }).getAttribute("aria-pressed"),
    "false",
  );
  assert.equal(posted[0].photo_id, "nz-photo-1");
  assert.equal(posted[0].contributor_name, "Aroha");
  assert.match(posted[0].contributor_id, /^[a-z0-9_-]{3,40}$/i);
  assert.equal(posted[0].verdict, "weed");
  assert.equal(posted[0].species, "Cytisus scoparius");
  assert(Array.isArray(posted[0].box) && posted[0].box.length === 4, "Expected drawn pixel box");

  // Navigating to Overview and returning via "Label photos" must resume at Photo 2
  await page.getByRole("button", { name: "Overview" }).click();
  await page.getByRole("heading", { name: /Help spot invasive weeds early/i }).waitFor();
  await page.getByRole("button", { name: "Label photos" }).click();
  await page.getByText("Photo 2 of 2").waitFor();
  await page.getByText(/NZ DOC Trail Camera/).waitFor();

  // Second photo: single-pointer two-click box (WCAG 2.5.7) then switch to "No invasive weed"
  // must clear the box and send box: null
  const secondSvg = page.locator(".public-canvas svg");
  const secondRect = await secondSvg.boundingBox();
  assert(secondRect, "Expected second photo SVG canvas");
  await page.mouse.click(secondRect.x + 50, secondRect.y + 40);
  await page.getByText(/Click opposite corner/i).waitFor();
  await page.mouse.click(secondRect.x + 170, secondRect.y + 150);
  await page.getByRole("button", { name: "Clear box" }).waitFor();

  await page.getByRole("button", { name: "No invasive weed" }).click();
  assert.equal(await page.getByRole("button", { name: "Clear box" }).count(), 0);
  // Keyboard coordinate inputs allow arbitrary box placement (WCAG 2.1.1)
  await page.locator(".public-box-coords summary").click();
  await page.getByLabel("Left").fill("10");
  await page.getByLabel("Top").fill("12");
  await page.getByLabel("Right").fill("90");
  await page.getByLabel("Bottom").fill("82");
  await page.getByRole("button", { name: "Apply box" }).click();
  await page.getByText("Marked area: 80 × 70 px").waitFor();
  await page.getByRole("button", { name: "No invasive weed" }).click();
  await page.getByRole("button", { name: "Save & next photo" }).click();
  await page.getByText(/You labelled all 2 photos/i).waitFor();
  assert.equal(posted.length, 2);
  assert.equal(posted[1].photo_id, "nz-photo-2");
  assert.equal(posted[1].verdict, "no_weed");
  assert.equal(posted[1].box, null);
  assert.equal(posted[1].species, null);
  assert.match(posted[0].client_submission_id ?? "", /^sub-[a-f0-9]+$/);
  assert.match(posted[1].client_submission_id ?? "", /^sub-[a-f0-9]+$/);
  assert.notEqual(posted[0].client_submission_id, posted[1].client_submission_id);
  assert.equal(posted[1].contributor_id, posted[0].contributor_id);

  // Reviewing from photo 1 reflects updated already_labelled_by_you state
  await page.getByRole("button", { name: "Review from photo 1" }).click();
  await page.getByText(/Photo 1 of 2 · Previously labelled by you/).waitFor();

  console.log("Public visitors label photos without tokens and stay grouped by contributor ID.");
} finally {
  await browser.close();
}
