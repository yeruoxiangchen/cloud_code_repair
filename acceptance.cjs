/* Chromium and a real model: see README for the separate acceptance runtime. */
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const { chromium } = require(
  process.env.REPAIR_PLAYWRIGHT || "/data/zjr/camcat_studio/web/node_modules/playwright",
);

const dir = path.resolve(process.argv[2]);
const dataDir = path.join(dir, "platform");
const serverDir = fs.readFileSync(path.join(dataDir, "latest-run"), "utf8").trim();
const runtime = JSON.parse(fs.readFileSync(path.join(serverDir, "runtime.json")));
const base = "http://127.0.0.1:" + runtime.port;
const modelURL = "http://127.0.0.1:" + runtime.model_port;
const zip = execFileSync(
  "python3",
  [
    "-B",
    "-c",
    "from repair_snapshot import example_blob; import sys; sys.stdout.buffer.write(example_blob())",
  ],
  { cwd: __dirname },
);
const report = {
  state: "running",
  runtime,
  checks: [],
  tasks: {},
  peak_model_slots: 0,
  two_slot_samples: [],
};
const save = () =>
  fs.writeFileSync(path.join(dir, "acceptance.json"), JSON.stringify(report, null, 2));
const check = (label) => {
  report.checks.push(label);
  save();
  console.log(label);
};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function until(operation, seconds = 120) {
  const deadline = Date.now() + seconds * 1000;
  while (Date.now() < deadline) {
    const result = await operation();
    if (result) return result;
    await sleep(220);
  }
  throw Error("timed out waiting for " + operation.toString().slice(0, 110));
}
async function api(client, method, route, data) {
  const response = await client.request.fetch(base + "/api/" + route, {
    method,
    data,
    headers: { "X-Workbench": "1" },
  });
  const text = await response.text();
  let value;
  try {
    value = JSON.parse(text);
  } catch {
    value = text;
  }
  return { status: response.status(), value };
}
async function login(browser, name) {
  const context = await browser.newContext({
    viewport: { width: 1360, height: 850 },
    locale: "zh-CN",
  });
  const page = await context.newPage();
  await page.goto(base);
  await page.locator("#username").fill(name);
  await page
    .locator("#password")
    .fill(fs.readFileSync(path.join(dataDir, "accounts", name + ".password"), "utf8").trim());
  await page.locator("#login .primary").click();
  await page.locator("#desk").waitFor({ state: "visible" });
  assert.equal(await page.locator("#identity").innerText(), name);
  return { request: context.request, page, context, name };
}
async function importProject(
  client,
  archive = zip,
  projectName = "receipts-" + client.name,
  file = "usage.py",
  marker = "def billed_tokens",
) {
  const p = client.page;
  await p.locator("#nav-projects").click();
  await p.locator("#open-import").click();
  await p.locator("#zip").setInputFiles({
    name: projectName + ".zip",
    mimeType: "application/zip",
    buffer: archive,
  });
  const created = p.waitForResponse(
    (x) => x.request().method() === "POST" && x.url().includes("/api/projects?"),
  );
  await p.locator("#import .primary").click();
  const r = await created;
  assert.equal(r.status(), 201);
  const result = await r.json();
  await p.locator("#import-dialog").waitFor({ state: "hidden" });
  await p.locator("#file").selectOption(file);
  await p.waitForFunction((m) => document.querySelector("#source").textContent.includes(m), marker);
  await p.locator("#nav-tasks").click();
  return result.id;
}
async function prepareForm(client, id, issue) {
  await client.page.locator("#open-new").click();
  await client.page.locator("#project").selectOption(id);
  await client.page.locator("#issue").fill(issue);
}
async function submitForm(client) {
  const result = client.page.waitForResponse(
    (r) => r.request().method() === "POST" && new URL(r.url()).pathname === "/api/tasks",
  );
  await client.page.locator("#new-task .primary").click();
  const r = await result;
  assert.equal(r.status(), 201);
  return (await r.json()).id;
}
async function launchBrowser() {
  const browserEnv = { ...process.env };
  const fontPath = "/data/zjr/camcat_studio/tools/fonts";
  if (fs.existsSync(path.join(fontPath, "NotoSansCJKsc-Regular.otf"))) {
    const config = path.join(dir, "fontconfig.conf");
    fs.writeFileSync(
      config,
      '<?xml version="1.0"?><fontconfig><include>/etc/fonts/fonts.conf</include><dir>' +
        fontPath +
        "</dir><cachedir>" +
        dir +
        "/font-cache</cachedir></fontconfig>",
    );
    browserEnv.FONTCONFIG_FILE = config;
  }
  return chromium.launch({
    executablePath:
      process.env.REPAIR_CHROMIUM ||
      "/data/zjr/camcat_studio/cache/playwright/chromium_headless_shell-1228/chrome-headless-shell-linux64/chrome-headless-shell",
    args: ["--no-proxy-server"],
    env: browserEnv,
  });
}
async function main() {
  const secret = fs.readFileSync(path.join(serverDir, "model.key"), "utf8").trim();
  const browser = await launchBrowser();
  let monitoring = false,
    monitor;
  try {
    const unauth = await browser.newContext();
    assert.equal((await api(unauth, "GET", "tasks")).status, 401);
    await unauth.close();
    const [a, b] = await Promise.all([login(browser, "alice"), login(browser, "bob")]);
    const [pa, pb] = await Promise.all([importProject(a), importProject(b)]);
    assert.notEqual(pa, pb);
    const mine = (await api(a, "GET", "projects")).value.map((x) => x.id);
    assert(mine.includes(pa) && !mine.includes(pb));
    for (const [client, foreign] of [
      [a, pb],
      [b, pa],
    ]) {
      for (const suffix of ["/files", "/files?path=usage.py"])
        assert.equal((await api(client, "GET", "projects/" + foreign + suffix)).status, 404);
    }
    check("两个独立浏览器登录，分别导入相同源码，项目及文件仅归各自账号");
    const common =
      "Fix duplicate billing in usage.py: charge only the first receipt for each request_id, retaining distinct requests with equal amounts. ";
    const ia =
      common +
      "For Alice's accounting policy, negative amounts are valid credits: preserve their sign. Keep the public tests unchanged and run python3 -m unittest -v.";
    const ib =
      common +
      "For Bob's policy, ANY negative token amount is invalid and must raise ValueError, including on a repeated ID. Keep the public tests unchanged and run python3 -m unittest -v.";
    await Promise.all([prepareForm(a, pa, ia), prepareForm(b, pb, ib)]);
    monitoring = true;
    monitor = (async () => {
      while (monitoring) {
        try {
          const r = await fetch(modelURL + "/slots", {
            headers: { Authorization: "Bearer " + secret },
            signal: AbortSignal.timeout(1800),
          });
          const slots = (await r.json()).filter((s) => s.is_processing).map((s) => s.id);
          report.peak_model_slots = Math.max(slots.length, report.peak_model_slots);
          if (slots.length >= 2) report.two_slot_samples.push({ time: Date.now() / 1000, slots });
        } catch {}
        await sleep(150);
      }
    })();
    const [ta, tb] = await Promise.all([submitForm(a), submitForm(b)]);
    report.tasks.alice = ta;
    report.tasks.bob = tb;
    save();
    const detail = (c, id) =>
      api(c, "GET", "tasks/" + id).then((r) => {
        assert.equal(r.status, 200);
        return r.value;
      });
    await until(async () => {
      const xs = await Promise.all([detail(a, ta), detail(b, tb)]);
      return xs.every((x) => x.state === "running");
    });
    check("两个账号的修复任务同时处于执行中");
    for (const [client, foreign] of [
      [a, tb],
      [b, ta],
    ]) {
      for (const suffix of ["", "/events", "/events?format=json", "/patch"])
        assert.equal((await api(client, "GET", "tasks/" + foreign + suffix)).status, 404);
      for (const op of ["cancel", "retry"])
        assert.equal(
          (await api(client, "POST", "tasks/" + foreign + "/" + op, { request_key: randomUUID() }))
            .status,
          404,
        );
      assert(!(await api(client, "GET", "tasks")).value.some((t) => t.id === foreign));
    }
    check("跨账号任务列表、详情、实时日志、历史、补丁、取消和重试均按归属过滤");
    const queued = {
      project: pa,
      issue: "Please check the existing unittest tests.",
      request_key: randomUUID(),
    };
    const first = await api(a, "POST", "tasks", queued);
    assert.equal(first.status, 201);
    const tc = first.value.id;
    assert.equal((await api(a, "POST", "tasks", queued)).value.id, tc);
    assert.equal((await detail(a, tc)).state, "queued");
    assert.equal((await api(a, "POST", "tasks/" + tc + "/cancel")).value.state, "cancelled");
    assert.equal((await detail(a, tc)).started, null);
    const retried = await api(a, "POST", "tasks/" + tc + "/retry", { request_key: randomUUID() });
    assert.equal(retried.status, 201);
    const next = retried.value.id;
    assert.notEqual(next, tc);
    assert.equal((await detail(a, next)).parent, tc);
    assert.equal((await detail(a, next)).state, "queued");
    report.tasks.cancelled_queued = tc;
    report.tasks.retried = next;
    check("执行位满时排队；重复提交只创建一次；支持队列取消和从原始代码重试");
    // Close the only tab for Alice. The independent browser context retains its login cookie.
    await a.page.close();
    const doneStates = new Set(["passed", "failed", "review", "interrupted", "cancelled"]);
    let stopped = false;
    const [ra, rb] = await until(async () => {
      const [x, y, n] = await Promise.all([detail(a, ta), detail(b, tb), detail(a, next)]);
      if (n.state === "running" && !stopped) {
        const hist = (await api(a, "GET", "tasks/" + next + "/events?format=json")).value;
        if (hist.some((e) => e.kind === "agent")) {
          await api(a, "POST", "tasks/" + next + "/cancel");
          stopped = true;
        }
      }
      if (
        doneStates.has(x.state) &&
        doneStates.has(y.state) &&
        stopped &&
        (await detail(a, next)).state === "cancelled"
      )
        return [x, y];
      return null;
    }, 410);
    report.outcomes = { alice: ra, bob: rb };
    save();
    assert.equal(ra.state, "passed", JSON.stringify(ra));
    assert.equal(rb.state, "passed", JSON.stringify(rb));
    check("空位自动接手已重试的任务；运行中的 OpenCode 可以独立取消");
    for (const [c, id, name] of [
      [a, ta, "alice"],
      [b, tb, "bob"],
    ]) {
      const patch = await api(c, "GET", "tasks/" + id + "/patch");
      assert.equal(patch.status, 200);
      fs.writeFileSync(path.join(dir, name + ".patch"), patch.value);
      const other = c === a ? b : a;
      assert.equal((await api(other, "GET", "tasks/" + id + "/patch")).status, 404);
    }
    assert.notEqual(
      fs.readFileSync(path.join(dir, "alice.patch"), "utf8"),
      fs.readFileSync(path.join(dir, "bob.patch"), "utf8"),
    );
    const page = await a.context.newPage();
    await page.goto(base);
    await page.locator("#desk").waitFor({ state: "visible" });
    await page.locator('[data-task-id="' + ta + '"]').click();
    await page.getByRole("link", { name: "下载补丁" }).waitFor();
    await page.getByText("查看代码差异", { exact: true }).click();
    await page.getByText("diff --git a/usage.py", { exact: false }).first().waitFor();
    await page.getByText("查看代码差异", { exact: true }).click();
    await page.getByText("补丁回放测试", { exact: false }).first().waitFor();
    await page.screenshot({ path: path.join(dir, "alice-workbench.png") });
    check("关闭网页后后台完成；重新进入可见本人验收结果并下载不同补丁");
    monitoring = false;
    await monitor;
    report.state = "browser_passed";
    save();
    execFileSync("python3", ["-B", path.join(__dirname, "acceptance_replay.py"), dir], {
      stdio: "inherit",
    });
  } catch (e) {
    report.state = "failed";
    report.error = e.message;
    save();
    throw e;
  } finally {
    monitoring = false;
    if (monitor) await monitor;
    await browser.close();
  }
}
module.exports = {
  base,
  dir,
  api,
  until,
  login,
  importProject,
  prepareForm,
  submitForm,
  launchBrowser,
};
if (require.main === module)
  main().catch((e) => {
    console.error(e.message);
    process.exitCode = 1;
  });
