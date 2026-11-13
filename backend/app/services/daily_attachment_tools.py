"""日常区附件读取工具（方案 §9；审计 P1-2 修复）。

让模型能真正读到用户上传的文件内容：``read_attachment(asset_id, locator, limit)``。
文件路径只解决定位，内容必须读取才能被模型理解——不能把路径文本当成已经看过。

首版范围（明确声明，不宣称完整工具箱验收）：
- 支持：UTF-8 文本族（text/*、JSON、Markdown、CSV、日志等）按行读取；
  CSV 按记录分页；PDF 在 pypdf 可用且有文本层时按页提取，否则明确报错。
- 不支持：DOCX/XLSX（后续扩展）、扫描 PDF OCR、search_attachment（后续）。
- 归属：同人格 + 同会话 + 已随消息发出（staging 不可读）+ status=ready。
  跨会话读取（经已授权记忆来源）依赖 read_grants 机制，列为未包含范围。
- 限额：单次输出字符上限、行/页/记录数上限；无独立全局计数，复用工具循环
  既有轮次/次数策略（方案 §9"不在上下文模块另设一套全局调用次数"）。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
from bisect import bisect_right
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import Conflict, InvalidRequest, NotFound

# 单次读取输出上限（字符）。截断时返回 next_locator，模型可继续读取。
MAX_READ_OUTPUT_CHARS = 8_000
DEFAULT_LOCATOR_LIMIT = 200
MAX_LOCATOR_LIMIT = 500

TEXTUAL_MIME_PREFIXES = ("text/",)
TEXTUAL_MIME_EXACT = {
    "application/json", "application/markdown",
    "application/csv", "application/x-csv",
    "application/x-ndjson", "application/yaml", "application/x-yaml",
}
PDF_MIME = "application/pdf"

#: 解析器版本：提取口径变化时递增，旧缓存按旧版本解释（预留字段）。
PARSER_VERSION = "v1"


def _is_textual(mime: str) -> bool:
    return mime.startswith(TEXTUAL_MIME_PREFIXES) or mime in TEXTUAL_MIME_EXACT


def _load_readable_asset(
    conn: sqlite3.Connection, settings: Settings,
    persona_id: str, conversation_id: str, asset_id: str,
) -> tuple[dict[str, Any], str]:
    """校验归属与状态，返回 (资源行, 原件绝对路径)。任何一环不满足明确报错。"""
    from ..security import PathSecurityError, resolve_within

    row = conn.execute("SELECT * FROM daily_assets WHERE id=?", (asset_id,)).fetchone()
    if row is None or row["persona_id"] != persona_id:
        raise NotFound("附件不存在")
    asset = dict(row)
    if asset["conversation_id"] != conversation_id:
        # 跨会话读取（经已授权来源）未包含在首版范围：明确拒绝，不静默放行。
        raise InvalidRequest("附件属于其他会话；首版只支持读取当前会话的附件")
    if asset["kind"] != "file":
        raise InvalidRequest("该资源不是文件（图片请通过消息媒体直接查看）")
    if asset["status"] != "ready":
        raise Conflict(f"附件当前不可用（status={asset['status']}）")
    # staging 不可读（方案 §9）：未随消息发出的资源，不能因模型猜到 ID 而访问。
    bound = conn.execute(
        "SELECT 1 FROM daily_message_assets WHERE asset_id=? LIMIT 1", (asset_id,),
    ).fetchone()
    if bound is None:
        raise Conflict("附件尚未随消息发送，暂不可读取")
    try:
        path = resolve_within(
            settings.daily_media_dir,
            settings.daily_media_dir / str(asset["storage_relpath"]),
        )
    except PathSecurityError as exc:
        raise InvalidRequest(f"附件路径越界：{exc}") from exc
    if not path.is_file():
        raise Conflict("附件原件缺失")
    return asset, str(path)


def _paginate_units(
    units: list[str], unit_type: str, start: int, limit: int,
    char_offset: int, separator: str, char_cursor: int | None,
) -> dict[str, Any]:
    """渲染文本切片分页：content 恒为「单位以分隔符 join」后的连续切片。

    页与页是同一条渲染文本上的相邻区间，因此跨页**直接拼接**必然无损：
    分隔符在切片内部自然保留——满容量边界、空单位、多字符分隔符、单位
    内截断全部一致，无需任何页缝补丁（扩展复核 4e70ae2 第 3 项）。
    ``next_locator.char_cursor`` 是渲染文本里的绝对字符偏移，原样传回即
    续读；``start`` 仅供人读（下一页起始单位号）。``limit`` 仍限制单页
    最多跨越的单位数。
    """
    empty: dict[str, Any] = {
        "content": "", "truncated": False, "next_locator": None,
        "total_units": 0, "read_units": 0,
    }
    total = len(units)
    if total == 0:
        return empty
    rendered = separator.join(units)
    unit_starts: list[int] = []
    offset = 0
    for unit in units:
        unit_starts.append(offset)
        offset += len(unit) + len(separator)
    if char_cursor is not None:
        if char_cursor < 0 or char_cursor > len(rendered):
            raise InvalidRequest(
                f"locator.char_cursor 越界：渲染文本共 {len(rendered)} 字")
        if char_cursor == len(rendered):
            return {**empty, "total_units": total}
        cut_start = char_cursor
    else:
        if start > total:
            raise InvalidRequest(
                f"起始{unit_type}越界：共 {total} 个单位，请求从第 {start} 个开始")
        cut_start = char_offset
        for unit in units[:start - 1]:
            cut_start += len(unit) + len(separator)
    # cut_start 所在单位。游标恰好落在某单位末尾（= 分隔符起点）时视作
    # 下一页从下一单位开始：分隔符区间计入下一页（补充审计 9235cab P2）。
    # 否则 limit=1 的合法续读会把游标仍定位在上一个已读完的单位，本页
    # 可写区间为空，返回空正文 + truncated=False 的错误 EOF。
    idx = bisect_right(unit_starts, cut_start) - 1
    if idx < 0:
        idx = 0
    if idx + 1 < total and unit_starts[idx] + len(units[idx]) == cut_start:
        idx += 1
    last_allowed = min(idx + limit, total)
    # 进展保证：只要 cut_start 之后还有渲染文本，本页就必须产出非空切片。
    # 空单位不占字符，limit 卡在空单位尾巴上时允许越过一个空单位取到内容
    # ——字符上限不受影响（空单位贡献零字符），误报 EOF 比多读一个空单位
    # 严重得多。
    while (
        last_allowed < total
        and unit_starts[last_allowed - 1] + len(units[last_allowed - 1]) <= cut_start
    ):
        last_allowed += 1
    range_end = unit_starts[last_allowed - 1] + len(units[last_allowed - 1])
    cut_end = min(cut_start + MAX_READ_OUTPUT_CHARS, range_end, len(rendered))
    if cut_end <= cut_start:
        return {**empty, "total_units": total}
    content = rendered[cut_start:cut_end]
    truncated = cut_end < len(rendered)
    read_units = sum(
        1 for i in range(idx, last_allowed)
        if unit_starts[i] < cut_end
        and unit_starts[i] + len(units[i]) > cut_start
    )
    next_locator: dict[str, Any] | None = None
    if truncated:
        # cut_end 所在单位号（人读），char_cursor 才是续读的权威游标。
        next_idx = bisect_right(unit_starts, cut_end) - 1
        if next_idx >= 0 and unit_starts[next_idx] + len(units[next_idx]) == cut_end:
            next_idx += 1  # 恰好落在单位末尾：下一页从下一单位开始
        next_locator = {"type": unit_type, "start": next_idx + 1,
                        "char_cursor": cut_end}
    return {
        "content": content, "truncated": truncated,
        "next_locator": next_locator, "total_units": total,
        "read_units": read_units,
    }


def _read_text_lines(
    path: str, mime: str, start: int, limit: int,
    char_offset: int, char_cursor: int | None,
) -> dict[str, Any]:
    """UTF-8 文本族按行读取。编码不符明确报错，不做编码猜测。"""
    try:
        raw = open(path, "rb").read()
    except OSError as exc:
        raise Conflict(f"读取附件原件失败：{exc}") from None
    for encoding in ("utf-8", "utf-8-sig"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise Conflict(
            "附件不是有效的 UTF-8 文本；当前版本只支持 UTF-8 文本族，"
            "不自动猜测其他编码"
        )
    return _paginate_units(
        text.splitlines(), "line", start, limit, char_offset, "\n", char_cursor)


def _read_csv_records(
    path: str, start: int, limit: int,
    char_offset: int, char_cursor: int | None,
) -> dict[str, Any]:
    """CSV 按记录（而非物理换行）分页：引号内换行不算新记录。"""
    try:
        with open(path, newline="", encoding="utf-8-sig") as handle:
            records = list(csv.reader(handle))
    except UnicodeDecodeError:
        raise Conflict("CSV 不是有效的 UTF-8；当前版本只支持 UTF-8") from None
    except csv.Error as exc:
        raise Conflict(f"CSV 解析失败：{exc}") from None
    except OSError as exc:
        raise Conflict(f"读取附件原件失败：{exc}") from None
    units = [json.dumps(record, ensure_ascii=False) for record in records]
    return _paginate_units(
        units, "record", start, limit, char_offset, "\n", char_cursor)


def _read_pdf_pages(
    path: str, start: int, limit: int,
    char_offset: int, char_cursor: int | None,
) -> dict[str, Any]:
    """PDF 文本层按页提取；无 pypdf 或无文本层明确报错，不假装成功。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise Conflict("服务器未安装 PDF 文本提取组件，无法读取该附件") from None
    try:
        reader = PdfReader(path)
        pages = [page.extract_text() or "" for page in reader.pages]
    except Exception as exc:  # noqa: BLE001 —— 解析失败按错误返回
        raise Conflict(f"PDF 解析失败：{type(exc).__name__}") from None
    if not pages:
        raise Conflict("PDF 没有任何页面")
    if not any(page.strip() for page in pages):
        raise Conflict("整个 PDF 都没有文本层（可能是扫描件）；本版本不做 OCR")
    total = len(pages)
    if start > total and char_cursor is None:
        raise InvalidRequest(f"起始页越界：PDF 共 {total} 页，请求从第 {start} 页开始")
    # 页标签带原始页号，切片内自然保留；分隔符为双换行。
    units = [f"[第 {no} 页]\n{page}" for no, page in enumerate(pages, 1)]
    return _paginate_units(
        units, "page", start, limit, char_offset, "\n\n", char_cursor)


