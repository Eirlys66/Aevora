"""安全的 EPUB 与 TXT 电子书解析器（仅使用 Python 标准库）。

安全边界：
- 限制解压总体积（64 MiB）、单条目体积（16 MiB）、条目数（2,000）与压缩比炸弹；
- 拒绝绝对路径、``..``、反斜杠、空字节与 Unix 符号链接条目；
- 净化 XHTML：彻底移除 script/style/iframe/object/embed/form/link/base 与 on* 属性；
- 丢弃所有外链请求（http:/https:/协议相对/javascript:）；
- 仅保留通过 ``daily_assets.sniff_image`` 魔数校验的包内图片。
"""

from __future__ import annotations

import html
import io
import posixpath
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlparse

from ..errors import InvalidRequest
from .daily_assets import sniff_image

MAX_EPUB_TOTAL_UNCOMPRESSED = 64 * 1024 * 1024
MAX_EPUB_ENTRY_UNCOMPRESSED = 16 * 1024 * 1024
MAX_EPUB_ENTRIES = 2_000
MAX_EPUB_RATIO = 100
MAX_EPUB_RATIO_MIN_SIZE = 1 * 1024 * 1024
MAX_CHAPTER_PATTERN_LEN = 160
MAX_IMAGE_BYTES = 10 * 1024 * 1024

DEFAULT_TXT_CHAPTER_PATTERN = (
    r"^\s*(?:"
    r"第[零一二三四五六七八九十百千万两〇0-9]{1,9}[章节回卷部篇集](?:\s+.*|[:：].*|$)"
    r"|Chapter\s+[0-9IVXLC]+(?:\s+.*|[:：.\-].*|$)"
    r"|序章(?:\s+.*|$)|楔子(?:\s+.*|$)|尾声(?:\s+.*|$)|番外(?:\s+.*|$)"
    r")$"
)

ALLOWED_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "gbk", "big5", "shift_jis", "utf-16")


@dataclass
class ParsedResource:
    orig_href: str
    mime_type: str
    data: bytes


@dataclass
class ParsedBlock:
    block_type: str  # p | h1 | h2 | h3 | blockquote | image | hr
    text: str = ""
    resource_href: str = ""
    image_alt: str = ""


@dataclass
class ParsedChapter:
    title: str
    href: str
    blocks: list[ParsedBlock] = field(default_factory=list)


@dataclass
class ParsedBook:
    format: str
    title: str
    author: str
    description: str
    encoding: str | None
    chapter_pattern: str | None
    chapters: list[ParsedChapter]
    resources: list[ParsedResource]
    cover_href: str | None = None


def _validate_zip_path(name: str) -> str:
    if not name or "\x00" in name or "\\" in name:
        raise InvalidRequest(f"EPUB 条目路径不安全：{name!r}")
    if name.startswith("/") or (len(name) > 1 and name[1] == ":"):
        raise InvalidRequest(f"EPUB 包含绝对路径：{name!r}")
    parts = name.split("/")
    if any(p == ".." for p in parts):
        raise InvalidRequest(f"EPUB 包含路径穿越：{name!r}")
    norm = posixpath.normpath(name)
    if norm.startswith("..") or norm.startswith("/"):
        raise InvalidRequest(f"EPUB 条目路径非法：{name!r}")
    return norm


def _validate_zip_archive(zf: zipfile.ZipFile) -> None:
    infos = zf.infolist()
    if len(infos) > MAX_EPUB_ENTRIES:
        raise InvalidRequest(f"EPUB 条目过多（>{MAX_EPUB_ENTRIES}）")
    total_size = 0
    for info in infos:
        if not info.is_dir():
            _validate_zip_path(info.filename)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            raise InvalidRequest(f"EPUB 包含符号链接条目：{info.filename}")
        if info.file_size > MAX_EPUB_ENTRY_UNCOMPRESSED:
            raise InvalidRequest(f"EPUB 单文件过大：{info.filename}")
        if (
            info.file_size > MAX_EPUB_RATIO_MIN_SIZE
            and info.compress_size > 0
            and (info.file_size / info.compress_size) > MAX_EPUB_RATIO
        ):
            raise InvalidRequest(f"EPUB 压缩比异常，已拒绝：{info.filename}")
        total_size += info.file_size
        if total_size > MAX_EPUB_TOTAL_UNCOMPRESSED:
            raise InvalidRequest("EPUB 解压总体积超过 64 MiB 上限")


