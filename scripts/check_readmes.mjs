// Run after building the JS packages. Each example resolves the local package by name.
import { readFileSync, writeFileSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { resolve } from "node:path";
import assert from "node:assert/strict";

const root = resolve(import.meta.dirname, "..");
const read = path => readFileSync(resolve(root, path), "utf8");
const manifest = JSON.parse(read("js/runtime/package.json"));
const paths = Object.keys(manifest.exports).map(path => "`" + path.slice(1) + "`").join(", ");
const original = read("README.md");
const updated = original.replace(/<!-- runtime-paths -->[^]*?<!-- \/runtime-paths -->/,
  "<!-- runtime-paths -->\nImport one of " + paths + ".\n<!-- /runtime-paths -->");
assert.ok(updated.includes(paths));
if (process.argv.includes("--write")) writeFileSync(resolve(root, "README.md"), updated);
else assert.equal(original, updated, "Run node scripts/check_readmes.mjs --write");

for (const [pkg, expected] of [["controls", /^billing 0\nquota_exhausted$/], ["runtime", /^true$/], ["auto", /^Covered\.$/]]) {
  const dir = "js/" + pkg;
  const source = read(dir + "/README.md");
  const example = source.match(pkg === "controls" ? /```ts\n([^]*?)```/ : /```js\n([^]*?)```/)[1];
  const args = pkg === "auto" ? ["--import", "@briefcase-ai/auto/register"] : [];
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^(BRIEFCASE_|OTEL_|OPENAI_|NODE_OPTIONS)/.test(key)));
  const result = spawnSync(process.execPath, [...args, "--input-type=module"], {
    cwd: resolve(root, dir), encoding: "utf8", input: example, env, timeout: 30000,
  });
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout.trim(), expected);
  if (pkg === "auto") {
    const record = JSON.parse(result.stderr);
    assert.equal(record.decision_type, "llm.openai.chat");
    assert.equal(record.token_usage.total_tokens, 16);
    assert.deepEqual(record.inputs, {});
    assert.deepEqual(record.outputs, {});
  }
  console.log(pkg + " README passed");
}
