#!/usr/bin/env node
/**
 * Isolated headless Chromium preview runner for Persona Studio snapshots (A3).
 */
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { createRequire } from "node:module";

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".htm": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".gif": "image/gif",
  ".ico": "image/x-icon",
  ".woff": "font/woff",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
  ".txt": "text/plain; charset=utf-8",
  ".md": "text/markdown; charset=utf-8",
};

function parseArgs(argv) {
  const args = {};
  for (let i = 2; i < argv.length; i += 2) {
    const key = argv[i];
    const val = argv[i + 1];
    if (key && key.startsWith("--")) args[key.slice(2)] = val;
  }
  return args;
}

async function run() {
  const args = parseArgs(process.argv);
  const snapshotDir = path.resolve(args.snapshot || "");
  const outputDir = path.resolve(args.output || "");
  const entryPath = (args.entry || "index.html").replace(/^\/+/, "");
  const playwrightDir = args.playwright || path.resolve(path.dirname(new URL(import.meta.url).pathname), "../frontend/node_modules/playwright");
  const timeoutMs = Math.max(3000, Math.min(Number(args.timeout || 15000), 25000));

  if (!fs.existsSync(snapshotDir)) throw new Error(`snapshot_dir_missing: ${snapshotDir}`);
  fs.mkdirSync(outputDir, { recursive: true });

  const req = createRequire(import.meta.url);
  const { chromium } = req(playwrightDir);

  const server = http.createServer((request, response) => {
    try {
      const urlObj = new URL(request.url || "/", "http://127.0.0.1");
      let rel = decodeURIComponent(urlObj.pathname).replace(/^\/+/, "");
      if (!rel) rel = entryPath;
      const candidate = path.resolve(snapshotDir, rel);
      if (candidate !== snapshotDir && !candidate.startsWith(snapshotDir + path.sep)) {
        response.writeHead(403, { "Content-Type": "text/plain; charset=utf-8" });
        response.end("forbidden");
        return;
      }
      if (!fs.existsSync(candidate) || !fs.statSync(candidate).isFile()) {
        response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
        response.end("not found");
        return;
      }
      const ext = path.extname(candidate).toLowerCase();
      response.writeHead(200, {
        "Content-Type": MIME[ext] || "application/octet-stream",
        "Content-Security-Policy": "default-src 'self' 'unsafe-inline' 'unsafe-eval' data: blob:; connect-src 'none'; frame-ancestors 'none';",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
      });
      fs.createReadStream(candidate).pipe(response);
    } catch {
      response.writeHead(500);
      response.end("error");
    }
  });

  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address();
  const origin = `http://127.0.0.1:${port}`;
  const entryUrl = `${origin}/${entryPath.split("/").map(encodeURIComponent).join("/")}`;

  const consoleErrors = [];
  const pageErrors = [];
  const failedRequests = [];
  const blockedRequests = [];
  let browser;
  const startedAt = Date.now();

  try {
    browser = await chromium.launch({
      headless: true,
      chromiumSandbox: true,
      args: ["--disable-dev-shm-usage", "--disable-gpu"],
    });

    async function captureViewport(name, contextOptions) {
      const context = await browser.newContext(contextOptions);
      try {
        await context.route("**/*", async (route) => {
          const url = route.request().url();
          if (url.startsWith(origin + "/") || url === origin || url.startsWith("data:") || url.startsWith("blob:")) {
            await route.continue();
          } else {
            blockedRequests.push({ viewport: name, url: url.slice(0, 300), resource_type: route.request().resourceType() });
            await route.abort("blockedbyclient");
          }
        });
        const page = await context.newPage();
        page.on("console", (msg) => {
          if (msg.type() === "error") consoleErrors.push({ viewport: name, text: msg.text().slice(0, 400) });
        });
        page.on("pageerror", (err) => {
          pageErrors.push({ viewport: name, text: String(err?.message || err).slice(0, 400) });
        });
        page.on("response", (res) => {
          if (res.status() >= 400 && res.url().startsWith(origin)) {
            failedRequests.push({ viewport: name, status: res.status(), url: res.url().slice(0, 300) });
          }
        });

        await page.goto(entryUrl, { waitUntil: "load", timeout: timeoutMs });
        await page.waitForTimeout(250);

        const summary = await page.evaluate(() => {
          const doc = document.documentElement;
          const body = document.body;
          const text = (body?.innerText || "").replace(/\s+/g, " ").trim().slice(0, 300);
          return {
            title: (document.title || "").slice(0, 120),
            text_excerpt: text,
            element_count: document.querySelectorAll("*").length,
            canvas_count: document.querySelectorAll("canvas").length,
            svg_count: document.querySelectorAll("svg").length,
            image_count: document.querySelectorAll("img").length,
            broken_images: Array.from(document.querySelectorAll("img"))
              .filter((img) => !img.complete || img.naturalWidth === 0)
              .map((img) => img.getAttribute("src") || "")
              .slice(0, 20),
            client_width: doc.clientWidth,
            scroll_width: doc.scrollWidth,
            horizontal_overflow: doc.scrollWidth > doc.clientWidth + 2,
          };
        });

        const shotPath = path.join(outputDir, `${name}.png`);
        await page.screenshot({ path: shotPath, fullPage: false });
        return { screenshot: shotPath, summary };
      } finally {
        await context.close();
      }
    }

    const desktop = await captureViewport("desktop", { viewport: { width: 1280, height: 800 } });
    const mobile = await captureViewport("mobile", {
      viewport: { width: 390, height: 844 },
      isMobile: true,
      hasTouch: true,
    });

    process.stdout.write(JSON.stringify({
      ok: true,
      sandbox_enabled: true,
      load_ms: Date.now() - startedAt,
      desktop: desktop.summary,
      mobile: mobile.summary,
      desktop_screenshot: desktop.screenshot,
      mobile_screenshot: mobile.screenshot,
      console_errors: consoleErrors.slice(0, 30),
      page_errors: pageErrors.slice(0, 30),
      failed_requests: failedRequests.slice(0, 30),
      blocked_requests: blockedRequests.slice(0, 30),
    }));
  } finally {
    if (browser) await browser.close();
    server.close();
  }
}

run().catch((err) => {
  process.stdout.write(JSON.stringify({ ok: false, error: String(err?.message || err) }));
  process.exit(1);
});