def execute_read_attachment(
    settings: Settings, persona_id: str, conversation_id: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """read_attachment 工具执行入口。返回结构化结果，错误以异常类型区分。"""
    asset_id = str(args.get("asset_id") or "")
    if not asset_id:
        raise InvalidRequest("缺少 asset_id")
    locator = args.get("locator")
    if locator is None:
        locator = {}
    if not isinstance(locator, dict):
        raise InvalidRequest("locator 必须是对象，如 {\"type\": \"line\", \"start\": 1}")
    limit_raw = args.get("limit", DEFAULT_LOCATOR_LIMIT)
    try:
        limit = int(limit_raw)
    except (TypeError, ValueError):
        raise InvalidRequest("limit 必须是整数") from None
    if limit < 1 or limit > MAX_LOCATOR_LIMIT:
        raise InvalidRequest(f"limit 必须在 1 到 {MAX_LOCATOR_LIMIT} 之间")

    conn = connect(settings.db_path)
    try:
        asset, path = _load_readable_asset(
            conn, settings, persona_id, conversation_id, asset_id)
    finally:
        conn.close()

    mime = str(asset["mime_type"] or "").split(";")[0].strip().lower()
    if mime == PDF_MIME:
        unit_type = "page"
    elif "csv" in mime:
        # CSV 优先按记录分页（方案 §9），locator.type 可显式改为 line。
        unit_type = str(locator.get("type") or "record")
    elif _is_textual(mime):
        unit_type = str(locator.get("type") or "line")
    else:
        raise InvalidRequest(
            f"暂不支持的文件格式：{mime or '未知'}。"
            "首版支持 UTF-8 文本族、JSON、CSV 与文本层 PDF"
        )

    default_start = {"page": 1, "record": 1, "line": 1}
    if unit_type not in default_start:
        raise InvalidRequest(
            f"locator.type 只能是 line、record 或 page，收到：{unit_type}"
        )
    try:
        start = int(locator.get("start", default_start[unit_type]))
    except (TypeError, ValueError):
        raise InvalidRequest("locator.start 必须是整数") from None
    if start < 1:
        raise InvalidRequest("locator.start 从 1 开始")
    try:
        char_offset = int(locator.get("char_offset") or 0)
    except (TypeError, ValueError):
        raise InvalidRequest("locator.char_offset 必须是整数") from None
    if char_offset < 0:
        raise InvalidRequest("locator.char_offset 不能为负")
    char_cursor_raw = locator.get("char_cursor")
    char_cursor: int | None = None
    if char_cursor_raw is not None:
        try:
            char_cursor = int(char_cursor_raw)
        except (TypeError, ValueError):
            raise InvalidRequest("locator.char_cursor 必须是整数") from None
        if char_cursor < 0:
            raise InvalidRequest("locator.char_cursor 不能为负")

    if unit_type == "page":
        result = _read_pdf_pages(path, start, limit, char_offset, char_cursor)
    elif unit_type == "record":
        result = _read_csv_records(path, start, limit, char_offset, char_cursor)
    else:
        result = _read_text_lines(path, mime, start, limit, char_offset, char_cursor)

    locator_echo: dict[str, Any] = {"type": unit_type, "start": start}
    if char_offset:
        locator_echo["char_offset"] = char_offset
    if char_cursor is not None:
        locator_echo["char_cursor"] = char_cursor

    return {
        "asset_id": asset_id,
        "sha256": asset["sha256"],
        "mime_type": mime,
        "original_filename": asset["original_filename"],
        "parser_version": PARSER_VERSION,
        "locator": locator_echo,
        "limit": limit,
        "truncated": result["truncated"],
        "next_locator": result["next_locator"],
        "total_units": result["total_units"],
        "read_units": result["read_units"],
        "content": result["content"],
    }
