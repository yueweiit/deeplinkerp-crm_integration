// Run with node --test and Playwright against an isolated Desk site. Supply STATEMENT_QA_URL,
// STATEMENT_QA_USER and STATEMENT_QA_PASSWORD. The two financial RPCs use fixtures.
const assert = require("node:assert/strict");
const { test } = require("node:test");

const settings = process.env;
const base = settings.STATEMENT_QA_URL;
const enabled = Boolean(
  base && settings.STATEMENT_QA_USER && settings.STATEMENT_QA_PASSWORD
);
const records = Array.from({ length: 29 }, (_, i) => {
  const name = "QA-" + String(i).padStart(2, "0");
  return {
    name,
    customer: name,
    customer_name: name,
    currency: i % 2 ? "USD" : "MXN",
    status: "Issued",
    modified: i,
    actual_due: i,
    outstanding: i,
    overdue: 0,
    unbilled: i,
    advance: 0,
  };
});
// Distinct server values make a current-page sum, a coerced null, or currency rounding visible.
const totals = [
  {
    currency: "MXN",
    precision: 3,
    actual_due: 8100.125,
    outstanding: 7200.125,
    overdue: 0,
    unbilled: 1923,
    advance: 0,
  },
  {
    currency: "USD",
    precision: 2,
    actual_due: null,
    outstanding: null,
    overdue: 0,
    unbilled: 580,
    advance: 0,
  },
];
const argsOf = (request) => new URLSearchParams(request.postData());
const getKey = (request) => argsOf(request).get("sort_by");
const getDirection = (request) => argsOf(request).get("sort_order");

