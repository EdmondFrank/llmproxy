import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import assert from "node:assert/strict";
// Resolves from the current package tree by default, or from a supplied package.json
// (for example an AiderDesk checkout) via LLMPROXY_PLAYWRIGHT_REQUIRE.
const require = createRequire(
  process.env.LLMPROXY_PLAYWRIGHT_REQUIRE || import.meta.url,
);
const { chromium } = require("playwright");
const browser = await chromium.launch({ channel: "chrome" });
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  const origin = process.argv[2];
  page.on("request", (r) => {
    if (!r.url().startsWith(origin + "/") && !r.url().startsWith("blob:"))
      errors.push("external");
  });
  await page.goto(origin + "/dashboard");
  await page.fill("#password", readFileSync(0, "utf8"));
  await page.click("#login button");
  await page.selectOption("#range", "all");
  await page.waitForSelector("#chart canvas");
  assert.match(await page.innerText("#cards"), /1,341/);
  await page.click("#theme");
  await page.selectOption("#source", "native");
  await page.waitForFunction(() =>
    document.querySelector("#cards").innerText.includes("1,326"),
  );
  await page.selectOption("#source", "");
  for (const name of [
    "Models",
    "Providers",
    "Clients",
    "Costs",
    "Migration",
    "Requests",
  ]) {
    await page.click(`nav button:text-is("${name}")`);
    await page.waitForFunction(
      (n) => document.querySelector("#heading").textContent === n,
      name,
    );
    await page.click("#columns button:first-of-type");
  }
  await page.click("#next");
  await page.waitForFunction(
    () => document.querySelector("#page").textContent === "2",
  );
  for (const fmt of ["csv", "json"]) {
    const [file] = await Promise.all([
      page.waitForEvent("download"),
      page.click("#" + fmt),
    ]);
    assert.equal(file.suggestedFilename(), "usage." + fmt);
  }
  await page.click('nav button:text-is("Logs")');
  await page.waitForFunction(
    () => document.querySelector("#rows").children.length === 50,
  );
  await page.selectOption("#outcome", "upstream_error");
  await page.waitForFunction(
    () =>
      document.querySelector("#rows").children.length === 1 &&
      document.querySelector("#rows").textContent.includes("503"),
  );
  await page.setViewportSize({ width: 390, height: 844 });
  await page.click('nav button:text-is("Overview")');
  await page.waitForSelector("#heat canvas");
  assert(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth,
    ),
  );
  await page.click("#logout");
  await page.waitForSelector("#login:visible");
  assert.deepEqual(errors, []);
} finally {
  await browser.close();
}
