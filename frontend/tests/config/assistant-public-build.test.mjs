import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const flag = "NEXT_PUBLIC_SAWA_ASSISTANT_TRIAL_ENABLED";
const read = path => readFileSync(new URL(path, import.meta.url), "utf8");
for (const [target, count] of [["prod", 1], ["stg", 2]]) {
  test(`${target} explicitly enables assistant navigation in every web build`, () => {
    const workflow = read(`../../../.github/workflows/deploy-${target}.yml`);
    const builds = workflow.replace(/\\\r?\n\s*/g, " ").split("\n")
      .filter(line => /^\s*docker build /.test(line) && line.includes("NEXT_PUBLIC_API_BASE_URL="));
    assert.equal(builds.length, count);
    for (const line of builds) {
      assert.equal(line.split(flag).length, 2);
      assert.ok(line.split(/\s+--build-arg\s+/).some(arg => arg.split(/\s/)[0] === flag + "=true"));
    }
  });
}

test("builder defaults to disabled and forwards the argument before compilation", () => {
  const docker = read("../../Dockerfile");
  const builder = docker.split(/^FROM .* AS builder\s*$/m)[1].split(/^FROM /m)[0];
  const lines = builder.split(/\r?\n/).map(line => line.trim());
  const build = lines.findIndex(line => /^RUN .*npm run build$/.test(line));
  assert.ok(build >= 0);
  assert.deepEqual(lines.slice(0, build).filter(line => line.includes(flag)), [
    "ARG " + flag + "=false",
    "ENV " + flag + "=${" + flag + "}",
  ]);
  assert.equal(lines[build], 'RUN case "$' + flag + '" in true|false) ;; *) exit 1 ;; esac && npm run build');
});
