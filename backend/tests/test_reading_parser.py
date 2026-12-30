"""列车读书室 EPUB / TXT 解析器安全与功能测试。"""
from __future__ import annotations

import io
import zipfile

import pytest

from app.errors import InvalidRequest
from app.services import reading_parser as parser

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15c\x48\x00\x00\x00\rIDATx\x9cc``\x00\x00"
    b"\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
)


def make_sample_epub(extra_entries: dict[str, bytes] | None = None, body_inject: str = "") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0"?>
            <container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
              <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
            </container>""",
        )
        zf.writestr(
            "OEBPS/content.opf",
            """<?xml version="1.0" encoding="utf-8"?>
            <package xmlns="http://www.idpf.org/2007/opf" version="3.0">
              <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                <dc:title>夜行慢车</dc:title>
                <dc:creator>林舟</dc:creator>
                <dc:description>一部关于长夜共读的测试小说。</dc:description>
                <meta name="cover" content="cover"/>
              </metadata>
              <manifest>
                <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
                <item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>
                <item id="ch2" href="ch2.xhtml" media-type="application/xhtml+xml"/>
                <item id="cover" href="images/cover.png" media-type="image/png" properties="cover-image"/>
              </manifest>
              <spine>
                <itemref idref="ch1"/>
                <itemref idref="ch2"/>
              </spine>
            </package>""",
        )
        zf.writestr(
            "OEBPS/nav.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml"><body><nav>
            <ol><li><a href="ch1.xhtml">第一章 站台雾灯</a></li><li><a href="ch2.xhtml">第二章 旧车票</a></li></ol>
            </nav></body></html>""",
        )
        zf.writestr(
            "OEBPS/ch1.xhtml",
            f"""<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title><script>alert(1)</script></head>
            <body>
              <h1>第一章 站台雾灯</h1>
              <p onclick="evil()">窗外的列车🚂缓缓驶过暮色，带着旧纸与松针的味道。</p>
              <img src="images/cover.png" alt="封面插图" onerror="evil()"/>
              <img src="https://evil.example.com/track.png" alt="外链"/>
              <script>window.stolen = true;</script>
              <iframe src="https://evil.example.com"></iframe>
              {body_inject}
            </body></html>""",
        )
        zf.writestr(
            "OEBPS/ch2.xhtml",
            """<html xmlns="http://www.w3.org/1999/xhtml"><body>
              <h2>第二章 旧车票</h2>
              <p>他是不是还在等她？黄铜怀表轻轻走着。</p>
            </body></html>""",
        )
        zf.writestr("OEBPS/images/cover.png", TINY_PNG)
        if extra_entries:
            for name, data in extra_entries.items():
                zf.writestr(name, data)
    return buf.getvalue()


def test_epub_parses_chapters_images_and_strips_scripts_and_external_links():
    raw = make_sample_epub()
    book = parser.parse_epub_bytes(raw)
    assert book.title == "夜行慢车"
    assert book.author == "林舟"
    assert len(book.chapters) == 2
    assert book.chapters[0].title == "第一章 站台雾灯"
    assert book.chapters[1].title == "第二章 旧车票"
    assert book.cover_href == "OEBPS/images/cover.png"
    assert len(book.resources) == 1

    all_text = " ".join(b.text for ch in book.chapters for b in ch.blocks)
    assert "alert(1)" not in all_text
    assert "stolen" not in all_text
    assert "列车🚂" in all_text

    img_blocks = [b for b in book.chapters[0].blocks if b.block_type == "image"]
    assert len(img_blocks) == 1
    assert img_blocks[0].resource_href == "OEBPS/images/cover.png"


def test_epub_rejects_zip_slip_and_symlink():
    bad = make_sample_epub({"../escape.txt": b"nope"})
    with pytest.raises(InvalidRequest, match="穿越"):
        parser.parse_epub_bytes(bad)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zi = zipfile.ZipInfo("evil.txt")
        zi.external_attr = (0o120777 << 16)
        zf.writestr(zi, b"/etc/passwd")
    with pytest.raises(InvalidRequest, match="符号链接"):
        parser.parse_epub_bytes(buf.getvalue())


def test_txt_encoding_detection_preview_and_custom_pattern():
    content = "第一章 夜雾\n火车进站了。\n\n第二章 回信\n他收到了那封信。"
    gb_bytes = content.encode("gb18030")
    preview = parser.preview_txt_split(gb_bytes, fallback_title="雾中列车")
    assert preview["encoding"] == "gb18030"
    assert preview["chapter_count"] == 2
    assert preview["chapters"][0]["title"] == "第一章 夜雾"

    custom = "=== A ===\n第一段。\n=== B ===\n第二段。"
    p2 = parser.preview_txt_split(custom.encode("utf-8"), chapter_pattern=r"^===\s+.+\s+===$")
    assert p2["chapter_count"] == 2

    with pytest.raises(InvalidRequest, match="正则无效"):
        parser.preview_txt_split(custom.encode("utf-8"), chapter_pattern="[unclosed")


def test_large_epub_60_chapters_and_zip_bomb_guard():
    import time

    buf = io.BytesIO()
    chapter_items = []
    spine_items = []
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            """<?xml version="1.0"?>
            <container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
              <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
            </container>""",
        )
        zf.writestr("OEBPS/images/cover.png", TINY_PNG)
        long_sentence = "窗外夜色缓缓向后退去，车厢内黄铜灯影落在泛黄纸页上，远处站台传来列车进站的清脆铃声。" * 4
        for ci in range(60):
            cid = f"ch{ci}"
            href = f"ch{ci}.xhtml"
            chapter_items.append(f'<item id="{cid}" href="{href}" media-type="application/xhtml+xml"/>')
            spine_items.append(f'<itemref idref="{cid}"/>')
            paras_html = "".join(f"<p>第{ci+1}章第{pi+1}段：{long_sentence}</p>" for pi in range(50))
            zf.writestr(
                f"OEBPS/{href}",
                f'<html xmlns="http://www.w3.org/1999/xhtml"><body><h2>第 {ci+1} 章 旅途片段</h2>{paras_html}</body></html>',
            )
        zf.writestr(
            "OEBPS/content.opf",
            f"""<?xml version="1.0" encoding="utf-8"?>
            <package xmlns="http://www.idpf.org/2007/opf" version="3.0">
              <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
                <dc:title>六十章大体积列车实测</dc:title><dc:creator>测试作者</dc:creator>
                <meta name="cover" content="cover"/>
              </metadata>
              <manifest>
                <item id="cover" href="images/cover.png" media-type="image/png" properties="cover-image"/>
                {"".join(chapter_items)}
              </manifest>
              <spine>{"".join(spine_items)}</spine>
            </package>""",
        )
    raw = buf.getvalue()
    t0 = time.monotonic()
    book = parser.parse_epub_bytes(raw)
    elapsed = time.monotonic() - t0
    assert len(book.chapters) == 60
    total_blocks = sum(len(c.blocks) for c in book.chapters)
    assert total_blocks >= 3000
    assert elapsed < 5.0, f"large EPUB took too long: {elapsed:.2f}s"

    # High compression ratio zip-bomb guard (> 100x & > 1 MiB)
    bomb_buf = io.BytesIO()
    with zipfile.ZipFile(bomb_buf, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        zf.writestr("zero.txt", b"A" * (2 * 1024 * 1024))
    with pytest.raises(InvalidRequest, match="压缩比"):
        parser.parse_epub_bytes(bomb_buf.getvalue())
