"""沿途书店开放书源注册表与统一接口。

新书源只需实现 search / normalize_work_id / fetch 并注册到 SOURCES；
不再以固定作品名单或预登记全文哈希作为新作品的准入条件。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from ..errors import InvalidRequest
from . import reading_source_thoth as thoth_oa
from . import reading_source_zh_wikisource as wikisource

SOURCE = wikisource.SOURCE_ID


@dataclass(frozen=True)
class SampleWork:
    alias: str
    work_id: str
    title: str
    author: str


@dataclass(frozen=True)
class BookSourceAdapter:
    source_id: str
    name: str
    scope: str
    formats: tuple[str, ...]
    license: str
    search_fn: Callable[..., dict[str, Any]]
    fetch_fn: Callable[[str], dict[str, Any]]
    aliases: dict[str, str]
    samples: tuple[SampleWork, ...]

    def normalize_work_id(self, raw_id: str) -> str:
        clean = (raw_id or "").strip()
        if not clean:
            raise InvalidRequest("请提供作品编号")
        if "://" in clean or clean.startswith("//"):
            raise InvalidRequest("下载工具只接受书源作品编号，不接受任意网址")
        return self.aliases.get(clean, clean)

    def info(self) -> dict[str, Any]:
        return {
            "source": self.source_id,
            "name": self.name,
            "scope": self.scope,
            "formats": list(self.formats),
            "license": self.license,
            "samples": [
                {"source": self.source_id, "work_id": s.work_id, "title": s.title, "author": s.author, "alias": s.alias}
                for s in self.samples
            ],
        }


RECOMMENDED_SAMPLES = (
    SampleWork("loushiming", "page:9943", "陋室銘", "劉禹錫"),
    SampleWork("yueyanglou", "page:7659", "岳陽樓記", "范仲淹"),
    SampleWork("chengtian", "page:25881", "記承天寺夜遊", "蘇軾"),
)

# 兼容旧入口读取的推荐样本表（不再作为准入白名单）
WORKS = {s.alias: s for s in RECOMMENDED_SAMPLES}

SOURCES: dict[str, BookSourceAdapter] = {
    wikisource.SOURCE_ID: BookSourceAdapter(
        source_id=wikisource.SOURCE_ID,
        name=wikisource.SOURCE_LABEL,
        scope="支持动态检索（all / title / author）；可带回完整单篇及目录清晰、无缺章且 ≤30 篇的多章节作品。",
        formats=("txt",),
        license="原作公有领域；维基文库整理版 CC BY-SA 4.0",
        search_fn=lambda q, **kw: wikisource.search_zh_wikisource(q, **kw),
        fetch_fn=lambda wid: wikisource.fetch_zh_wikisource(wid),
        aliases={s.alias: s.work_id for s in RECOMMENDED_SAMPLES},
        samples=RECOMMENDED_SAMPLES,
    ),
    wikisource.EN_SOURCE_ID: BookSourceAdapter(
        source_id=wikisource.EN_SOURCE_ID,
        name=wikisource.EN_SOURCE_LABEL,
        scope="支持英文公版经典动态检索（all / title / author）；可带回完整单篇及目录清晰、无缺章且 ≤30 篇的多章节作品。",
        formats=("txt",),
        license="原作公有领域；维基文库整理版 CC BY-SA 4.0",
        search_fn=lambda q, **kw: wikisource.search_en_wikisource(q, **kw),
        fetch_fn=lambda wid: wikisource.fetch_en_wikisource(wid),
        aliases={},
        samples=(),
    ),
    thoth_oa.SOURCE_ID: BookSourceAdapter(
        source_id=thoth_oa.SOURCE_ID,
        name=thoth_oa.SOURCE_LABEL,
        scope="通过 Thoth 官方开放书目检索 punctum books 与 LSE Press 专著，仅开放具备已验证直链且 ≤20 MB 的 CC 许可 EPUB 带回。",
        formats=("epub",),
        license="元数据 CC0；正书按单本 Creative Commons 许可（随书附带）",
        search_fn=lambda q, **kw: thoth_oa.search_thoth_oa(q, **kw),
        fetch_fn=lambda wid: thoth_oa.fetch_thoth_oa(wid),
        aliases={},
        samples=(),
    ),
}


def source_display_name(source_id: str) -> str:
    clean = (source_id or "").strip()
    if clean == "local":
        return "本地导入"
    adapter = SOURCES.get(clean)
    return adapter.name if adapter else clean


def get_source(source_id: str | None) -> BookSourceAdapter:
    key = (source_id or SOURCE).strip()
    adapter = SOURCES.get(key)
    if adapter is None:
        supported = "、".join(SOURCES.keys())
        raise InvalidRequest(f"暂未接入书源「{key}」，当前仅支持：{supported}；跨源搜索请用 all，其他来源请留下书单")
    return adapter


def list_sources_info() -> list[dict[str, Any]]:
    return [adapter.info() for adapter in SOURCES.values()]


def list_sample_catalog() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for adapter in SOURCES.values():
        for s in adapter.samples:
            out.append({"source": adapter.source_id, "work_id": s.work_id, "title": s.title, "author": s.author})
    return out


def normalize_work_id(source_id: str, work_id: str) -> str:
    return get_source(source_id).normalize_work_id(work_id)


def _plan_cross_source_slots(totals: list[int], g_start: int, g_end: int) -> list[tuple[int, int]]:
    grand_total = sum(totals)
    start = max(0, g_start)
    end = min(g_end, grand_total)
    if start >= end:
        return []
    lo, hi = 0, max(totals)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if sum(min(t, mid) for t in totals) <= start:
            lo = mid
        else:
            hi = mid - 1
    skip = start - sum(min(t, lo) for t in totals)
    need = end - start
    slots: list[tuple[int, int]] = []
    round_idx = lo
    while len(slots) < need:
        for src_idx, total in enumerate(totals):
            if total <= round_idx:
                continue
            if skip > 0:
                skip -= 1
                continue
            slots.append((src_idx, round_idx))
            if len(slots) == need:
                break
        round_idx += 1
    return slots


def _fetch_source_chunked(
    adapter: BookSourceAdapter, query: str, search_mode: str,
    positions: list[int], chunk_size: int, prefetched: dict[int, dict[str, Any]],
) -> dict[int, dict[str, Any]]:
    by_pos = dict(prefetched)
    needed_pages = sorted({(pos // chunk_size) + 1 for pos in positions if pos not in by_pos})
    for page_num in needed_pages:
        if page_num > 20:
            continue
        res = adapter.search_fn(query, search_mode=search_mode, page=page_num, limit=chunk_size)
        base = (page_num - 1) * chunk_size
        for offset, item in enumerate(res.get("items") or []):
            by_pos[base + offset] = item
    return by_pos


def _search_all_sources(query: str, *, search_mode: str, page: int, limit: int) -> dict[str, Any]:
    sids = list(SOURCES.keys())
    safe_page = max(1, min(int(page), 20))
    safe_limit = max(1, min(int(limit), 10))
    g_start = (safe_page - 1) * safe_limit
    g_end = safe_page * safe_limit

    totals: list[int] = []
    prefetched: dict[int, dict[int, dict[str, Any]]] = {}
    source_errors: dict[str, str] = {}
    probe_limit = safe_limit if safe_page == 1 else 1
    for idx, sid in enumerate(sids):
        try:
            res = SOURCES[sid].search_fn(query, search_mode=search_mode, page=1, limit=probe_limit)
            raw_items = res.get("items") or []
            totals.append(max(int(res.get("total_hits") or 0), len(raw_items)))
            if safe_page == 1 or safe_limit == 1:
                prefetched[idx] = {pos: item for pos, item in enumerate(raw_items)}
            else:
                prefetched[idx] = {}
        except InvalidRequest as exc:
            totals.append(0)
            source_errors[sid] = str(exc)

    slots = _plan_cross_source_slots(totals, g_start, g_end)
    pos_by_src: dict[int, list[int]] = {}
    for src_idx, local_pos in slots:
        pos_by_src.setdefault(src_idx, []).append(local_pos)

    fetched: dict[int, dict[int, dict[str, Any]]] = {}
    for src_idx, positions in pos_by_src.items():
        sid = sids[src_idx]
        try:
            fetched[src_idx] = _fetch_source_chunked(
                SOURCES[sid], query, search_mode, positions, safe_limit, prefetched.get(src_idx, {}),
            )
        except InvalidRequest as exc:
            source_errors[sid] = str(exc)
            fetched[src_idx] = {}

    items: list[dict[str, Any]] = []
    for src_idx, local_pos in slots:
        hit = fetched.get(src_idx, {}).get(local_pos)
        if hit is not None:
            items.append(hit)

    grand_total = sum(totals)
    out: dict[str, Any] = {
        "source": "all", "source_label": "已接入开放书源（跨源检索）",
        "query": (query or "").strip(), "search_mode": (search_mode or "all").strip().lower(),
        "page": safe_page, "limit": safe_limit, "total_hits": grand_total,
        "has_more": safe_page < 20 and g_end < grand_total,
        "items": items,
    }
    if source_errors:
        out["source_errors"] = source_errors
    return out


def search_books(
    source_id: str | None, query: str, *, search_mode: str = "all", page: int = 1, limit: int = 6,
) -> dict[str, Any]:
    key = (source_id or SOURCE).strip()
    if key == "all":
        return _search_all_sources(query, search_mode=search_mode, page=page, limit=limit)
    return get_source(key).search_fn(query, search_mode=search_mode, page=page, limit=limit)


def fetch_work(source_id: str, work_id: str) -> dict[str, Any]:
    adapter = get_source(source_id)
    canonical = adapter.normalize_work_id(work_id)
    return adapter.fetch_fn(canonical)
