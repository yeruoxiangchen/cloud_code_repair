/* Real browser, two model-generated patch versions and an external business assertion. */
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { execFileSync } = require("node:child_process");
const { randomUUID } = require("node:crypto");
const {
  base,
  dir,
  api,
  until,
  login,
  submitForm,
  launchBrowser,
} = require("./acceptance.cjs");
const report = { state: "running", checks: [] };
const save = () => fs.writeFileSync(path.join(dir, "review.json"), JSON.stringify(report, null, 2));
const helper = (args) =>
  execFileSync("python3", ["-B", path.join(__dirname, "acceptance_feedback.py"), ...args]);
async function finished(client, id, expected = "passed") {
  const data = await until(async () => {
    const r = await api(client, "GET", "tasks/" + id);
    assert.equal(r.status, 200);
    return ["queued", "running", "cancelling"].includes(r.value.state) ? null : r.value;
  }, 520);
  assert.equal(data.state, expected, JSON.stringify(data));
  return data;
}
async function openTask(client, id) {
  await client.page.locator('[data-task-id="' + id + '"]').click();
  await client.page.getByText("查看代码差异", { exact: true }).waitFor();
}
async function main() {
  const browser = await launchBrowser();
  try {
    const [a, b] = await Promise.all([login(browser, "alice"), login(browser, "bob")]);
    const p = a.page;
    const snippet = JSON.parse(helper(["paste"]).toString());
    await b.page.getByRole("button", { name: "新建任务" }).click();
    await b.page.getByRole("radio", { name: "粘贴代码" }).check();
    assert.equal(await b.page.locator("#self-test").isChecked(), true);
    assert.equal(await b.page.getByLabel("文件名", { exact: true }).inputValue(), "app.py");
    await b.page.locator("#paste-code").fill(snippet.code);
    await b.page.locator("#issue").fill("修复 app.py 中 resolve_timeout 的零值处理。仅 None 应使用默认值，显式传入 0 应保留为 0。");
    const sourceOnly = await submitForm(b);
    report.source_only_task = sourceOnly;
    await p.getByRole("button", { name: "新建任务" }).click();
    await p.getByRole("radio", { name: "粘贴代码" }).check();
    await p.getByLabel("文件名", { exact: true }).fill(snippet.filename);
    await p.getByLabel("Python 代码", { exact: true }).fill(snippet.code);
    await p.getByText("添加测试（可选）", { exact: true }).click();
    await p.getByLabel("unittest 测试代码 · test_timeout_config.py").fill(snippet.tests);
    await p.locator("#issue").fill(
      "Correct resolve_timeout in timeout_config.py. Only None should take the provided default. Explicit zero disables the timeout and must return zero. Preserve all other input values, including negatives for this first change. Keep the original tests. Run python3 -m unittest -v.",
    );
    const first = await submitForm(a);
    const project = (await api(a, "GET", "tasks/" + first)).value.project;
    const files = "projects/" + project + "/files";
    for (const [filename, contents] of [
      [snippet.filename, snippet.code],
      ["test_" + snippet.filename, snippet.tests],
    ]) {
      const found = await api(a, "GET", files + "?path=" + encodeURIComponent(filename));
      assert.equal(found.value.text, contents);
    }
    assert.equal((await api(b, "GET", files)).status, 404);
    report.v1 = first;
    save();
    const v1 = await finished(a, first);
    await openTask(a, first);
    await p.getByText("查看代码差异", { exact: true }).click();
    const line = p.locator('.diff-row.added[data-file="timeout_config.py"][data-side=new]').last();
    await line.click();
    const comment =
      "Reject any explicitly supplied negative timeout by raising ValueError. Preserve None, positive timeouts, and the previous fix that accepts zero. Keep existing tests intact and run them.";
    await p.locator(".review-form textarea").fill(comment);
    const selectedLine = Number(await line.getAttribute("data-line"));
    const invalid = await api(a, "POST", "tasks/" + first + "/revise", {
      file: "missing.py",
      line: 900,
      side: "new",
      comment,
      request_key: randomUUID(),
    });
    assert.equal(invalid.status, 400);
    const unauth = await a.request.post(base + "/runner/claim", {
      data: { instance: randomUUID().replaceAll("-", "") },
    });
    assert.equal(unauth.status(), 401);
    for (const [method, route] of [
      ["GET", "diff"],
      ["GET", "versions"],
      ["POST", "revise"],
      ["POST", "choose"],
    ]) {
      assert.equal(
        (
          await api(
            b,
            method,
            "tasks/" + first + "/" + route,
            method === "POST" ? { comment, request_key: randomUUID() } : undefined,
          )
        ).status,
        404,
      );
    }
    const req = p.waitForResponse(
      (r) => r.url().endsWith("/revise") && r.request().method() === "POST",
    );
    await p.getByRole("button", { name: "提交修订" }).click();
    const res = await req;
    assert.equal(res.status(), 201);
    const second = (await res.json()).id;
    report.v2 = second;
    save();
    const d = await finished(a, second);
    assert.equal(d.base, first);
    assert.equal(d.feedback.line, selectedLine);
    assert.equal(d.feedback.comment, comment);
    await openTask(a, second);
    if (["review", "full"].includes(d.verification.context?.policy) &&
        v1.verification.self_test?.status === "reproduced") {
      assert.equal(d.verification.parent_regression.passed, true);
      assert.ok(d.verification.parent_regression.checks > 0);
      await p.getByText(/^父版冻结用例 · .* · 通过$/).waitFor();
      report.parent_regression = d.verification.parent_regression;
    }
    await p.getByText("对比两个版本", { exact: true }).click();
    for (const n of [1, 2]) await p.locator('[data-compare-version="' + n + '"] summary').waitFor();
    await p.locator('[data-choose="2"]').click();
    await p.getByRole("button", { name: "V2 · 已采用", exact: true }).waitFor();
    await p.reload();
    await openTask(a, second);
    await p.getByRole("button", { name: "V2 · 已采用", exact: true }).waitFor();
    await p.getByText("对比两个版本", { exact: true }).click();
    await p.locator('[data-compare-version="2"] summary').waitFor();
    await p.locator(".comparison").scrollIntoViewIfNeeded();
    await p.screenshot({ path: path.join(dir, "version-review.png") });
    await p.getByRole("button", { name: "V1", exact: true }).click();
    await p.locator('[data-choose="1"]').click();
    await p.getByRole("button", { name: "V1 · 已采用", exact: true }).waitFor();
    const versions = (await api(a, "GET", "tasks/" + second + "/versions")).value;
    assert.deepEqual(
      versions.filter((x) => x.chosen).map((x) => x.task),
      [first],
    );
    for (const [name, id] of [
      ["v1", first],
      ["v2", second],
    ]) {
      const patch = await api(a, "GET", "tasks/" + id + "/patch");
      assert.equal(patch.status, 200);
      fs.writeFileSync(path.join(dir, name + ".patch"), patch.value);
    }
    report.independent = JSON.parse(helper([dir]).toString());
    const withoutTests = await finished(b, sourceOnly);
    assert.equal(withoutTests.verification.before.count, 0);
    assert.equal(withoutTests.verification.self_test.status, "reproduced");
    assert.ok(withoutTests.verification.reproduction_before.failures > 0);
    assert.equal(withoutTests.verification.reproduction_after.exit, 0);
    const sourceOnlyFiles = await api(b, "GET", "projects/" + withoutTests.project + "/files");
    assert.deepEqual(sourceOnlyFiles.value, ["app.py"]);
    const patch = await api(b, "GET", "tasks/" + sourceOnly + "/patch");
    assert.equal(patch.status, 200);
    fs.writeFileSync(path.join(dir, "source-only.patch"), patch.value);
    report.source_only = JSON.parse(helper(["source-only", dir]).toString());
    report.checks = [
      "网页直接粘贴源码、测试和要求并一次提交，回读两个原始文件一致，其他账号无法读取",
      "仅粘贴 app.py 自动生成并冻结复现用例，修前断言失败、修后通过，另过三项外部断言",
      "浏览器选中真实差异行，反馈绑定文件、旧/新侧、行号与父版",
      "错误行、跨账号修订/选择/查看、浏览器账号访问 Runner 均被拒绝",
      "网页并排查看两版补丁与测试，采用版本经过刷新保留并可切换",
      "两份累计补丁均独立应用到原始源码，V2 同时通过显式零值及负值反馈断言",
    ];
    report.state = "passed";
    save();
    console.log(report);
  } catch (e) {
    report.state = "failed";
    report.error = e.message;
    save();
    throw e;
  } finally {
    await browser.close();
  }
}
main().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