def _safe_read_entry(zf: zipfile.ZipFile, target_path: str) -> bytes | None:
    norm = _validate_zip_path(unquote(target_path.split("#", 1)[0]))
    try:
        info = zf.getinfo(norm)
    except KeyError:
        return None
    if info.is_dir():
        return None
    data = zf.read(info)
    if len(data) > MAX_EPUB_ENTRY_UNCOMPRESSED:
        raise InvalidRequest(f"EPUB 条目超出大小限制：{norm}")
    return data


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _is_external_url(url: str) -> bool:
    trimmed = (url or "").strip()
    if not trimmed:
        return True
    lower = trimmed.lower()
    if lower.startswith(("http://", "https://", "//", "javascript:", "vbscript:", "data:", "file:")):
        return True
    parsed = urlparse(trimmed)
    return bool(parsed.scheme)


def _resolve_epub_href(base_path: str, href: str) -> str | None:
    clean = unquote((href or "").split("#", 1)[0]).strip()
    if not clean or _is_external_url(clean) or "\\" in clean or "\x00" in clean:
        return None
    base_dir = posixpath.dirname(base_path)
    joined = posixpath.normpath(posixpath.join(base_dir, clean) if base_dir else clean)
    if joined.startswith("..") or joined.startswith("/"):
        return None
    return joined


