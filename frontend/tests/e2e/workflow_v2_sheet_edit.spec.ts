import { expect, test } from "@playwright/test";
import { mountWorkflowV2SheetPage, openFaxSettings, openWorkflowNavigation } from "../helpers/workflow-v2-browser";

test("workflow-v2 reflects an OCR facility suggestion only after a canonical facility match", async ({ page }) => {
  await mountWorkflowV2SheetPage(page, {
    contextSuggestion: { facility_id: "FAC-E2E-001", facility_name: "PDF候補施設" },
    workflowFacilityId: "",
  });

  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await openFaxSettings(page);
  await expect(page.getByLabel("施設 (Step1 必須)")).toHaveValue("");
  await page.getByRole("button", { name: "推定を反映" }).click();
  await expect(page.getByLabel("施設 (Step1 必須)")).toHaveValue("FAC-E2E-001");
});

test("workflow-v2 never requests disabled legacy fax template endpoints", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);

  expect(mounted.requestCounts["GET /api/facilities/fax-template-options"] ?? 0).toBe(0);
  expect(mounted.requestCounts["PUT /api/facilities/FAC-E2E-001/fax-template"] ?? 0).toBe(0);
});

test("workflow-v2 blocks an unregistered OCR facility suggestion without adding it to the selector", async ({ page }) => {
  await mountWorkflowV2SheetPage(page, {
    contextSuggestion: { facility_id: "FAC-NOT-REGISTERED", facility_name: "未登録候補" },
    workflowFacilityId: "",
  });

  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await openFaxSettings(page);
  await page.getByRole("button", { name: "推定を反映" }).click();
  await expect(page.getByRole("dialog").getByText("この施設IDは正本の施設一覧に未登録です。内容を確認するまで保存・OCR実行はできません。")).toBeVisible();
  await expect(page.getByLabel("施設 (Step1 必須)").locator('option[value="FAC-NOT-REGISTERED"]')).toHaveCount(0);
});

test("workflow-v2 visibly blocks context actions when canonical facility retrieval fails", async ({ page }) => {
  await mountWorkflowV2SheetPage(page, {
    contextSuggestion: { facility_id: "FAC-E2E-001", facility_name: "PDF候補施設" },
    facilitiesStatus: 500,
    workflowFacilityId: "",
  });

  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await openFaxSettings(page);
  await expect(page.getByText("正本の施設一覧を取得できません。施設の反映・保存・OCR実行はできません。").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "施設と週を選択" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "FAXを読み取る" })).toBeDisabled();
});

test("workflow-v2 sheet edits stay local while typing and flush on save", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);

  await expect(page.getByRole("heading", { name: "注文確認", exact: true })).toBeVisible();
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  const secondQuantity = page.locator('[data-sheet-row="1"][data-sheet-col="3"]');

  await firstQuantity.fill("123");
  await expect(firstQuantity).toHaveValue("123");
  expect(mounted.getSavePayload()).toBeNull();
  expect(mounted.requestCounts[`PUT /api/orders/${mounted.orderId}/workflow-v2/sheet`] ?? 0).toBe(0);

  await firstQuantity.press("Enter");
  await expect(secondQuantity).toBeFocused();
  await expect(firstQuantity).toHaveValue("123");

  await secondQuantity.fill("456");
  await expect(secondQuantity).toHaveValue("456");
  expect(mounted.getSavePayload()).toBeNull();

  await page.getByRole("button", { name: "確認して保存" }).click();
  await expect.poll(() => mounted.getSavePayload()).not.toBeNull();
  const savePayload = mounted.getSavePayload();
  expect(savePayload.sheet.rows[0][3]).toBe("123");
  expect(savePayload.sheet.rows[1][3]).toBe("456");
  expect(savePayload.sheet.rows[2][3]).toBe("5");
  expect(savePayload.edited_by).toBe("operator");
  await expect(page.getByText("出力確認を作成しました")).toBeVisible();
});

