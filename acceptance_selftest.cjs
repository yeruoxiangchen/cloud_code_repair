/* Read a real completed task in Chromium and download its frozen test. */
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const { chromium } = require(process.env.REPAIR_PLAYWRIGHT || "/data/zjr/camcat_studio/web/node_modules/playwright");

async function main() {
  const [rootArg, port, task] = process.argv.slice(2);
  const root = path.resolve(rootArg);
  const browserEnv = { ...process.env };
  const fontPath = "/data/zjr/camcat_studio/tools/fonts";
  if (fs.existsSync(path.join(fontPath, "NotoSansCJKsc-Regular.otf"))) {
    const config = path.join(root, "fontconfig.conf");
    fs.writeFileSync(config, '<?xml version="1.0"?><fontconfig><include>/etc/fonts/fonts.conf</include><dir>'
      + fontPath + '</dir><cachedir>' + root + '/font-cache</cachedir></fontconfig>');
    browserEnv.FONTCONFIG_FILE = config;
  }
  const browser = await chromium.launch({
    executablePath: process.env.REPAIR_CHROMIUM || "/data/zjr/camcat_studio/cache/playwright/chromium_headless_shell-1228/chrome-headless-shell-linux64/chrome-headless-shell",
    args: ["--no-sandbox", "--no-proxy-server"], headless: true, env: browserEnv,
  });
  try {
    const context = await browser.newContext({ viewport: { width: 1360, height: 1000 }, acceptDownloads: true });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", error => errors.push(error.message));
    await page.goto("http://127.0.0.1:" + port);
    await page.locator("#username").fill("alice");
    await page.locator("#password").fill(fs.readFileSync(path.join(root, "platform/accounts/alice.password"), "utf8").trim());
    await page.locator("#login .primary").click();
    await page.locator("#desk").waitFor({ state: "visible" });
    await page.locator('[data-task-id="' + task + '"]').click();
    await page.getByRole("heading", { name: "自动复现测试", exact: true }).waitFor();
    await page.getByText("复现测试 · 修复后", { exact: false }).waitFor();
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: "下载复现测试", exact: true }).click();
    const file = await download;
    assert.equal(file.suggestedFilename(), "test_reproduction.py");
    const destination = path.join(root, "browser-test_reproduction.py");
    await file.saveAs(destination);
    const response = await context.request.get("http://127.0.0.1:" + port + "/api/tasks/" + task);
    const data = await response.json();
    assert.equal(fs.readFileSync(destination, "utf8"), data.verification.self_test.code);
    let supplements = 0;
    if (process.argv.includes("--quality")) {
      await page.getByRole("heading", { name: "覆盖率与变异测试反馈", exact: true }).waitFor();
      const quality = data.verification.test_quality;
      assert.ok(quality.supplements.length > 0);
      const denominator = quality.after.mutation.killed + quality.after.mutation.survived;
      await page.getByText(new RegExp("最终：.*采样变异检出 " + quality.after.mutation.killed + "/" + denominator)).waitFor();
      for (const test of quality.supplements) {
        const nextDownload = page.waitForEvent("download");
        await page.getByRole("button", { name: "下载 " + test.filename, exact: true }).click();
        const downloaded = await nextDownload;
        assert.equal(downloaded.suggestedFilename(), test.filename);
        const target = path.join(root, "browser-" + test.filename);
        await downloaded.saveAs(target);
        assert.equal(fs.readFileSync(target, "utf8"), test.code);
        supplements++;
      }
    }
    assert.deepEqual(errors, []);
    await page.locator("#detail").screenshot({ path: path.join(root, "selftest-browser.png") });
    fs.writeFileSync(path.join(root, "selftest-browser.json"), JSON.stringify({
      state: "passed", task, supplements_downloaded: supplements,
      checks: ["frozen-test result is visible", "download matches frozen test bytes", "no browser JavaScript errors",
               ...(supplements ? ["coverage/mutation metrics are visible", "supplement downloads match accepted test bytes"] : [])],
    }, null, 2));
    await context.close();
    console.log("Frozen test UI and download passed");
  } finally {
    await browser.close();
  }
}
main().catch(error => { console.error(error); process.exitCode = 1; });
