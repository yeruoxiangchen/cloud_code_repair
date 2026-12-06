import { readFile } from "node:fs/promises";

const readLines = 100;
const readBytes = 12_000;
const grepLocations = 20;

function boundRead(result) {
  const display = result.metadata?.display;
  if (display?.type !== "file" || Buffer.byteLength(display.text) <= readBytes) return;
  const rows = [];
  let size = 0;
  for (const line of display.text.split("\n")) {
    const bytes = Buffer.byteLength(line) + 1;
    if (size + bytes > readBytes) break;
    rows.push(line);
    size += bytes;
  }
  const end = display.lineStart + rows.length - 1;
  const reminder = result.output.indexOf("\n</content>\n\n<system-reminder>");
  const suffix = reminder < 0 ? "" : result.output.slice(reminder + "\n</content>".length);
  result.output = [
    `<path>${display.path}</path>`, "<type>file</type>", "<content>",
    ...rows.map((line, index) => `${display.lineStart + index}: ${line}`), "",
    `(Showing lines ${display.lineStart}-${end} of ${display.totalLines}. Use offset=${end + 1} to continue.)`,
    "</content>",
  ].join("\n") + suffix;
  Object.assign(display, { text: rows.join("\n"), lineEnd: end, truncated: true });
  Object.assign(result.metadata, { preview: rows.slice(0, 20).join("\n"), truncated: true });
}

function boundGrep(result) {
  if (!result.metadata?.matches) return;
  const locations = [];
  let path = "";
  for (const line of result.output.split("\n")) {
    const match = /^  Line (\d+): /.exec(line);
    if (match && path) {
      locations.push(`${path}:${match[1]}`);
      if (locations.length >= grepLocations) break;
    } else if (line.startsWith("/") && line.endsWith(":")) {
      path = line.slice(0, -1);
    }
  }
  if (!locations.length) return;
  const { matches, truncated } = result.metadata;
  const clipped = truncated || locations.length < matches;
  result.output = [
    `Showing ${locations.length} of ${matches}${truncated ? "+" : ""} matching locations.`,
    ...locations,
    ...(clipped ? ["Narrow the path or pattern for additional locations."] : []),
  ].join("\n");
  result.metadata.truncated = clipped;
}

export default async function repairTools() {
  const config = JSON.parse(await readFile("/settings/opencode.json", "utf8"));
  const { baseURL, apiKey } = config.provider.localrepair.options;
  async function requestTool(name, body, signal) {
    const response = await fetch(new URL(`/internal/${name}`, baseURL), {
      method: "POST",
      headers: { "Content-Type": "application/json", Authorization: "Bearer " + apiKey },
      body: JSON.stringify(body),
      signal,
    });
    if (!response.ok) throw new Error(await response.text());
    return await response.json();
  }

  const policy = process.env.REPAIR_READ_POLICY;
  const tools = {};
  if (config.permission.run_tests === "allow") {
    tools.run_tests = {
      description: "Run repository tests in the workbench verifier. Use an empty selector for the full suite. Returns test counts, failures and their locations.",
      args: { selector: { type: "string", description: "Empty for all tests, a pytest file::test node ID, or a unittest dotted test name." } },
      async execute({ selector = "" }, context) {
        const result = await requestTool("run-tests", { selector }, context.abort);
        return {
          title: result.framework + " · " + (selector || "full suite"),
          output: JSON.stringify(result),
          metadata: { framework: result.framework, count: result.count, status: result.status },
        };
      },
    };
  }
  if (policy === "related") {
    tools.inspect_code = {
      description: "Read a Python definition with one statically linked caller or implementation and one related test when available. Use bounded read for additional lines.",
      args: { target: { type: "string", description: "A unique function name, path.py:line, or path.py::Class.method. Prefer a precise path when available." } },
      async execute({ target }, context) {
        const result = await requestTool("inspect-code", { target }, context.abort);
        return { title: `Inspect · ${target}`, output: result.output, metadata: { sections: result.sections } };
      },
    };
  }
  if (policy !== "bounded" && policy !== "related") return { tool: tools };
  return {
    tool: tools,
    "tool.execute.before": async ({ tool }, { args }) => {
      if (tool === "read") args.limit = Math.min(args.limit ?? readLines, readLines);
    },
    "tool.execute.after": async ({ tool }, output) => {
      if (tool === "read") boundRead(output);
      if (tool === "grep") boundGrep(output);
    },
  };
}
