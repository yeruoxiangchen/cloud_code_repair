"use strict";
const $ = (id) => document.getElementById(id);
const states = {
  queued: "排队中",
  running: "执行中",
  cancelling: "正在取消",
  passed: "验收通过",
  review: "待复核",
  failed: "执行失败",
  cancelled: "已取消",
  interrupted: "已中断",
};
const ongoing = new Set(["queued", "running", "cancelling"]);
const testStatuses = {
  passed: "通过", tests_failed: "用例失败", collection_error: "收集测试出错",
  dependency_error: "缺少依赖", no_tests: "未发现用例", timeout: "超时", runner_error: "执行异常",
};
let projects = [],
  tasks = [],
  selected,
  projectView,
  watch,
  refresh,
  focused,
  revision = 0;
const node = (tag, text, cls) => {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
};
const timestamp = (v) => (v ? new Date(v * 1000).toLocaleString("zh-CN", { hour12: false }) : "");
const requestKey = () =>
  Array.from(crypto.getRandomValues(new Uint8Array(16)), (n) =>
    n.toString(16).padStart(2, "0"),
  ).join("");
function badge(s) {
  return node("span", states[s] || s, "badge " + s);
}
async function api(path, options = {}) {
  const headers = { "X-Workbench": "1", ...options.headers };
  if (options.json) {
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(options.json);
  }
  const r = await fetch("/api/" + path, { ...options, headers, cache: "no-store" });
  if (!r.ok) {
    if (r.status === 401 && path !== "login" && !$("desk").hidden) location.reload();
    throw new Error((await r.json().catch(() => ({}))).error || "HTTP " + r.status);
  }
  return r.json();
}
function notice(err) {
  $("notice").textContent = err.message;
}
function tab(projectsTab) {
  $("tasks-view").hidden = projectsTab;
  $("projects-view").hidden = !projectsTab;
  for (const [name, active] of [
    ["nav-tasks", !projectsTab],
    ["nav-projects", projectsTab],
  ]) {
    if (active) $(name).setAttribute("aria-current", "page");
    else $(name).removeAttribute("aria-current");
  }
}
async function loadProjects() {
  projects = await api("projects");
  $("project").replaceChildren();
  $("projects").replaceChildren();
  for (const p of projects) {
    const opt = node("option", p.name);
    opt.value = p.id;
    $("project").append(opt);
    const b = node("button", undefined, "row");
    b.append(node("strong", p.name), node("small", p.sample ? "内置示例" : timestamp(p.created)));
    b.onclick = () => showProject(p).catch(notice);
    $("projects").append(b);
  }
}
async function showProject(p) {
  projectView = p.id;
  $("project").value = p.id;
  $("source-title").textContent = p.name;
  $("file").replaceChildren();
  $("source").textContent = "";
  const files = await api("projects/" + p.id + "/files");
  if (projectView !== p.id) return;
  for (const f of files) {
    const opt = node("option", f);
    opt.value = f;
    $("file").append(opt);
  }
  if (files.length) await showFile();
}
async function showFile() {
  const key = projectView,
    name = $("file").value;
  const data = await api("projects/" + key + "/files?path=" + encodeURIComponent(name));
  if (key === projectView && $("file").value === name) $("source").textContent = data.text;
}
function drawTasks() {
  const list = $("tasks");
  list.replaceChildren();
  if (!tasks.length) {
    list.append(node("p", "还没有修复任务", "empty"));
    return;
  }
  for (const t of tasks) {
    const b = node("button", undefined, "row" + (selected === t.id ? " selected" : ""));
    b.dataset.taskId = t.id;
    b.append(
      node("strong", (t.version > 1 ? "V" + t.version + " · " : "") + t.issue.split("\n")[0]),
      badge(t.state),
      node("small", "  " + timestamp(t.created)),
    );
    b.onclick = () => select(t.id).catch(notice);
    list.append(b);
  }
}
async function loadTasks() {
  tasks = await api("tasks");
  drawTasks();
}
function button(text, fn) {
  const b = node("button", text);
  b.onclick = async () => {
    b.disabled = true;
    try {
      await fn();
    } catch (e) {
      notice(e);
    } finally {
      b.disabled = false;
    }
  };
  return b;
}
function details(label, value) {
  const d = node("details");
  d.append(node("summary", label), node("pre", value));
  return d;
}
function reviewDiff(d) {
  const panel = node("details");
  panel.append(node("summary", "查看代码差异"));
  const code = node("div", undefined, "line-diff");
  const form = node("form", undefined, "review-form");
  const label = node("label", "行级反馈");
  const input = node("textarea");
  input.rows = 3;
  input.maxLength = 2000;
  input.required = true;
  label.append(input);
  const target = node("strong"),
    submit = node("button", "提交修订", "primary"),
    error = node("p", undefined, "form-error");
  form.append(target, label, submit, error);
  form.hidden = true;
  let anchor,
    requestId,
    activeLine,
    offset = 0,
    loading = false,
    loaded = false;
  function chooseLine(line, element) {
    if (activeLine) activeLine.removeAttribute("aria-pressed");
    anchor = line;
    activeLine = element;
    element.setAttribute("aria-pressed", "true");
    target.textContent =
      line.file + " · " + (line.side === "old" ? "旧" : "新") + "第 " + line.line + " 行";
    requestId = requestKey();
    form.hidden = false;
    input.focus();
  }
  input.oninput = () => {
    requestId = requestKey();
  };
  const more = button("继续显示差异", readPage);
  async function readPage() {
    if (loading || offset === null) return;
    loading = true;
    try {
      const page = await api("tasks/" + d.id + "/diff?offset=" + offset);
      for (const line of page.lines) {
        if (!line.file) {
          code.append(node("div", line.text, "diff-meta"));
          continue;
        }
        const b = node(
          "button",
          undefined,
          "diff-row " + (line.text[0] === "+" ? "added" : line.text[0] === "-" ? "removed" : ""),
        );
        b.type = "button";
        b.dataset.file = line.file;
        b.dataset.side = line.side;
        b.dataset.line = line.line;
        b.setAttribute(
          "aria-label",
          line.file + " " + line.side + " " + line.line + " " + line.text,
        );
        b.append(node("span", String(line.line), "line-number"), node("code", line.text));
        b.onclick = () => chooseLine(line, b);
        code.append(b);
      }
      offset = page.next;
      more.hidden = offset === null;
      loaded = true;
    } finally {
      loading = false;
    }
  }
  panel.append(
    node("p", "点击差异中的一行，可以让 Agent 继续修改这个版本。", "meta"),
    code,
    more,
    form,
  );
  panel.ontoggle = () => {
    if (panel.open && !loaded) readPage().catch(notice);
  };
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (!anchor) return;
    submit.disabled = true;
    error.textContent = "";
    try {
      const child = await api("tasks/" + d.id + "/revise", {
        method: "POST",
        json: {
          file: anchor.file,
          side: anchor.side,
          line: anchor.line,
          comment: input.value,
          request_key: requestId,
        },
      });
      await loadTasks();
      await select(child.id);
    } catch (err) {
      error.textContent = err.message;
    } finally {
      submit.disabled = false;
    }
  };
  return panel;
}

