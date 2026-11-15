import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { test } from "node:test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "esbuild";

// Compile the real TSX component. Temporary output stays under this checkout's
// node_modules so React resolves to the same instance as react-dom/server.
const temporary = mkdtempSync(fileURLToPath(new URL("../node_modules/.markdown-test-", import.meta.url)));
let MarkdownMessage;
try {
  const output = join(temporary, "renderer.mjs");
  await build({
    entryPoints: [fileURLToPath(new URL("../src/components/MarkdownMessage.tsx", import.meta.url))],
    outfile: output, bundle: true, platform: "node", format: "esm", jsx: "automatic",
    external: ["react", "react/jsx-runtime"], loader: { ".css": "empty" },
  });
  MarkdownMessage = (await import(pathToFileURL(output).href)).default;
} finally {
  rmSync(temporary, { recursive: true, force: true });
}
const render = (content) => renderToStaticMarkup(createElement(MarkdownMessage, { content }));

test("basic Markdown and GFM tables use semantic elements", () => {
  const html = render("## Heading\n\n**bold** and *emphasis* and `inline`\n\n> quote\n\n- item\n\n1. step\n\n| A | B |\n| --- | --- |\n| one | two |\n\n```js\nconst answer = 42;\n```");
  for (const tag of ["h2", "strong", "em", "blockquote", "ul", "ol", "table", "thead", "tbody", "pre"]) {
    assert.match(html, new RegExp(`<${tag}(?:>| )`));
  }
  assert.match(html, /class="language-js"/);
  assert.match(html, /<code>inline<\/code>/);
});

test("an unfinished fence renders as readable code, including HTML literals", () => {
  const html = render("```html\n<section>still growing");
  assert.match(html, /<pre[^>]*><code class="language-html">/);
  assert.match(html, /&lt;section&gt;still growing/);
  assert.doesNotMatch(html, /<section>/);
});

test("raw HTML cannot create executable or embedded elements", () => {
  const html = render('<script>attack()</script>\n\n<img src="https://invalid.example/a" onerror="attack()">\n\n<iframe src="https://invalid.example"></iframe>\n\n<style>body {display:none}</style>\n\n**safe text**');
  assert.doesNotMatch(html, /<(script|img|iframe|style)\b/i);
  assert.doesNotMatch(html, /onerror=/i);
  assert.match(html, /<strong>safe text<\/strong>/);
});

test("unsafe schemes are text while ordinary links keep their safeguards", () => {
  const html = render('[bad](javascript:alert%281%29) [entity](jav&#x61;script:alert%281%29) [data](data:text/html;base64,PHNjcmlwdD4=) [vb](vbscript:msgbox%281%29)\n\n[web](https://example.invalid/docs) [relative](/guide) [anchor](#section) [mail](mailto:test@example.invalid)');
  assert.doesNotMatch(html, /href="(?:javascript|data|vbscript):/i);
  for (const text of ["bad", "entity", "data", "vb"]) assert.match(html, new RegExp(`<span>${text}</span>`));
  assert.match(html, /href="https:\/\/example\.invalid\/docs"[^>]*target="_blank"[^>]*rel="noopener noreferrer"/);
  assert.match(html, /href="\/guide"/);
  assert.match(html, /href="#section"/);
  assert.match(html, /href="mailto:test@example\.invalid"/);
});

test("Markdown images remain explicit links instead of automatic image loads", () => {
  const html = render('![remote](https://image.invalid/pixel.png)\n\n![unsafe](data:image/svg+xml,attack)');
  assert.doesNotMatch(html, /<img\b/i);
  assert.match(html, /href="https:\/\/image\.invalid\/pixel\.png"/);
  assert.match(html, /图片：remote/);
  assert.doesNotMatch(html, /href="data:/i);
});
