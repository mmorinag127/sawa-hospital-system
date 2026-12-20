import { expect, test } from "@playwright/test";

for (const latestResolved of [false, true]) {
  test(`Step4 uses latest saved candidate, resolved=${latestResolved}`, async ({ page }) => {
    const orderId = "ORD-OWNED-MENU-RECOVERY";
    const affected = [{ line_id: "latest-line", date: "2099-06-07", daypart: "朝食", menu_name: "Latest Dish",
      diet_type: "regular", area_id: "explicit-area", unresolved_fields: ["qty_per_serving"] }];
    const resolution = (resolved: boolean) => ({ status: resolved ? "resolved" : "unresolved",
      blocker: resolved ? null : "menu_amount_unresolved", affected_lines: resolved ? [] : affected });
    const posts: string[] = [];
    await page.addInitScript(() => {

      sessionStorage.setItem("sawa_server_session", "owned-headless-token");
    });
    await page.route("**/api/**", async (route) => {
      const requestUrl = new URL(route.request().url());
      const path = requestUrl.pathname;
      if (route.request().method() !== "GET") posts.push(path);
      let json: object = {};
      if (path.endsWith("/auth/me")) {
        json = { role: "admin", systems: ["hospital"], session_generation: "owned-headless-token" };
      } else if (path.endsWith(`/orders/${orderId}/workflow-v2/display`)) {
        json = {
          display_scope: requestUrl.searchParams.get("scope") === "initial" ? "output" : requestUrl.searchParams.get("scope"), loaded_sections: ["output"],
          order_header: { id: orderId, versions: [], menu_amount_resolution: resolution(!latestResolved) },
          workflow: { order_id: orderId, revision: 7, source: "workflow_v2",
            state: "output_review", headline: "Owned recovery loaded", blockers: [],
            saved_sheet_id: "owned-draft", output_bundle_id: "owned-bundle", menu_amount_resolution: resolution(latestResolved) },
          ocr_candidates: { order_id: orderId, results: [], workflow_state: "output_review", blockers: [],
            selected_ocr_result_id: null, candidate_template_version_id: null, hidden_template_mismatch_result_count: 0 },
        };
      } else if (path.endsWith(`/orders/${orderId}`)) {
        json = { id: orderId, versions: [], menu_amount_resolution: resolution(!latestResolved),
          lines: [{ menu_name: "Old Dish", quantity_original: 11, quantity_corrected: 13 }] };
      } else if (path.endsWith("/ocr-results")) {
        json = { results: [] };
      } else if (path.endsWith("/facilities")) {
        json = { source: "canonical_json", revision: "amount-facilities-1", facilities: [] };
      }
      await route.fulfill({ status: 200, json });
    });
    await page.goto(`/hospital/orders/${orderId}/workflow-v2`);
    await expect(page.getByText("Owned recovery loaded")).toBeVisible();
    const bagging = page.getByRole("button", { name: "出力確認を作成", exact: true });
    const confirm = page.getByRole("button", { name: "確定して一覧にもどる", exact: true });
    if (latestResolved) {
      await expect(bagging).toBeEnabled();
      await expect(confirm).toBeEnabled();
      await expect(page.locator(".notice.error").filter({ hasText: "月次メニューの一人量" })).toHaveCount(0);
      await expect(page.getByRole("link", { name: "メニューマスターで登録" })).toHaveCount(0);
    } else {
      await expect(bagging).toBeDisabled();
      await expect(confirm).toBeDisabled();
      const notice = page.locator(".notice.error").filter({ hasText: "月次メニューの一人量" });
      await expect(notice).toBeVisible();
      await expect(notice).toContainText("「メニューマスター」の「新規追加」で添え名を入力");
      await expect(notice).toContainText("注文を開き直し、「出力確認を作成」");
      await expect(notice).toContainText("要確認：1人前数量");
      await expect(notice).not.toContainText("qty_per_serving");
      await expect(page.getByText(/2099-06-07.*Latest Dish.*explicit-area/)).toBeVisible();
      await expect(notice.getByRole("link", { name: "月次メニュー(2099-06)で登録" })).toHaveAttribute("href", /\/menus\/2099-06$/);
      await expect(notice.getByRole("link", { name: "メニューマスターで登録" })).toHaveAttribute("href", /\/menu-masters$/);
      await expect(notice.getByRole("link", { name: "メニュールールで設定" })).toHaveAttribute("href", /\/menu-rules$/);
    }
    expect(posts).toEqual([]);
  });
}