class _SafeXhtmlParser(HTMLParser):
    DROP_SUBTREE = frozenset({"script", "style", "iframe", "object", "embed", "form", "head", "svg", "noscript"})
    BLOCK_TAGS = {
        "p": "p",
        "div": "p",
        "li": "p",
        "h1": "h1",
        "h2": "h2",
        "h3": "h3",
        "h4": "h3",
        "h5": "h3",
        "h6": "h3",
        "blockquote": "blockquote",
    }

    def __init__(self, base_href: str, valid_images: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href = base_href
        self.valid_images = valid_images
        self.drop_depth = 0
        self.blocks: list[ParsedBlock] = []
        self._current_tag: str | None = None
        self._buf: list[str] = []

    def _flush(self) -> None:
        text = "".join(self._buf)
        text = re.sub(r"[ \t\r\f\v]+", " ", text)
        text = re.sub(r" ?\n ?", "\n", text).strip()
        self._buf = []
        if text:
            btype = self._current_tag or "p"
            for line in text.split("\n"):
                cleaned = line.strip()
                if cleaned:
                    self.blocks.append(ParsedBlock(block_type=btype, text=cleaned))
        self._current_tag = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.DROP_SUBTREE:
            self.drop_depth += 1
            return
        if self.drop_depth > 0:
            return
        if t == "br":
            self._buf.append("\n")
            return
        if t == "hr":
            self._flush()
            self.blocks.append(ParsedBlock(block_type="hr", text=""))
            return
        if t in {"img", "image"}:
            self._flush()
            attr_map = {k.lower(): (v or "") for k, v in attrs if not k.lower().startswith("on")}
            src = attr_map.get("src") or attr_map.get("xlink:href") or attr_map.get("href") or ""
            resolved = _resolve_epub_href(self.base_href, src)
            if resolved and resolved in self.valid_images:
                alt = attr_map.get("alt", "").strip()[:200]
                self.blocks.append(ParsedBlock(block_type="image", resource_href=resolved, image_alt=alt))
            return
        if t in self.BLOCK_TAGS:
            self._flush()
            self._current_tag = self.BLOCK_TAGS[t]

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.DROP_SUBTREE and self.drop_depth > 0:
            self.drop_depth -= 1
            return
        if self.drop_depth > 0:
            return
        if t in self.BLOCK_TAGS:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self.drop_depth > 0:
            return
        if data:
            self._buf.append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _parse_opf_metadata(root: ET.Element) -> tuple[str, str, str]:
    title = ""
    author = ""
    description = ""
    for el in root.iter():
        name = _local_name(el.tag)
        txt = "".join(el.itertext()).strip()
        if not txt:
            continue
        if name == "title" and not title:
            title = txt[:200]
        elif name == "creator" and not author:
            author = txt[:160]
        elif name == "description" and not description:
            description = txt[:2000]
    return title, author, description


def _parse_ncx_titles(zf: zipfile.ZipFile, ncx_path: str) -> dict[str, str]:
    raw = _safe_read_entry(zf, ncx_path)
    if not raw:
        return {}
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return {}
    titles: dict[str, str] = {}
    for np in root.iter():
        if _local_name(np.tag) != "navpoint":
            continue
        label = ""
        src = ""
        for child in np.iter():
            cname = _local_name(child.tag)
            if cname == "text" and not label:
                label = "".join(child.itertext()).strip()
            elif cname == "content" and not src:
                src = child.attrib.get("src", "")
        resolved = _resolve_epub_href(ncx_path, src)
        if resolved and label and resolved not in titles:
            titles[resolved] = label[:160]
    return titles


def _parse_nav_titles(zf: zipfile.ZipFile, nav_path: str) -> dict[str, str]:
    raw = _safe_read_entry(zf, nav_path)
    if not raw:
        return {}
    text = raw.decode("utf-8", errors="replace")
    titles: dict[str, str] = {}
    for m in re.finditer(r"<a\b[^>]*href=[\x27\"]([^\x27\"]+)[\x27\"][^>]*>(.*?)</a>", text, re.S | re.I):
        resolved = _resolve_epub_href(nav_path, html.unescape(m.group(1)))
        label = re.sub(r"<[^>]+>", "", html.unescape(m.group(2))).strip()
        if resolved and label and resolved not in titles:
            titles[resolved] = re.sub(r"\s+", " ", label)[:160]
    return titles


def _extract_epub_opf_and_spine(
    zf: zipfile.ZipFile,
) -> tuple[str, str, str, str, dict[str, dict[str, str]], list[str], str, str]:
    """解析 EPUB container.xml 与 OPF 主清单，返回路径、元数据、manifest 与 spine 顺序。"""
    container_bytes = _safe_read_entry(zf, "META-INF/container.xml")
    if not container_bytes:
        raise InvalidRequest("EPUB 缺少 META-INF/container.xml")
    try:
        container_root = ET.fromstring(container_bytes)
    except ET.ParseError as exc:
        raise InvalidRequest("EPUB container.xml 解析失败") from exc

    opf_path = ""
    for el in container_root.iter():
        if _local_name(el.tag) == "rootfile":
            opf_path = el.attrib.get("full-path", "").strip()
            if opf_path:
                break
    if not opf_path:
        raise InvalidRequest("EPUB 未指定 OPF 主文件")

    opf_bytes = _safe_read_entry(zf, opf_path)
    if not opf_bytes:
        raise InvalidRequest("EPUB 缺少 OPF 主文件")
    try:
        opf_root = ET.fromstring(opf_bytes)
    except ET.ParseError as exc:
        raise InvalidRequest("EPUB OPF 解析失败") from exc

    title, author, description = _parse_opf_metadata(opf_root)
    manifest: dict[str, dict[str, str]] = {}
    cover_id = ""
    spine_ids: list[str] = []
    toc_id = ""
    for el in opf_root.iter():
        name = _local_name(el.tag)
        if name == "meta" and el.attrib.get("name", "").lower() == "cover":
            cover_id = el.attrib.get("content", "").strip()
        elif name == "item":
            item_id = el.attrib.get("id", "").strip()
            href = el.attrib.get("href", "").strip()
            if item_id and href:
                manifest[item_id] = {
                    "href": href,
                    "media_type": el.attrib.get("media-type", "").strip().lower(),
                    "properties": el.attrib.get("properties", "").strip().lower(),
                }
        elif name == "spine":
            toc_id = el.attrib.get("toc", "").strip()
        elif name == "itemref":
            idref = el.attrib.get("idref", "").strip()
            if idref:
                spine_ids.append(idref)
    return opf_path, title, author, description, manifest, spine_ids, cover_id, toc_id


def parse_epub_bytes(raw: bytes, fallback_title: str = "未命名书籍") -> ParsedBook:
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(raw), "r")
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise InvalidRequest("EPUB 文件已损坏或不是有效的压缩包") from exc

    with zf_ctx as zf:
        _validate_zip_archive(zf)
        opf_path, title, author, description, manifest, spine_ids, cover_id, toc_id = _extract_epub_opf_and_spine(zf)

        # 收集通过 magic bytes 检验的包内图片
        resources: list[ParsedResource] = []
        valid_images: set[str] = set()
        cover_href: str | None = None
        for item_id, item in manifest.items():
            resolved = _resolve_epub_href(opf_path, item["href"])
            if not resolved:
                continue
            is_img = item["media_type"].startswith("image/") or "cover-image" in item["properties"]
            if not is_img:
                continue
            img_data = _safe_read_entry(zf, resolved)
            if not img_data or len(img_data) > MAX_IMAGE_BYTES:
                continue
            sniffed = sniff_image(img_data[:16])
            if not sniffed:
                continue
            mime, _ = sniffed
            if resolved not in valid_images:
                resources.append(ParsedResource(orig_href=resolved, mime_type=mime, data=img_data))
                valid_images.add(resolved)
            if (item_id == cover_id or "cover-image" in item["properties"]) and cover_href is None:
                cover_href = resolved

        # TOC 标题映射（EPUB3 nav 优先，兼容 EPUB2 ncx）
        toc_titles: dict[str, str] = {}
        for item in manifest.values():
            if "nav" in item["properties"].split():
                nav_resolved = _resolve_epub_href(opf_path, item["href"])
                if nav_resolved:
                    toc_titles.update(_parse_nav_titles(zf, nav_resolved))
        if toc_id and toc_id in manifest:
            ncx_resolved = _resolve_epub_href(opf_path, manifest[toc_id]["href"])
            if ncx_resolved:
                for k, v in _parse_ncx_titles(zf, ncx_resolved).items():
                    toc_titles.setdefault(k, v)

        chapters: list[ParsedChapter] = []
        for idref in spine_ids:
            item = manifest.get(idref)
            if not item:
                continue
            ch_href = _resolve_epub_href(opf_path, item["href"])
            if not ch_href:
                continue
            xhtml_bytes = _safe_read_entry(zf, ch_href)
            if not xhtml_bytes:
                continue
            parser = _SafeXhtmlParser(ch_href, valid_images)
            parser.feed(xhtml_bytes.decode("utf-8", errors="replace"))
            parser.close()
            if not parser.blocks:
                continue
            ch_title = toc_titles.get(ch_href, "")
            if not ch_title:
                for blk in parser.blocks:
                    if blk.block_type in {"h1", "h2", "h3"} and blk.text:
                        ch_title = blk.text[:120]
                        break
            if not ch_title:
                ch_title = f"第 {len(chapters) + 1} 节"
            chapters.append(ParsedChapter(title=ch_title, href=ch_href, blocks=parser.blocks))

        if not chapters:
            raise InvalidRequest("EPUB 未解析出任何可读正文内容")

    return ParsedBook(
        format="epub",
        title=title or fallback_title,
        author=author,
        description=description,
        encoding="utf-8",
        chapter_pattern=None,
        chapters=chapters,
        resources=resources,
        cover_href=cover_href,
    )