test("workflow-v2 keeps a dirty context draft and its old If-Match when polling a newer workflow revision", async ({ page }) => {
  await page.clock.install();
  const mounted = await mountWorkflowV2SheetPage(page, {
    workflowState: "ocr_running",
    facilities: [
      { id: "FAC-E2E-001", name: "Workflow Sheet E2E Facility" },
      { id: "FAC-E2E-MANUAL", name: "Manual Facility" },
    ],
    polledWorkflow: {
      revision: 8,
      facility_id: "FAC-E2E-001",
      week_start: "2026-05-24",
      week_end: "2026-05-30",
    },
    contextSaveStatus: 409,
  });

  await openFaxSettings(page);
  const facility = page.getByLabel("施設 (Step1 必須)");
  await facility.selectOption("FAC-E2E-MANUAL");
  await page.clock.runFor(3200);
  await expect(facility).toHaveValue("FAC-E2E-MANUAL");
  await expect(page.getByLabel("週 (Step1 必須)")).toHaveValue("2026-05@2026-05-17~2026-05-23");
  await page.getByRole("button", { name: "設定を保存" }).click();
  await expect(page.getByRole("dialog").getByText("他の更新と競合しました。編集中の値は保持しています。最新状態を確認してから、もう一度保存してください。")).toBeVisible();
  expect(mounted.getWorkflowMutationHeaders()).toContainEqual({
    path: `/api/orders/${mounted.orderId}/workflow-v2/context`,
    ifMatch: '"7"',
  });
});

test("workflow-v2 adopts a polled context revision before a clean editor starts", async ({ page }) => {
  await page.clock.install();
  await mountWorkflowV2SheetPage(page, {
    workflowState: "ocr_running",
    polledWorkflow: {
      revision: 8,
      facility_id: "FAC-E2E-001",
      week_start: "2026-05-24",
      week_end: "2026-05-30",
    },
  });

  await page.clock.runFor(3200);
  await expect(page.getByLabel("週 (Step1 必須)")).toHaveValue("2026-05@2026-05-24~2026-05-30");
});

test("workflow-v2 stops commands when a read workflow revision is zero", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page, { workflowRevision: 0 });

  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await expect(page.getByText("workflow revision が不正です。再読込してから操作してください。")).toBeVisible();
  await expect(page.getByText("注文情報の版を確認できません。再読込してください。")).toBeVisible();
  await expect(page.getByRole("button", { name: "設定を保存" })).toHaveCount(0);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([]);
});

test("workflow-v2 exposes editors only after the canonical revision arrives", async ({ page }) => {
  let release!: () => void;
  const pending = new Promise<void>(resolve => { release = resolve; });
  const mounted = await mountWorkflowV2SheetPage(page, { beforeInspectionRead: () => pending });
  await expect(page.getByText("注文情報を取得しています。取得完了後に操作してください。")).toBeVisible();
  await expect(page.getByLabel("施設 (Step1 必須)")).toHaveCount(0);
  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step2.*注文確認/ }).click();
  await expect(page.getByRole("button", { name: "確認して保存" })).toHaveCount(0);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([]);
  release();
  await expect(page.getByText("注文情報を取得しています。取得完了後に操作してください。")).toHaveCount(0);
  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await expect(page.getByRole("button", { name: "FAXを読み取る", exact: true })).toBeEnabled();
  await openFaxSettings(page);
  await page.getByRole("button", { name: "設定を保存" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(1);
  expect(mounted.getWorkflowMutationHeaders()[0]).toEqual({
    path: `/api/orders/${mounted.orderId}/workflow-v2/context`, ifMatch: '"7"',
  });
  await expect(page.getByText("workflow revision を取得できません。再読込してから操作してください。")).toHaveCount(0);
});

