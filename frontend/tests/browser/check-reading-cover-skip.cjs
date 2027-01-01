// Isolated Chromium regression: blank-cover EPUB first-open skips cover ch0, keeps TOC ch0, and respects saved progress.
const { chromium } = require('playwright/test');
const { spawn, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const assert = require('node:assert/strict');

const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-cover-skip-'));
const repo = path.resolve(__dirname, '../../..');
const cwd = path.join(repo, 'backend');
const python = path.join(cwd, '.venv/bin/python');
const token = 'synthetic-cover-skip-only';
const env = {
  ...process.env,
  AEVORA_ROOT: root,
  AEVORA_DB_PATH: path.join(root, 'data/test.db'),
  AEVORA_READING_DATA_DIR: path.join(root, 'reading'),
  AEVORA_API_TOKEN: token,
  AEVORA_FRONTEND_DIST: process.env.AEVORA_DIST || path.join(repo, 'frontend/dist'),
};

const seed = `
import io, json, zipfile
from app.config import get_settings
from app.db import init_db
from app.services import reading_import
s = get_settings()
s.ensure_dirs()
init_db(s.db_path)
buf = io.BytesIO()
with zipfile.ZipFile(buf, "w") as zf:
    zf.writestr("mimetype", "application/epub+zip")
    zf.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    zf.writestr("OEBPS/content.opf", '<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Cover Skip Test</dc:title><dc:creator>Ada</dc:creator><dc:identifier id="uid">cs-1</dc:identifier><dc:language>en</dc:language></metadata><manifest><item id="c0" href="cover.xhtml" media-type="application/xhtml+xml"/><item id="c1" href="ch1.xhtml" media-type="application/xhtml+xml"/><item id="img1" href="cover.png" media-type="image/png"/></manifest><spine><itemref idref="c0"/><itemref idref="c1"/></spine></package>')
    zf.writestr("OEBPS/cover.png", b"\\x89PNG\\r\\n\\x1a\\n" + b"\\x00" * 32)
    zf.writestr("OEBPS/cover.xhtml", '<html><head><title>Cover</title></head><body><img src="cover.png" alt="CoverImage"/></body></html>')
    zf.writestr("OEBPS/ch1.xhtml", '<html><head><title>Chapter One</title></head><body><h1>Chapter One</h1><p>Opening prose after cover.</p></body></html>')
book = reading_import.import_book(s, filename="cover_skip.epub", raw=buf.getvalue())["book"]
print(json.dumps({"book_id": book["id"], "space_id": book["spaces"][0]["id"]}))
`;

(async () => {
  const info = JSON.parse(execFileSync(python, ['-c', seed], { cwd, env, encoding: 'utf8' }));
  const server = http.createServer();
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  await new Promise((r) => server.close(r));
  const origin = `http://127.0.0.1:${port}`;
  const api = spawn(python, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], { cwd, env, stdio: 'ignore' });
  let browser;
  try {
    for (let i = 0; i < 100; i++) {
      if (await fetch(origin).then((r) => r.ok).catch(() => false)) break;
      await new Promise((r) => setTimeout(r, 200));
    }
    browser = await chromium.launch();
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((v) => sessionStorage.setItem('aevora_access_token', v), token);
    const page = await ctx.newPage();
    page.setDefaultTimeout(12000);
    const errors = [];
    page.on('pageerror', (e) => errors.push(e.message));

    const url = `${origin}/#/reading?space=${encodeURIComponent(info.space_id)}&book=${encodeURIComponent(info.book_id)}`;
    await page.goto(url);
    // 1. 首次无进度打开，应跳过纯图封面直接展示 ch1 正文
    await page.locator('.rr-para').filter({ hasText: 'Opening prose after cover.' }).first().waitFor();

    // 2. 目录中仍保留第 0 章封面，且可点击切回查看封面
    await page.getByRole('button', { name: /目录/ }).click();
    const tocItems = page.locator('.rr-list-item');
    await tocItems.first().waitFor();
    assert.ok((await tocItems.count()) >= 2, 'TOC should keep both Cover and Chapter One');
    const savedProg = page.waitForResponse((r) => r.url().includes('/progress') && r.request().method() === 'PUT' && r.ok());
    await tocItems.first().click();
    await savedProg;
    await page.locator('img[alt="CoverImage"]').waitFor();

    // 3. 保存进度在 ch0 后重新加载，仍保留在 ch0 封面
    await page.reload();
    await page.locator('img[alt="CoverImage"]').waitFor();
    assert.deepEqual(errors, []);
    console.log('Blank-cover EPUB first-open skip, TOC ch0 retention, and saved progress OK');
  } finally {
    await browser?.close();
    api.kill('SIGTERM');
    if (api.exitCode === null && api.signalCode === null) await new Promise((r) => api.once('exit', r));
    fs.rmSync(root, { recursive: true, force: true });
  }
})().catch((e) => { console.error(e); process.exitCode = 1; });