def detect_txt_encoding(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return "utf-16"
    for enc in ("utf-8", "gb18030", "big5", "shift_jis"):
        try:
            raw.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "utf-8"


def _compile_chapter_pattern(pattern: str | None) -> tuple[str, re.Pattern[str]]:
    user_pat = (pattern or "").strip()
    if user_pat and len(user_pat) > MAX_CHAPTER_PATTERN_LEN:
        raise InvalidRequest(f"分章正则过长（最多 {MAX_CHAPTER_PATTERN_LEN} 字符）")
    raw_pat = user_pat or DEFAULT_TXT_CHAPTER_PATTERN
    try:
        compiled = re.compile(raw_pat)
    except re.error as exc:
        raise InvalidRequest(f"分章正则无效：{exc}") from exc
    return raw_pat, compiled


def _decode_txt(raw: bytes, encoding: str | None) -> tuple[str, str]:
    chosen = (encoding or "").strip().lower()
    if chosen:
        if chosen not in ALLOWED_ENCODINGS:
            raise InvalidRequest(f"不支持的编码：{chosen}")
        return chosen, raw.decode(chosen, errors="replace")
    detected = detect_txt_encoding(raw)
    return detected, raw.decode(detected, errors="replace")


def parse_txt_bytes(
    raw: bytes,
    *,
    fallback_title: str = "未命名书籍",
    encoding: str | None = None,
    chapter_pattern: str | None = None,
) -> ParsedBook:
    used_enc, text = _decode_txt(raw, encoding)
    used_pat, regex = _compile_chapter_pattern(chapter_pattern)
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")

    chapters: list[ParsedChapter] = []
    cur_title = "正文"
    cur_blocks: list[ParsedBlock] = []
    chapter_matched = False

    def flush() -> None:
        if cur_blocks:
            chapters.append(ParsedChapter(title=cur_title[:160], href=f"txt:{len(chapters)}", blocks=list(cur_blocks)))
            cur_blocks.clear()

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if len(line) <= 100 and regex.match(line):
            flush()
            chapter_matched = True
            cur_title = line
            cur_blocks.append(ParsedBlock(block_type="h2", text=line))
        else:
            cur_blocks.append(ParsedBlock(block_type="p", text=line))
    flush()

    if not chapters:
        raise InvalidRequest("TXT 文件为空或没有可读内容")
    if not chapter_matched and len(chapters) == 1:
        chapters[0].title = fallback_title[:120]

    return ParsedBook(
        format="txt",
        title=fallback_title[:200],
        author="",
        description="",
        encoding=used_enc,
        chapter_pattern=used_pat,
        chapters=chapters,
        resources=[],
        cover_href=None,
    )


def preview_txt_split(
    raw: bytes,
    *,
    fallback_title: str = "未命名书籍",
    encoding: str | None = None,
    chapter_pattern: str | None = None,
) -> dict[str, Any]:
    parsed = parse_txt_bytes(
        raw,
        fallback_title=fallback_title,
        encoding=encoding,
        chapter_pattern=chapter_pattern,
    )
    sample_chapters = []
    for i, ch in enumerate(parsed.chapters[:40]):
        preview_lines = [b.text for b in ch.blocks if b.text][:2]
        sample_chapters.append({
            "chapter_index": i,
            "title": ch.title,
            "paragraph_count": len(ch.blocks),
            "preview": " / ".join(preview_lines)[:160],
        })
    return {
        "encoding": parsed.encoding,
        "chapter_pattern": parsed.chapter_pattern,
        "chapter_count": len(parsed.chapters),
        "paragraph_count": sum(len(c.blocks) for c in parsed.chapters),
        "chapters": sample_chapters,
        "truncated": len(parsed.chapters) > 40,
    }
