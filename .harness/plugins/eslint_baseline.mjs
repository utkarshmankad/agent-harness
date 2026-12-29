// Run by the gate in a JavaScript module, with the files to judge as arguments.
// The project's settings may add rules. ESLint's own recommended rules always count, and a comment may accept
// a finding only on one line and only by naming the rule.
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";

const cwd = process.cwd();
const require = createRequire(path.join(cwd, "package.json"));
const { ESLint } = require("eslint");
const { builtinRules } = require("eslint/use-at-your-own-risk");
const files = process.argv.slice(2);
const found = [];

// The TypeScript compiler finds these itself, or a comment for ESLint such as "global" decides them.
const TYPESCRIPT = new Set(("constructor-super getter-return no-class-assign no-const-assign no-dupe-args no-dupe-class-members no-dupe-keys "
  + "no-func-assign no-import-assign no-new-native-nonconstructor no-obj-calls no-setter-return no-this-before-super no-unreachable "
  + "no-unsafe-negation no-with").split(" "));
const BY_SETTING = new Set(["no-undef", "no-unused-vars", "no-redeclare"]);
const recommended = [...builtinRules].filter(([name, rule]) => rule.meta.docs?.recommended && !BY_SETTING.has(name)).map(([name]) => name);
if (recommended.length < 20) throw new Error("cannot tell which rules ESLint recommends");

// Names that say "unused on purpose". Any other pattern could accept ordinary names.
const NARROW = new Set(["^_", "^_+", "^_+$", "^_$", "^__", "^_.*", "^_.*$", "^_.+", "^_.+$", "^[A-Z_]", "^[_A-Z]", "^[A-Z]", "^ignored", "^(_|ignore)"]);

const isTyped = (file) => /\.[cm]?tsx?$/.test(file);
const isOn = (entry) => ![0, "off", undefined].includes(Array.isArray(entry) ? entry[0] : entry);

const project = new ESLint({ cwd });
const judged = [];
for (const file of files) {
  const config = (await project.isPathIgnored(file)) ? undefined : await project.calculateConfigForFile(file);
  if (!config) {
    found.push(`${file}: ESLint's settings leave it out`);
    continue;
  }
  judged.push(file);
  if (config.processor) found.push(`${file}: ESLint's settings run a processor, which can drop findings`);
  for (const [name, entry] of Object.entries(config.rules ?? {})) {
    if (!recommended.includes(name) && !name.endsWith("no-unused-vars")) continue;
    for (const [option, value] of Object.entries((Array.isArray(entry) && entry[1]) || {})) {
      if (/pattern/i.test(option) && typeof value === "string" && !NARROW.has(value))
        found.push(`${file}: ${name}: ${option} may only be one of ${[...NARROW].join("  ")}`);
    }
  }
  for (const rule of isTyped(file) ? ["no-unused-vars"] : ["no-unused-vars", "no-undef"]) {
    if (!Object.entries(config.rules ?? {}).some(([name, entry]) => (name === rule || name.endsWith(`/${rule}`)) && isOn(entry)))
      found.push(`${file}: ESLint's settings switch off ${rule}`);
  }
}

const names = (text) => (text ?? "").split(/\s--\s|\*\//)[0].split(/[\s,]+/);
function accepted(lines, line, rule) {
  const here = /eslint-disable-line\s+([^\n]*)/.exec(lines[line - 1] ?? "");
  const above = /eslint-disable-next-line\s+([^\n]*)/.exec(lines[line - 2] ?? "");
  return names(here?.[1]).includes(rule) || names(above?.[1]).includes(rule);
}

const always = (skip) => Object.fromEntries(recommended.filter((name) => !skip.has(name)).map((name) => [name, "error"]));
for (const [group, skip] of [[judged.filter(isTyped), TYPESCRIPT], [judged.filter((file) => !isTyped(file)), new Set()]]) {
  if (!group.length) continue;
  const strict = new ESLint({ cwd, allowInlineConfig: false, overrideConfig: [{ rules: always(skip) }] });
  for (const result of await strict.lintFiles(group)) {
    const lines = readFileSync(result.filePath, "utf8").split(/\r?\n/);
    for (const { ruleId, line, message } of result.messages) {
      if (ruleId === "no-undef" || (ruleId && accepted(lines, line, ruleId))) continue; // the project's own run judges no-undef
      found.push(`${path.relative(cwd, result.filePath)}:${line}: ${ruleId ?? "error"}: ${message}`);
    }
  }
}
for (const line of found) console.log(line);
process.exit(found.length ? 1 : 0);