test(
  "Desk preserves global currency totals, the newest sort, keyboard focus and card layout",
  { skip: !enabled },
  async () => {
    const { chromium } = require("playwright");
    const width = Number(settings.STATEMENT_QA_WIDTH || 1440),
      mobile = width < 500;
    const browser = await chromium.launch({
      headless: true,
      channel: settings.STATEMENT_QA_BROWSER || undefined,
    });
    try {
      const ctx = await browser.newContext({
        viewport: { width, height: 900 },
        isMobile: mobile,
        hasTouch: mobile,
        extraHTTPHeaders: settings.STATEMENT_QA_SITE
          ? { "X-Frappe-Site-Name": settings.STATEMENT_QA_SITE }
          : {},
      });
      const login = await ctx.request.post(base + "/api/method/login", {
        form: {
          usr: settings.STATEMENT_QA_USER,
          pwd: settings.STATEMENT_QA_PASSWORD,
        },
      });
      assert.equal(login.status(), 200);
      const page = await ctx.newPage(),
        errors = [];
      page.on("pageerror", (e) => errors.push(e.message));
      let releaseOlder;
      const older = new Promise((resolve) => {
        releaseOlder = resolve;
      });
      const calls = [];
      await page.route(
        "**/api/method/crm_integration.crm_integration.**",
        async (route) => {
          const request = route.request(),
            statements = request.url().endsWith(".list_statements");
          if (!statements && !request.url().endsWith(".get_customer_balances"))
            return route.continue();
          const args = argsOf(request),
            key = getKey(request),
            dir = getDirection(request),
            start = Number(args.get("start"));
          calls.push({
            key,
            dir,
            start,
            activity: args.get("only_with_activity"),
          });
          if (!statements && key === "customer_name" && dir === "asc")
            await older;
          const sorted = [...records].sort(
            (a, b) =>
              (a[key] < b[key] ? -1 : a[key] > b[key] ? 1 : 0) *
              (dir === "desc" ? -1 : 1)
          );
          const rows = sorted.slice(start, start + 25);
          await route.fulfill({
            json: {
              message: statements
                ? { items: rows, total: sorted.length, totals }
                : {
                    rows,
                    count: sorted.length,
                    has_more: start + 25 < sorted.length,
                    next_start: start + 25,
                    totals,
                  },
            },
          });
        }
      );
      const wrapper = page.locator(".cs-desk");
      const company = settings.STATEMENT_QA_COMPANY || "QA";
      await page.goto(
        base +
          "/desk/customer-statements/statements/" +
          encodeURIComponent(company)
      );
      const archive = wrapper.locator(".cs-statement-table");
      await archive.locator("tfoot").waitFor();
      if (
        await page
          .locator(".body-sidebar-container.expanded .overlay:visible")
          .count()
      )
        await page.mouse.click(width - 12, 208);
      const values = (el) =>
        el.locator("tfoot td.cs-money .cs-value").allTextContents();
      const rounded = await page.evaluate(() =>
        window.format_number(7200.125, null, 3)
      );
      const unknown = await page.evaluate(() =>
        __("Not verified", null, "Customer Account Statement")
      );
      assert.equal(await archive.getByRole("rowheader").count(), 2);
      const archiveTotals = await values(archive);
      assert.equal(archiveTotals.length, 8);
      assert.equal(archiveTotals[0], rounded);
      assert.equal(archiveTotals[4], unknown);
      const rootFoot = archive.locator('tfoot th[scope="row"]').first();
      if (mobile)
        assert(
          await rootFoot.evaluate(
            (e) => e.clientWidth > 100 && e.clientHeight < 75
          )
        );
      const waitRows = (selector, amount) =>
        page.waitForFunction(
          ({ selector, amount }) =>
            document.querySelectorAll(selector + " tbody tr").length === amount,
          { selector, amount }
        );
      await wrapper.locator('[data-action="next"]').click();
      await waitRows(".cs-statement-table", 4);
      assert.deepEqual(await values(archive), archiveTotals);
      await wrapper.locator('.cs-tabs [data-key="balances"]').click();
      const balances = wrapper.locator(".cs-balance-table");
      await waitRows(".cs-balance-table", 25);
      const balanceTotals = await values(balances);
      assert.equal(balanceTotals.length, 10);
      assert.equal(balanceTotals[1], rounded);
      assert.equal(balanceTotals[5], unknown);
      const column = balances.locator('th[aria-sort="descending"]');
      assert.equal(await column.count(), 1);
      const primary = await page.evaluate(() => __("Amount Still Due"));
      assert.equal(
        await balances
          .getByRole("columnheader", { name: primary, exact: true })
          .count(),
        1
      );
      assert.equal(await column.getAttribute("aria-label"), primary);
      await wrapper.locator('[data-action="next"]').click();
      await waitRows(".cs-balance-table", 4);
      assert.deepEqual(await values(balances), balanceTotals);
      const requests = (direction) =>
        page.waitForRequest(
          (req) =>
            req.url().endsWith(".get_customer_balances") &&
            getKey(req) === "customer_name" &&
            getDirection(req) === direction
        );
      const olderRequest = requests("asc");
      const selector = wrapper.locator('select[data-sort-select="sort-list"]'),
        head = balances.locator("thead [data-key=customer_name]");
      if (mobile) {
        await selector.focus();
        await selector.selectOption("customer_name");
      } else {
        await head.focus();
        await head.press("Enter");
      }
      await olderRequest;
      const control = mobile ? wrapper.locator(".cs-sort-direction") : head;
      const newerRequest = requests("desc");
      await control.focus();
      await control.press("Enter");
      await newerRequest;
      await page.waitForFunction(() =>
        document.querySelector(
          '.cs-balance-table th[aria-sort="descending"] [data-key=customer_name]'
        )
      );
      const priorResponse = page.waitForResponse(
        (res) =>
          res.url().endsWith(".get_customer_balances") &&
          getDirection(res.request()) === "asc"
      );
      releaseOlder();
      await (await priorResponse).finished();
      await waitRows(".cs-balance-table", 25);
      assert.equal(
        await balances.locator("tbody tr:first-child a").innerText(),
        "QA-28"
      );
      assert.equal(
        await control.evaluate((el) => el === document.activeElement),
        true
      );
      assert.deepEqual(await values(balances), balanceTotals);
      assert.deepEqual(
        calls.slice(-2).map(({ key, dir, start }) => [key, dir, start]),
        [
          ["customer_name", "asc", 0],
          ["customer_name", "desc", 0],
        ]
      );
      const activity = wrapper.locator(".cs-activity-filter input");
      const filtered = page.waitForResponse(
        (res) =>
          res.url().endsWith(".get_customer_balances") &&
          argsOf(res.request()).get("only_with_activity") === "1"
      );
      await activity.check();
      await filtered;
      await waitRows(".cs-balance-table", 25);
      assert.equal(calls.at(-1).key, "customer_name");
      assert.equal(calls.at(-1).dir, "desc");
      assert(await activity.isChecked());
      const layout = await balances.evaluate((el) => [
        el.clientWidth,
        el.scrollWidth,
        innerWidth,
        document.documentElement.scrollWidth,
      ]);
      assert.equal(layout[0], layout[1]);
      assert.equal(layout[2], layout[3]);
      assert.deepEqual(errors, []);
    } finally {
      await browser.close();
    }
  }
);