test("workflow-v2 uses revision zero only for the explicit uninitialized creation token", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page, {
    workflowRevision: 0,
    workflowState: "not_initialized",
    workflowSource: "workflow_v2_projection",
  });

  await openFaxSettings(page);
  await page.getByRole("button", { name: "設定を保存" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(1);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/context`, ifMatch: '"0"' },
  ]);
});

test("workflow-v2 resets the context input base from its own successful save", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page, {
    facilities: [
      { id: "FAC-E2E-001", name: "Workflow Sheet E2E Facility" },
      { id: "FAC-E2E-MANUAL", name: "Manual Facility" },
    ],
  });

  await openWorkflowNavigation(page);
  await page.getByRole("button", { name: /Step1.*FAX受付/ }).click();
  await openFaxSettings(page);
  await page.getByLabel("施設 (Step1 必須)").selectOption("FAC-E2E-MANUAL");
  await page.getByRole("button", { name: "設定を保存" }).click();
  await expect(page.getByText("施設と対象週を保存しました", { exact: true })).toBeVisible();
  await openFaxSettings(page);
  await page.getByRole("button", { name: "設定を保存" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(2);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/context`, ifMatch: '"7"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/context`, ifMatch: '"8"' },
  ]);
});

test("workflow-v2 sheet helper displays use the latest blurred cell edits", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);

  await expect(page.getByRole("heading", { name: "注文確認", exact: true })).toBeVisible();
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await firstQuantity.fill("789");
  await page.locator('[aria-label="注文確認の原本表示"]').getByRole("button", { name: "シート表示", exact: true }).click();
  await expect(firstQuantity).toHaveValue("789");
  expect(mounted.getWorkflowMutationHeaders()).toEqual([]);

  await firstQuantity.fill("987");
  const sheetJsonDetails = page.locator(".json-details").filter({ hasText: "保存予定JSONを確認" });
  await sheetJsonDetails.click();
  await expect(sheetJsonDetails.locator("textarea:not([aria-hidden])")).toHaveValue(/"987"/);
  await expect(sheetJsonDetails.locator("textarea:not([aria-hidden])")).not.toHaveValue(/"789"/);
});

test("workflow-v2 quad rerun inherits the revision returned by its own save", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);

  await page.getByText("シートの復旧", {exact:true}).click();
  await page.getByRole("button", {name:"4点確認・補正"}).click();
  await expect(page.getByRole("button", { name: "推定4点をOKにしてOCR再実行" })).toBeVisible();
  await page.getByRole("button", { name: "推定4点をOKにしてOCR再実行" }).click();

  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(2);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/quad-review`, ifMatch: '"7"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/ocr-runs`, ifMatch: '"8"' },
  ]);
});