async function versionPanel(d) {
  const versions = await api("tasks/" + d.id + "/versions");
  const section = node("div", undefined, "versions");
  section.append(node("h3", "修复版本"));
  const links = node("div", undefined, "actions");
  section.append(links);
  for (const v of versions) {
    const b = button("V" + v.number + (v.chosen ? " · 已采用" : ""), () => select(v.task));
    b.dataset.version = v.number;
    b.disabled = d.id === v.task;
    links.append(b);
  }
  const current = versions.find((v) => v.task === d.id);
  if (current?.has_patch && !current.chosen) {
    const choose = button("采用 V" + current.number, async () => {
      await api("tasks/" + d.id + "/choose", { method: "POST" });
      await select(d.id);
    });
    choose.dataset.choose = current.number;
    links.append(choose);
  }
  if (d.feedback)
    section.append(
      node(
        "p",
        d.feedback.file +
          " · " +
          (d.feedback.side === "old" ? "旧" : "新") +
          "第 " +
          d.feedback.line +
          " 行 · " +
          d.feedback.comment,
        "review-note",
      ),
    );
  if (d.base && d.has_patch) {
    const compare = node("details");
    compare.className = "comparison";
    compare.append(node("summary", "对比两个版本"));
    compare.ontoggle = async () => {
      if (!compare.open || compare.dataset.loaded) return;
      compare.dataset.loaded = "1";
      const grid = node("div", undefined, "compare-grid");
      compare.append(grid);
      try {
        for (const id of [d.base, d.id]) {
          const version = versions.find((v) => v.task === id);
          const info = id === d.id ? d : await api("tasks/" + id);
          const patch = await fetch("/api/tasks/" + id + "/patch", { cache: "no-store" });
          if (!patch.ok) throw Error("读取版本失败");
          const column = node("section");
          column.dataset.compareVersion = version.number;
          column.append(
            node("h3", "V" + version.number),
            node("p", info.note, "meta"),
            node("pre", await patch.text()),
          );
          const test = info.verification?.after;
          if (test)
            column.append(
              details("回归测试 · " + test.count + " 项 · 退出码 " + test.exit, test.log),
            );
          grid.append(column);
        }
      } catch (err) {
        grid.remove();
        delete compare.dataset.loaded;
        notice(err);
      }
    };
    section.append(compare);
  }
  return section;
}
async function select(id) {
  const seq = ++revision;
  selected = id;
  drawTasks();
  if (watch) {
    watch.close();
    watch = null;
  }
  const d = await api("tasks/" + id);
  if (revision !== seq) return;
  focused = d;
  const card = $("detail");
  card.replaceChildren();
  const head = node("header");
  head.append(node("h2", "任务详情 · V" + d.version), badge(d.state));
  card.append(head);
  card.append(
    node(
      "p",
      (projects.find((p) => p.id === d.project)?.name || "项目") + " · " + timestamp(d.created),
      "meta",
    ),
  );
  card.append(node("h3", "问题描述"), node("p", d.issue, "prompt"));
  const actions = node("div", undefined, "actions");
  if (ongoing.has(d.state)) {
    if (d.state !== "cancelling")
      actions.append(
        button("取消任务", async () => {
          await api("tasks/" + id + "/cancel", { method: "POST" });
          await loadTasks();
          await select(id);
        }),
      );
  } else {
    actions.append(
      button("重新运行", async () => {
        const t = await api("tasks/" + id + "/retry", {
          method: "POST",
          json: { request_key: requestKey() },
        });
        await loadTasks();
        await select(t.id);
      }),
    );
    if (d.has_patch) {
      const a = node("a", "下载补丁");
      a.href = "/api/tasks/" + id + "/patch";
      a.download = "repair-" + id.slice(0, 12) + ".patch";
      actions.append(a);
    }
  }
  card.append(actions, node("h3", "执行日志"));
  const log = node("div", undefined, "log");
  card.append(log);
  let lastSeq = 0;
  function append(e) {
    if (e.seq <= lastSeq) return;
    lastSeq = e.seq;
    const p = node("p");
    p.append(
      node("time", new Date(e.at * 1000).toLocaleTimeString("zh-CN")),
      document.createTextNode(e.body),
    );
    log.append(p);
  }
  const history = await api("tasks/" + id + "/events?format=json");
  if (revision !== seq) return;
  for (const e of history) append(e);
  if (d.note) card.append(node("h3", "验收结果"), node("p", d.note, "answer"));
  if (d.has_patch) card.append(reviewDiff(d));
  const versions = await versionPanel(d);
  if (revision !== seq) return;
  card.append(versions);
  if (d.attempts.length)
    card.append(
      node("p", d.attempts.map((a) => "第 " + a.number + " 次 · " + a.runner).join(" / "), "meta"),
    );
  for (const [k, label] of [
    ["before", "修复前测试"],
    ["parent_before", "所选父版测试"],
    ["after", "补丁回放测试"],
  ]) {
    const v = d.verification?.[k];
    if (v) card.append(details([label, v.framework, testStatuses[v.status], v.count + " 项",
                                "退出码 " + v.exit].filter(Boolean).join(" · "), v.log));
  }
  const inherited = d.verification?.parent_regression;
  if (inherited) {
    const label = "父版冻结用例 · " + inherited.checks + " 项";
    const verdict = !inherited.complete ? "回放材料不完整" : inherited.passed === null
      ? "无已归档用例" : inherited.passed ? "通过" : "需复核";
    card.append(details(label + " · " + verdict, inherited.result?.log || verdict));
  }
  const selfTest = d.verification?.self_test;
  if (selfTest && selfTest.status !== "disabled") {
    card.append(node("h3", "自动复现测试"), node("p", selfTest.status === "reproduced"
      ? "已在起始版本复现故障，用例已冻结；修复前后结果见下方" : "未获得有效故障复现用例，按原有测试验收"));
    if (selfTest.code) {
      card.append(details("冻结用例", selfTest.code), button("下载复现测试", () => {
        const url = URL.createObjectURL(new Blob([selfTest.code], { type: "text/x-python;charset=utf-8" }));
        const link = node("a");
        link.href = url;
        link.download = "test_reproduction.py";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }));
    }
    for (const [key, label] of [["reproduction_before", "复现测试 · 修复前"], ["reproduction_after", "复现测试 · 修复后"]]) {
      const check = d.verification[key];
      if (check) card.append(details(label + " · " + check.count + " 项 · 退出码 " + check.exit, check.log));
    }
    for (const attempt of selfTest.attempts || []) {
      const decision = attempt.contract_review;
      if (!decision) continue;
      const citations = (decision.evidence || []).map(item => item.source + "\n" + item.quote);
      card.append(details("第 " + attempt.candidate + " 个候选 · 断言审查 · "
        + (decision.verdict === "supported" ? "有依据" : "待确认"),
        [decision.reason, ...citations].join("\n\n")));
    }
  }
  const quality = d.verification?.test_quality;
  if (quality && quality.status !== "disabled") {
    card.append(node("h3", "覆盖率与变异测试反馈"));
    const labels = { adequate: "检测完成，当前采样无需补测", improved: "已接纳有效补测", no_gain: "补测未增加覆盖或检出能力",
      pending_review: "补测断言依据待复核", measurement_incomplete: "变异测量未完成",
      repaired: "补测发现问题，已再次修复", repair_required: "补测发现新失败", test_failure: "增强测试尚未通过",
      error: "增强未完成", budget_exhausted: "已达到模型调用预算", no_python_targets: "本次补丁无 Python 测量目标" };
    card.append(node("p", labels[quality.status] || quality.status));
    const percent = value => typeof value === "number" ? (100 * value).toFixed(1) + "%" : "—";
    const metric = value => value ? "目标分支覆盖 " + percent(value.coverage?.branch_coverage)
      + " · 采样变异检出 " + (value.mutation?.killed ?? 0) + "/"
      + ((value.mutation?.killed ?? 0) + (value.mutation?.survived ?? 0)) : "";
    if (quality.source_changed) card.append(node("p", "源码经补测反馈更新，以下为最终测量", "meta"));
    else if (quality.before) card.append(node("p", "补测前：" + metric(quality.before), "meta"));
    if (quality.after) card.append(node("p", "最终：" + metric(quality.after), "meta"));
    for (const test of quality.supplements || []) {
      card.append(details("补充用例 · " + test.filename, test.code), button("下载 " + test.filename, () => {
        const url = URL.createObjectURL(new Blob([test.code], { type: "text/x-python;charset=utf-8" }));
        const link = node("a"); link.href = url; link.download = test.filename; link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }));
    }
    if (quality.error) card.append(details("增强执行记录", quality.error));
    if (quality.rounds?.length) card.append(details("补测决策记录", JSON.stringify(quality.rounds, null, 2)));
  }
  const usage = d.verification?.usage;
  if (usage) card.append(node("p", "模型调用 " + usage.model_calls + "/" + usage.model_call_limit
    + " 次 · 输入 " + usage.prompt_tokens + " / 输出 " + usage.completion_tokens + " token", "meta"));
  const context = d.verification?.context;
  if (context?.stages) {
    const stageNames = { reproduction: "复现测试", repair: "修复", test_feedback: "补测反馈后修复" };
    const lines = Object.entries(context.stages).flatMap(([stage, report]) => [
      (stageNames[stage] || stage) + " · " + report.sections + " 段"
        + (report.tokens != null ? " · " + report.tokens + " token" : ""),
      ...report.candidates,
    ]);
    const observations = context.observations ?? [];
    const folded = observations.reduce((total, turn) => total + (turn.masked || 0), 0);
    if (folded) lines.push("发往模型的请求累计折叠 " + folded + " 段历史工具输出");
    const duplicates = observations.reduce((total, turn) => total + (turn.duplicate_lines || 0), 0);
    if (duplicates) lines.push("发往模型的请求累计省去 " + duplicates + " 行重复源码");
    if (lines.length) card.append(details("修复上下文", lines.join("\n")));
  }
  if (d.answer) card.append(details("Agent 回复", d.answer));
  if (ongoing.has(d.state)) {
    const es = new EventSource("/api/tasks/" + id + "/events?after=" + (history.at(-1)?.seq || 0));
    watch = es;
    es.onmessage = (evt) => {
      if (revision === seq) append(JSON.parse(evt.data));
    };
    es.addEventListener("done", async () => {
      es.close();
      if (revision === seq) {
        await loadTasks();
        await select(id);
      }
    });
  }
}
async function enter() {
  const me = await api("me");
  $("identity").textContent = me.username;
  $("capacity").textContent = "共享本地模型 · " + me.workers + " 个执行位";
  $("login-view").hidden = true;
  $("desk").hidden = false;
  await Promise.all([loadProjects(), loadTasks()]);
  if (tasks.length) await select(tasks[0].id);
  clearInterval(refresh);
  refresh = setInterval(async () => {
    try {
      await loadTasks();
      const item = tasks.find((t) => t.id === selected);
      if (item && focused?.id === selected && item.state !== focused.state) await select(selected);
    } catch (e) {
      notice(e);
    }
  }, 3000);
}
$("login").onsubmit = async (e) => {
  e.preventDefault();
  $("login-error").textContent = "";
  try {
    await api("login", {
      method: "POST",
      json: { username: $("username").value, password: $("password").value },
    });
    $("password").value = "";
    await enter();
  } catch (err) {
    $("login-error").textContent = err.message;
  }
};
$("logout").onclick = async () => {
  await api("logout", { method: "POST" });
  location.reload();
};
$("nav-tasks").onclick = () => tab(false);
$("nav-projects").onclick = () => {
  tab(true);
  if (!projectView && projects.length) showProject(projects[0]).catch(notice);
};
$("file").onchange = () => showFile().catch(notice);
for (const b of document.querySelectorAll(".close")) b.onclick = () => b.closest("dialog").close();
let pendingKey;
function setTaskSource() {
  const paste = $("paste-mode").checked;
  $("task-project-fields").hidden = paste;
  $("project").disabled = paste;
  $("paste-fields").hidden = !paste;
  $("paste-fields").disabled = !paste;
}
$("paste-mode").onchange = $("project-mode").onchange = setTaskSource;
$("paste-filename").oninput = () => {
  const filename = $("paste-filename").value.trim() || "app.py";
  $("paste-test-name").textContent = "test_" + filename.replaceAll("-", "_");
};
$("new-task").oninput = () => {
  pendingKey = undefined;
};
$("open-new").onclick = () => {
  $("new-task").querySelector(".form-error").textContent = "";
  $("new-dialog").showModal();
};
$("open-import").onclick = () => {
  $("import").querySelector(".form-error").textContent = "";
  $("import-dialog").showModal();
};
$("import-type").onchange = () => {
  const zip = $("import-type").value === "zip";
  $("zip-fields").hidden = !zip;
  $("github-fields").hidden = zip;
};
$("new-task").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.currentTarget,
    b = form.querySelector(".primary");
  b.disabled = true;
  const paste = $("paste-mode").checked;
  const source = paste
    ? {
        project: "paste",
        filename: $("paste-filename").value.trim(),
        code: $("paste-code").value,
        tests: $("paste-tests").value,
      }
    : { project: $("project").value };
  pendingKey ??= requestKey();
  try {
    const t = await api("tasks", {
      method: "POST",
      json: { ...source, issue: $("issue").value, request_key: pendingKey, self_test: $("self-test").checked },
    });
    $("new-dialog").close();
    pendingKey = undefined;
    $("issue").value = "";
    if (paste) {
      $("paste-code").value = $("paste-tests").value = "";
      $("paste-filename").value = "app.py";
      $("paste-test-name").textContent = "test_app.py";
      $("paste-test-panel").open = false;
      $("project-mode").checked = true;
      setTaskSource();
      await loadProjects();
    }
    await loadTasks();
    await select(t.id);
  } catch (err) {
    if ($("new-dialog").open) form.querySelector(".form-error").textContent = err.message;
    else notice(err);
  } finally {
    b.disabled = false;
  }
};
$("import").onsubmit = async (e) => {
  e.preventDefault();
  const form = e.currentTarget,
    b = form.querySelector(".primary");
  b.disabled = true;
  try {
    let data;
    if ($("import-type").value === "zip") {
      const f = $("zip").files[0];
      if (!f) throw Error("请选择 ZIP 文件");
      data = await api("projects?name=" + encodeURIComponent(f.name.replace(/\.zip$/i, "")), {
        method: "POST",
        body: f,
        headers: { "Content-Type": "application/zip" },
      });
    } else {
      data = await api("projects", {
        method: "POST",
        json: { url: $("repo-url").value, ref: $("ref").value },
      });
    }
    await loadProjects();
    await showProject(data);
    $("import-dialog").close();
  } catch (err) {
    form.querySelector(".form-error").textContent = err.message;
  } finally {
    b.disabled = false;
  }
};
enter().catch((e) => {
  if (e.message !== "请先登录") $("login-error").textContent = e.message;
});
