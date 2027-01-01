"""沿途书店沿用读书室工具组与自主唤醒许可。"""
from . import reading_bookshop


def _tool(name, description, fields, required=()):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": fields,
                       "required": list(required), "additionalProperties": False},
    }}


DEFINITIONS = [
    _tool("reading_bookshop", "逛沿途书店，查看已接入开放书源、待带回的心愿（wishes）、已被带回的原始心愿与是否可打开阅读（fulfilled_wishes）、对方给你的推荐及最近带回的书。可按兴趣使用，无需定期执行。", {}),
    _tool("reading_search_books", "在已接入的开放书源中按关键词、书名或作者动态搜索作品，支持翻页。仅返回精简书目信息，不会自动下载或入架。",
          {
              "query": {"type": "string", "description": "关键词、书名或作者（1–120 字）", "maxLength": 120},
              "source": {"type": "string", "description": "书源标识：zh_wikisource（默认，中文维基文库）、en_wikisource（英文维基文库）、thoth_oa（Thoth 开放专著 EPUB）或 all（跨源检索）"},
              "search_mode": {"type": "string", "enum": ["all", "title", "author"], "description": "检索方式：all 综合（默认）、title 按书名、author 按作者（优先使用书源作者分类，无分类时自动回退综合检索）"},
              "page": {"type": "integer", "minimum": 1, "maximum": 20},
              "limit": {"type": "integer", "minimum": 1, "maximum": 10},
          }, ("query",)),
    _tool("reading_bring_book", "用已接入书源标识（source）和搜索结果中的作品编号（work_id），把你想读的作品带回自己的私人书架。不接受任意网址，不会自动开读、改权限或发邀请。",
          {"source": {"type": "string"}, "work_id": {"type": "string"}}, ("source", "work_id")),
    _tool("reading_recommend_book", "给对方推荐一本书，在推荐书单留言。仅写书目信息，不会授予权限、取书或发起共读。",
          {"title": {"type": "string", "maxLength": 200}, "author": {"type": "string", "maxLength": 160},
           "reason": {"type": "string", "maxLength": 600}}, ("title",)),
    _tool("reading_leave_wish", "遇到未接入来源、联网发现但暂不能直接带回的作品或任何想读的心愿时，可以留书单。全部字段可选，一句话即可，不强制跨源核验；参考网址仅作文字线索，不会访问或代下载，也不会催办。",
          {k: {"type": "string", "description": v} for k, v in {
              "title": "书名（可选）", "author": "作者（可选）", "edition": "译者或版本（可选）",
              "found_via": "发现来源，如书评、网站或某次联网搜索（可选）",
              "reason": "想读的原因或随手留一句（可选）",
              "url_hint": "参考网页或可能的下载网址，仅作文字线索（可选）",
          }.items()}),
]
NAMES = {item["function"]["name"] for item in DEFINITIONS}


def execute(settings, persona_id, name, args, autonomy_ctx):
    if name == "reading_bookshop":
        return reading_bookshop.overview(settings, persona_id, as_persona=True, autonomy_ctx=autonomy_ctx)
    if name == "reading_search_books":
        return reading_bookshop.search_books(settings, persona_id, args, autonomy_ctx=autonomy_ctx)
    if name == "reading_recommend_book":
        return reading_bookshop.recommend(settings, persona_id, args, autonomy_ctx=autonomy_ctx)
    if name == "reading_leave_wish":
        return reading_bookshop.leave_wish(settings, persona_id, args, autonomy_ctx=autonomy_ctx)
    return reading_bookshop.fetch_work(settings, persona_id, args, autonomy_ctx=autonomy_ctx)