test("workflow-v2 sheet checks advance the edited sheet revision before save", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await firstQuantity.fill("123");
  await expect(firstQuantity).toBeFocused();
  await expect(page.getByText("シートに未保存の編集があります。再読込やOCR進捗更新では編集中の値を置き換えません。")).toBeVisible();

  await page.getByText("その他の確認・補正", { exact: true }).click();
  await page.getByRole("button", { name: "異常チェック" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(1);
  await expect(page.getByText("数量異常チェックを実行しました", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "確認して保存" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(3);

  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet/anomaly-review`, ifMatch: '"7"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet/review-confirm`, ifMatch: '"8"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet`, ifMatch: '"9"' },
  ]);
});

test("workflow-v2 auto-edit completion advances only the matching sheet input revision", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await firstQuantity.fill("123");
  await page.getByText("その他の確認・補正", {exact:true}).click();
  await page.getByRole("button", { name: "AI自動補正を提案" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(1);
  await expect(page.getByText("AI自動編集の候補を作成しました", {exact: true})).toBeVisible();
  await page.getByRole("button", { name: "確認して保存" }).click();
  await expect.poll(() => mounted.getWorkflowMutationHeaders().length).toBe(4);
  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet/auto-edit`, ifMatch: '"7"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet/anomaly-review`, ifMatch: '"9"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet/review-confirm`, ifMatch: '"10"' },
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet`, ifMatch: '"11"' },
  ]);
});

test("workflow-v2 keeps edits made during its own AI job and saves on the returned revision", async ({ page }) => {
  let done = false;
  const mounted = await mountWorkflowV2SheetPage(page, {autoEditIsDone: () => done});
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await page.getByText("その他の確認・補正", {exact:true}).click();
  await page.getByRole("button", {name: "AI自動補正を提案"}).click();
  await expect(page.getByText("AI自動編集を開始しました", {exact: true})).toBeVisible();
  await expect.poll(() => Object.keys(mounted.requestCounts).some(key =>
    key.startsWith("GET ") && key.endsWith(`/orders/${mounted.orderId}/workflow-v2/sheet/auto-edit/AUTO-E2E-001`))).toBe(true);
  expect(mounted.getWorkflowMutationHeaders()).toHaveLength(1);
  await firstQuantity.fill("123");
  await page.getByRole("button", {name: "異常チェック"}).click();
  await expect(page.getByText(/AI自動編集を実行中です。入力は保持しています/)).toBeVisible();
  expect(mounted.getWorkflowMutationHeaders()).toHaveLength(1);

  done = true;
  await page.getByRole("button", {name: "異常チェック"}).click();
  await expect(page.getByText("数量異常チェックを実行しました", {exact: true})).toBeVisible();
  await expect(firstQuantity).toHaveValue("123");
  await page.getByRole("button", {name: "確認して保存"}).click();
  await expect(page.getByText("出力確認を作成しました", {exact: true})).toBeVisible();
  expect(mounted.getWorkflowMutationHeaders().map(({ifMatch}) => ifMatch)).toEqual(['"7"', '"9"', '"10"', '"11"']);
  expect(mounted.getSavePayload().sheet.rows[0][3]).toBe("123");
  await page.reload();
  await openWorkflowNavigation(page);
  await page.getByRole("button", {name:/Step2.*注文確認/}).click();
  await expect(firstQuantity).toHaveValue("123");
});

test("workflow-v2 preserves local input and compares the latest saved cells on a real conflict", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  let writes = 0;
  await page.route(`**/orders/${mounted.orderId}/workflow-v2/sheet/anomaly-review`, async (route) => {
    writes++;
    expect(route.request().headers()["if-match"]).toBe('"7"');
    mounted.workflow.revision = 8;
    mounted.workflow.saved_sheet_id = "SHEET-ANOTHER-OPERATOR";
    mounted.sheet.rows[0][3] = "456";
    await route.fulfill({status: 409, json: {detail: {error: "workflow_revision_conflict"}}});
  });
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await firstQuantity.fill("123");
  await page.getByText("その他の確認・補正", { exact: true }).click();
  await page.getByRole("button", {name: "異常チェック"}).click();
  const diff = page.getByRole("region", {name: "編集中と最新保存の差分"});
  await expect(diff).toContainText("最新版 8");
  await expect(diff).toContainText("1行目 常食：編集中「123」／最新保存「456」");
  await expect(firstQuantity).toHaveValue("123");
  expect(writes).toBe(1);
});

test("workflow-v2 does not silently replace a newer saved sheet when saving with a stale revision", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await expect(firstQuantity).toHaveValue("1");
  mounted.workflow.revision = 8;
  mounted.workflow.saved_sheet_id = "SHEET-ANOTHER-OPERATOR";
  mounted.sheet.rows[0][3] = "456";
  await page.getByRole("button", {name: "確認して保存"}).click();
  await expect(page.getByRole("region", {name: "編集中と最新保存の差分"})).toContainText("最新保存「456」");
  await expect(firstQuantity).toHaveValue("1");
  expect(mounted.getWorkflowMutationHeaders()).toEqual([
    { path: `/api/orders/${mounted.orderId}/workflow-v2/sheet`, ifMatch: '"7"' },
  ]);
  expect(mounted.sheet.rows[0][3]).toBe("456");
  expect(mounted.workflow.saved_sheet_id).toBe("SHEET-ANOTHER-OPERATOR");
});

test("workflow-v2 lets operators resolve a blocked output cell without inventing zero", async ({ page }) => {
  const mounted = await mountWorkflowV2SheetPage(page, {quantityPending: true, workflowState: "sheet_saved"});
  await page.route(`**/orders/${mounted.orderId}/workflow-v2/bagging`, async (route) => {
    if (!mounted.sheet.quantity_ocr_review[0].confirmed_blank) {
      await route.fulfill({status: 400, json: {detail: "sheet_quantity_review_required"}});
      return;
    }
    expect(route.request().headers()["if-match"]).toBe(`"${mounted.workflow.revision}"`);
    mounted.workflow.revision++;
    await route.fulfill({status: 200, json: {workflow: mounted.workflow}});
  });
  await page.getByRole("button", {name: "出力確認を作成"}).click();
  await page.getByRole("button", {name: "最初の要確認セルへ"}).click();
  const firstQuantity = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await expect(firstQuantity).toBeFocused();
  await expect(firstQuantity).toHaveValue("");
  await expect(firstQuantity).not.toHaveAttribute("placeholder", "未確定");
  await page.getByRole("button", {name: "原本を見る"}).click();
  await expect(page.locator('[aria-label="注文確認の原本表示"]').getByRole("button", {name: "原本PDF"})).toHaveAttribute("aria-pressed", "true");
  await page.getByRole("button", {name: "空欄として確定"}).click();
  await page.getByText("その他の確認・補正", { exact: true }).click();
  await page.getByRole("button", {name: "異常チェック"}).click();
  await expect(page.getByText("数量異常チェックを実行しました", {exact: true})).toBeVisible();
  await page.getByRole("button", {name: "確認して保存"}).click();
  await expect(page.getByText("出力確認を作成しました", {exact: true})).toBeVisible();
  expect(mounted.getSavePayload().sheet.quantity_ocr_review).toEqual([
    {row_index: 0, col_index: 3, field: "qty.regular", raw_text: "OCR-DASH", confirmed_blank: true},
  ]);
  expect(mounted.getSavePayload().sheet.rows[0][3]).toBe("");
  await page.reload();
  await openWorkflowNavigation(page);
  await page.getByRole("button", {name: /Step2.*注文確認/}).click();
  await expect(firstQuantity).toHaveValue("");
  await expect(page.getByRole("button", {name: "空欄として確定"})).toHaveCount(0);
});

test("a failed review never saves or creates bags and keeps the typed value", async ({page}) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  const input = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await input.fill("123");
  await page.route("**/workflow-v2/sheet/review-confirm", route =>
    route.fulfill({status: 500, json: {detail: "review unavailable"}}));
  await expect(page.getByText("数量異常チェックを実行しました", {exact:true})).toBeVisible();
  await page.getByRole("button", {name:"確認して保存"}).click();
  await expect(page.getByText(/review unavailable|sheet review confirm に失敗/).first()).toBeVisible();
  await expect(input).toHaveValue("123");
  expect(mounted.getSavePayload()).toBeNull();
  expect(mounted.workflow.bagging_result_id).toBeNull();
});

test("one confirmation saves and creates bags once without leaving the order or finalizing it", async ({page}) => {
  const mounted = await mountWorkflowV2SheetPage(page);
  const originalUrl = page.url();
  const input = page.locator('[data-sheet-row="0"][data-sheet-col="3"]');
  await input.fill("0");
  await expect(page.getByText("数量異常チェックを実行しました", {exact:true})).toBeVisible();
  await expect(page.locator(".workflow-navigation")).not.toHaveAttribute("open", "");
  await page.getByRole("button", {name:"確認して保存"}).click();
  await expect(page.getByRole("button", {name:"確定して一覧にもどる"})).toBeEnabled();
  expect(page.url()).toBe(originalUrl);
  expect(mounted.getSavePayload().sheet.rows[0][3]).toBe("0");
  const base = "/api/orders/" + mounted.orderId + "/workflow-v2/";
  expect(mounted.requestCounts["POST " + base + "sheet/review-confirm"]).toBe(1);
  expect(mounted.requestCounts["PUT " + base + "sheet"]).toBe(1);
  expect(mounted.requestCounts["POST " + base + "bagging"]).toBe(1);
  expect(mounted.requestCounts["POST " + base + "confirm"] ?? 0).toBe(0);
});

test("desktop review fits the full FAX and last sheet cell after resizing", async ({page}) => {
  await mountWorkflowV2SheetPage(page);
  const image = page.locator(".step3-overlay-image");
  const cell = page.locator("table.sheet-table tr:last-child td:last-child").last();
  await expect(image).toBeVisible();
  for (const [width,height] of [[1366,768],[1280,800],[1920,1080],[1440,960]]) {
    await page.setViewportSize({width,height});
    await expect(image).toBeInViewport({ratio: 1});
    await expect(cell).toBeInViewport({ratio: 1});
  }
});
