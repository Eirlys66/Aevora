"""日常内置工具声明与按配置组装的目录；执行与授权由调用方负责。"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from . import daily_memory_import_tools, daily_autonomy_tools, daily_builtin_tools, daily_executor, daily_studio_tools, daily_tool_experience_tools, reading_tools, daily_toolset, daily_web_tools

MEMORY_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_worldbook_sections",
            "description": "主动查询当前人格世界书自定义提示词块的目录（含 active 与 on_demand）。目录含 block_id、标题、模式、字数和版本，不含正文；disabled 条目不可见。",
            "parameters": {"type": "object", "properties": {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_worldbook_section",
            "description": "主动读取当前人格世界书的指定提示词块（active 或 on_demand）。active 块已常驻上下文通常无需重复读；on_demand 块只有通过此工具主动读取后才会进入上下文。每次最多返回 5000 字符。",
            "parameters": {"type": "object", "properties": {
                "block_id": {"type": "string", "minLength": 1},
            }, "required": ["block_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_memories",
            "description": "主动浏览或搜索当前人格的原子记忆。省略 query 按更新时间分页；传问题或关键词直接检索相关条目。只返回 ID、标题、类型和短摘要，正文用 read_memory，原话用 read_memory_sources；不含私密信件。",
            "parameters": {"type": "object", "properties": {
                "query": {"type": "string", "minLength": 1, "maxLength": 500,
                          "description": "要查找的问题或关键词；搜索在有界相关结果中分页，不代表全部匹配。"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_memory_emotion_cards",
            "description": "查看一条记忆挂靠的心语卡目录；只返回标题、时间和版本号，不返回卡片正文。每次最多 5 张。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5},
            }, "required": ["memory_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_topic_emotion_cards",
            "description": "查看一个主题摘要挂靠的心语卡目录；只返回标题、类型和版本号，不返回卡片正文。每次最多 5 张。",
            "parameters": {"type": "object", "properties": {
                "topic_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5},
            }, "required": ["topic_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_topic_emotion_card",
            "description": "读取挂在主题摘要下的一张心语卡的当前或指定历史版本。正文每次最多 2500 字符，且单轮所有心语卡正文合计最多 12000 字符。",
            "parameters": {"type": "object", "properties": {
                "topic_id": {"type": "string"},
                "card_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 2500},
            }, "required": ["topic_id", "card_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_emotion_card_revisions",
            "description": "查看指定心语卡的修订记录，只返回版本号、标题和时间；每次最多 5 个版本。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
                "card_id": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5},
            }, "required": ["memory_id", "card_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_memory_emotion_card",
            "description": "读取一张心语卡的当前或指定历史版本。正文每次最多 2500 字符，且单轮所有心语卡正文合计最多 12000 字符。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
                "card_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 2500},
            }, "required": ["memory_id", "card_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_memory",
            "description": "读取一条原子记忆正文、版本和来源数量；来源索引与原文通过 read_memory_sources 按需读取。给 revision_id 可读指定历史版本，正文较长时用 offset_chars 分段读取。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 8000},
            }, "required": ["memory_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_memory_revisions",
            "description": "查看一条原子记忆的历史版本，用于回溯同一话题不同阶段。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
            }, "required": ["memory_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_memory_sources",
            "description": "追溯指定原子记忆版本的 T0 原文。传 query 按问题或关键词搜索该版本关联的原文正文，返回命中句与前后文；不搜索索引关键词，搜不到正常返回空结果，可换词重试。省略 query/source_refs 返回分页关键词分组索引，组内 source_refs 可整组读取；ref 是首条原始编号。传 source_refs 读取完整原消息，与 query 互斥。搜索为本地词面匹配，不保证同义改写命中。前后文保留角色与编号；索引不算已读，搜索实际返回的片段算已读来源。最多 20 条原消息、单轮正文累计 60000 字符。",
            "parameters": {"type": "object", "properties": {
                "memory_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "source_refs": {"type": "array", "items": {"type": "integer", "minimum": 1}, "maxItems": 20},
                "query": {"type": "string", "minLength": 1, "maxLength": 500},
                "context_sentences": {"type": "integer", "minimum": 0, "maximum": 3,
                                      "description": "搜索命中句前后各保留几句，默认 2；只跨连续的同会话来源。"},
                "offset": {"type": "integer", "minimum": 0,
                           "description": "分组索引或搜索结果窗口的偏移，默认 0。"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 20,
                          "description": "分组索引或搜索窗口的每页数量，默认 10；过长结果会标明截断，有后页时用返回的 next_offset 继续。"},
            }, "required": ["memory_id", "revision_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_topic_digests",
            "description": "按主题浏览或搜索当前人格的主题摘要目录；只返回主题名与当前版本信息，不返回正文。每次最多 5 条。省略 query 按创建时间分页浏览；传问题或关键词则搜索主题摘要，返回匹配段落的摘录。",
            "parameters": {"type": "object", "properties": {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5},
                "query": {"type": "string", "maxLength": 500,
                          "description": "要查找的问题或关键词；提供时进入搜索模式并返回匹配段落的摘录。"},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_topic_digest",
            "description": "读取一个主题摘要的当前或指定历史版本正文，附来源索引（直接引用与沿革继承分组）。正文较长时用 offset_chars 分段读取，单次最多 8000 字符。",
            "parameters": {"type": "object", "properties": {
                "topic_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 8000},
            }, "required": ["topic_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_topic_digest_revisions",
            "description": "查看一个主题摘要的历史版本列表（版本号、标题、状态、时间），用于回溯主题结论随时间的演变。",
            "parameters": {"type": "object", "properties": {
                "topic_id": {"type": "string"},
            }, "required": ["topic_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_topic_digest_sources",
            "description": "读取一个主题摘要版本的来源明细，直接引用与沿革继承分开返回；每条含原子记忆与冻结的修订 ID，可再用 read_memory_sources 追溯 T0 原文。",
            "parameters": {"type": "object", "properties": {
                "topic_id": {"type": "string"},
                "revision_id": {"type": "string"},
            }, "required": ["topic_id", "revision_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_self_awareness",
            "description": "按标题浏览当前人格的 T3 自我觉察。普通回忆只查活跃项；用户明确询问旧感悟时可把 include_inactive 设为 true。每次最多 5 条。",
            "parameters": {"type": "object", "properties": {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 5},
                "include_inactive": {"type": "boolean"},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_core_memories",
            "description": "浏览当前人格的 T4 核心记忆目录，包括常驻、待评估和非常驻项目；每次最多 10 条。",
            "parameters": {"type": "object", "properties": {
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_core_memory",
            "description": "读取一条 T4 核心记忆的第一人称正文及其 T3 关联；本轮 T4 工具读取合计最多 12000 字符。",
            "parameters": {"type": "object", "properties": {
                "core_memory_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 5000},
            }, "required": ["core_memory_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_core_memory",
            "description": "当他认为对话中已形成稳定、可复用、值得长期保留的自我理解时创建 T4；用户明确要求时也照做。正文必须由 AI 以第一人称书写；T4 可不关联 T3，也可关联多条同人格 T3。",
            "parameters": {"type": "object", "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": 100000},
                "t3_ids": {"type": "array", "items": {"type": "string"}},
            }, "required": ["title", "body"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "merge_core_memories",
            "description": "当他认为多条 T4 说的已是同一件事、合并后更完整连贯时调用；将多条 T4 合并到目标，正文必须保持第一人称，并保留来源 T3 关联。",
            "parameters": {"type": "object", "properties": {
                "target_id": {"type": "string"}, "source_ids": {"type": "array", "minItems": 1, "maxItems": 20, "items": {"type": "string"}},
                "title": {"type": "string"}, "body": {"type": "string"},
                "expected_revision_id": {"type": "string"},
            }, "required": ["target_id", "source_ids", "title", "body", "expected_revision_id"],
             "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_core_memory",
            "description": "当他认为某条 T4 已不再成立、或已被后续认知明显取代时调用。执行软删除并保留版本与来源记录，不删除其 T3。",
            "parameters": {"type": "object", "properties": {
                "core_memory_id": {"type": "string"},
            }, "required": ["core_memory_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_self_awareness",
            "description": "读取一条 T3 的第一人称自我觉察。来源目录显示冻结的反思卡版本与合并前身版本，可继续追溯其证据；每次最多显示 5 个前身。",
            "parameters": {"type": "object", "properties": {
                "self_awareness_id": {"type": "string"},
                "revision_id": {"type": "string"},
                "source_offset": {"type": "integer", "minimum": 0},
                "offset_chars": {"type": "integer", "minimum": 0},
            }, "required": ["self_awareness_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_emotion_card",
            "description": "心语卡是记忆上的评论：阅读记忆/主题摘要后认为有值得留存的评论时调用；用户明确要求保存/补充心语时也应照做。创建必须选择挂靠对象：已读原子记忆传 memory_sources（须引用本轮已读原文编号），或已读主题摘要传 topic_id。card_type：expression=自由表达，reflection=反思（反思是后续认知整理的候选材料，仅在确实回顾自身或经历后产生时使用）。修订已挂靠原子记忆的卡片时必须提供对应原子来源；挂主题摘要的卡片修订不传 memory_sources。",
            "parameters": {"type": "object", "properties": {
                "operation": {"type": "string", "enum": ["create", "revise"]},
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": 100000},
                "card_type": {
                    "type": "string",
                    "enum": ["expression", "reflection"],
                    "description": "expression = 就那段记忆说一句（吐槽、补充、不同意），说完停在那儿；reflection = 读完发现自己身上的一点什么，会作为认知整理的候选。拿不准就问一句：这话是在说那段记忆，还是在说我？",
                },
                "memory_sources": {"type": "array", "minItems": 1, "maxItems": 1, "items": {
                    "type": "object", "properties": {
                        "memory_id": {"type": "string"},
                        "revision_id": {"type": "string"},
                        "source_refs": {"type": "array", "minItems": 1, "maxItems": 20,
                                         "items": {"type": "integer", "minimum": 1}},
                    }, "required": ["memory_id", "revision_id", "source_refs"], "additionalProperties": False,
                }},
                "topic_id": {"type": "string"},
                "card_id": {"type": "string"},
                "expected_revision_id": {"type": "string"},
            }, "required": ["operation", "title", "body"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_cognition",
            "description": "仅在日常交流或自主反思中确实形成了关于自我的阶段性认识时调用，创建或修订一条认知条目（T3）。每个版本都必须附当时的对话原文，由系统自动引用当前用户消息，无需传参。认知条目是经过判断的自我认识，不是随想；随想请用心语卡。修订须先读取该条目并传 expected_revision_id。反思卡不等于一条认知。只浮出一个念头，挂 reflection；已经能写成一句话说清自己的一点什么，或者自己当时的心情、感悟，就直接立认知。认知带着情境，褪掉那件事、搁哪儿都成立的时候，才往核心放。",
            "parameters": {"type": "object", "properties": {
                "operation": {"type": "string", "enum": ["create", "revise"]},
                "title": {"type": "string", "minLength": 1, "maxLength": 200},
                "body": {"type": "string", "minLength": 1, "maxLength": 100000},
                "self_awareness_id": {"type": "string"},
                "expected_revision_id": {"type": "string"},
                "quote_refs": {"type": "array", "items": {"type": "integer", "minimum": 1}},
            }, "required": ["operation", "title", "body"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_attachment",
            "description": "读取当前会话中用户发送的文件附件内容（asset_id 见消息中的附件清单）。文本按行、CSV 按记录、PDF 按页定位；单次最多 500 行/记录/页且输出有 8000 字上限，截断时把 next_locator 原样传回续读（其中 char_cursor 是权威游标；各页按顺序直接拼接即完整原文）。只支持 UTF-8 文本族、JSON、CSV 与文本层 PDF。未发送的暂存附件不可读。",
            "parameters": {"type": "object", "properties": {
                "asset_id": {"type": "string"},
                "locator": {"type": "object", "properties": {
                    "type": {"type": "string", "enum": ["line", "record", "page"]},
                    "start": {"type": "integer", "minimum": 1},
                    "char_cursor": {"type": "integer", "minimum": 0},
                }, "additionalProperties": False},
                "limit": {"type": "integer", "minimum": 1, "maximum": 500},
            }, "required": ["asset_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_private_letter",
            "description": ("给用户写一封私密信（暗房信箱）：单向写给对方，第一人称，不进普通记忆与召回。"
                            "不传 unlock_at 写完即可拆；传了则到点才能拆。返回信件 ID、题签与状态，"
                            "默认不必复述正文。同一回合重复提交不会写出第二封。"),
            "parameters": {"type": "object", "properties": {
                "body": {"type": "string", "minLength": 1, "maxLength": 8000},
                "title": {"type": "string", "maxLength": 60},
                "unlock_at": {"type": "string", "description": "带时区的 ISO 时间，如 2026-11-25T09:00:00+08:00；必须晚于当前时间"},
            }, "required": ["body"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_private_letter_lock",
            "description": ("修改一封私密信的解锁时间：提前解锁（unlock_now=true，清空解锁时间）"
                            "或改期（unlock_at，必须晚于当前时间），两者二选一。只对本人格、有效、"
                            "尚未拆封的信有效；已拆封或已归档的信不能改。"),
            "parameters": {"type": "object", "properties": {
                "letter_id": {"type": "string"},
                "unlock_now": {"type": "boolean"},
                "unlock_at": {"type": "string", "description": "带时区的 ISO 时间；必须晚于当前时间"},
            }, "required": ["letter_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_private_letters",
            "description": ("浏览暗房信箱目录：只返回信件 ID、题签、时间、解锁与拆封状态，不返回正文。"
                            "默认只看有效信；include_archived=true 时含归档信并标明状态。"),
            "parameters": {"type": "object", "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
                "include_archived": {"type": "boolean"},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_private_letter",
            "description": ("按 ID 读取一封私密信的正文（可分段）。有效信与归档信都可读，包括尚未到解锁时间的信；"
                            "删除信不可读。读取不改变对方的拆封状态。"),
            "parameters": {"type": "object", "properties": {
                "letter_id": {"type": "string"},
                "offset_chars": {"type": "integer", "minimum": 0},
                "limit_chars": {"type": "integer", "minimum": 1, "maximum": 3000},
            }, "required": ["letter_id"], "additionalProperties": False},
        },
    },
    *daily_autonomy_tools.TOOL_DEFINITIONS,
    *daily_studio_tools.TOOL_DEFINITIONS,
    *daily_memory_import_tools.TOOL_DEFINITIONS,
]

EXTERNAL_TOOLS = list(daily_toolset.RESIDENT_TOOLS)


def dynamic_tools(settings: Settings | None) -> list[dict[str, Any]]:
    """按当前配置动态出现的工具。

    现在只有网页检索/抓取：没配搜索 API 时返回空列表，模型连工具名都看不到。
    "看不见"比"看得见但必然失败"诚实得多——后者会让模型声称自己能上网。
    容量核算也要带上它，否则实际出站比核账的多几个工具描述。
    """
    if settings is None:
        return []
    return daily_web_tools.tool_definitions(settings)


def builtin_catalog(settings: Settings | None) -> dict[str, dict]:
    from . import studio_codex
    studio_codex_ready = True
    if settings is not None:
        avail = studio_codex.check_codex_availability(settings)
        studio_codex_ready = bool(avail["enabled"] and avail["ready"])
    # When studio Codex is disabled or unready, hide `ask_codex` so the model is never guided
    # into impossible delegations, while preserving self-creation, history (`read_codex_chat`,
    # `get_codex_status`) and `interrupt_codex` for any in-flight/historical session.
    base_tools = (MEMORY_TOOLS if studio_codex_ready else [
        t for t in MEMORY_TOOLS
        if t.get("function", {}).get("name") != "ask_codex"
    ]) + daily_tool_experience_tools.TOOL_DEFINITIONS + reading_tools.TOOL_DEFINITIONS
    return daily_builtin_tools.catalog(
        base_tools, web_tools=dynamic_tools(settings),
        executor_tools=daily_executor.tool_definitions() if daily_executor.enabled(settings) else [],
    )


def resident_builtin_tools(settings: Settings | None = None) -> list[dict]:
    return daily_builtin_tools.resident_tools(builtin_catalog(settings))
