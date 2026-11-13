#!/usr/bin/env python3
"""更新任务的领取、覆盖检查与综合（脚本版）。

三个动作分开，因为它们用的模型不同、失败语义也不同：

* ``run``：领一份更新任务，用小模型问一遍"摘要里有了吗"。结论只落证据表，
  不写处理结果、不改判定、不碰 T1、不建摘要版本；跑完停在 ``coverage_ready``。
* ``synthesize``：接 ``coverage_ready`` 往下走——全覆盖就不调大模型、直接
  ``NO_CHANGE``；有 ``new/unclear`` 才调一次大模型，产物先落库再提交。
* ``show``：只读，把冻结输入、覆盖结论、综合产物与来源沿革一起打出来。

与 ``adopt_pending.py`` / ``manual_round.py`` 同一套实例核验（因为它会写 run、
写覆盖结论）：

* 必须显式 ``--instance <实例目录>``；目录下必须有 ``instance.json``；
* ``role`` 是 ``production`` 直接拒，只接受 ``trial`` / ``staging``；
* 解析出的库路径必须与清单一致，且落在实例目录内；
* 库的 schema 必须是代码版本（旧库先跑 ``scripts/upgrade_v108.py``）。

三个子命令：:

    update_round.py --instance DIR preview [--persona P] [--topic T] [--json]
    update_round.py --instance DIR run     [--persona P] [--topic T] [--limit N] [--json]
    update_round.py --instance DIR show    --run-id R [--json]

``preview`` 一行都不写、零模型调用；``run`` 会真实调用判定角色的小模型
（``--limit`` 表示最多领几份，默认 1）；``show`` 只读一份任务的冻结输入与每条结论。

退出码：0 有结果；2 配置/实例核验不通过；3 没有该领的（零模型调用）；
4 被拒绝（未启用、基准换版、输入失效……）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.errors import Conflict, InvalidRequest, NotFound  # noqa: E402
from app.services import daily_topic_coverage as coverage  # noqa: E402
from app.services import daily_topic_synthesis as synthesis  # noqa: E402
from _instance import (  # noqa: E402
    EXIT_CONFIG,
    EXIT_DUPLICATE,
    EXIT_OK,
    EXIT_REFUSED,
    die as _die,
    load_manifest as _load_manifest,
    print_header as _print_header,
    resolve as _resolve,
)


def _dump(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _show_view(view: dict[str, Any], now: str) -> None:
    topic = view["topic"]
    print(f"\n主题：{topic['name']}（{topic['id']}）"
          f"　基准摘要第 {topic['base_revision_no']} 版")
    if view["round"] is None:
        print("更新轮：（没有）")
    else:
        rnd = view["round"]
        print(f"更新轮：第 {rnd['round_no']} 轮　{rnd['kind']}　"
              f"{rnd['started_at']} 开　最长等待线 {rnd['expires_at']}")
    pending = view["pending"]
    threshold = view["threshold"]
    print(f"待处理：{pending['materials']} 份 / {pending['paragraphs']} 段"
          f"（单份最宽 {pending['widest']} 段）"
          f"　阈值：{'已达' if threshold['met'] else '未达'}")
    wait = view["wait_line"]
    if wait["at"]:
        state = "已满" if wait["satisfied"] else f"还差 {wait['hours_left']} 小时"
        print(f"最长等待线：{wait['at']}（{wait['wait_hours']} 小时，{state}）")
    print(f"触发：{view['trigger'] or '不触发'}"
          + (f"　卡在：{view['blocked_by']}" if view["blocked_by"] else ""))
    if view["unfinished"]:
        print("未完成任务：")
        for run in view["unfinished"]:
            print(f"  {run['run_id']}　{run['status']}　尝试 {run['attempts']} 次"
                  f"　租约到 {run['lease_until']}"
                  f"　{run['error'] or ''}")


def _show_run(summary: dict[str, Any]) -> None:
    print(f"\n结果：{summary.get('status')}"
          + (f"　原因：{summary.get('reason')}" if summary.get("reason") else ""))
    print(f"领到 {summary.get('claimed', 0)} 份　接手 {summary.get('resumed', 0)} 份"
          f"　模型调用 {summary.get('model_calls', 0)} 次")
    print(f"结论：covered {summary.get('covered', 0)}　new {summary.get('new', 0)}"
          f"　unclear {summary.get('unclear', 0)}"
          f"　跳过（已有结论）{summary.get('skipped', 0)}")
    if summary.get("status") == coverage.STATUS_READY:
        print("任务已收成 coverage_ready：证据在库、租约已释放、等综合接手。")


def _show_synthesis_run(summary: dict[str, Any]) -> None:
    print(f"\n结果：{summary.get('status')}"
          + (f"　原因：{summary.get('reason')}" if summary.get("reason") else ""))
    print(f"领到 {summary.get('claimed', 0)} 份　收拾半路的 {summary.get('resumed', 0)} 份"
          f"　模型调用 {summary.get('model_calls', 0)} 次")
    print(f"已提交 {summary.get('published', 0)} 份（其中 NO_CHANGE "
          f"{summary.get('no_change', 0)} 份）　送综合材料 {summary.get('sent', 0)} 份"
          f"　写 absorbed {summary.get('absorbed', 0)} 份")
    print(f"失败 {summary.get('failed', 0)}　作废 {summary.get('aborted', 0)}"
          f"　失去处理权 {summary.get('lost', 0)}")


def _show_evidence(payload: dict[str, Any]) -> None:
    run = payload["run"]
    base = payload["base"]
    print(f"\n任务：{run['id']}　{run['status']}　{run['kind']}　触发 {run['trigger']}"
          f"　第 {run['round_no']} 轮")
    print(f"基准摘要：第 {base.get('revision_no')} 版　{base.get('revision_id')}"
          f"　sha {str(base.get('sha256') or '')[:16]}…")
    print(f"冻结材料 {run['material_count']} 份　尝试 {run['coverage_attempts']} 次"
          f"　阶段错误 {run['error'] or '（无）'}")
    print("\n结论：")
    if not payload["items"]:
        print("  （还没有）")
    for item in payload["items"]:
        print(f"  {item['verdict']:8s}　《{item['memory_title']}》　{item['material_id']}")
        if item["basis"]:
            print(f"           依据句：{item['basis']}")
        if item["paragraphs"]:
            print(f"           段落：{','.join(str(ref) for ref in item['paragraphs'])}")
        if item["reason"]:
            print(f"           说明：{item['reason']}")
    handoff = payload["handoff"]
    print(f"\n交给综合：送大模型 {len(handoff['to_synthesis'])} 份"
          f"　提交时写 absorbed {len(handoff['to_absorb'])} 份"
          f"　全覆盖：{'是' if handoff['all_covered'] else '否'}")
    print(f"　{handoff['note']}")


def _show_synthesis(payload: dict[str, Any]) -> None:
    run = payload["run"]
    handoff = payload["handoff"]
    artifact = payload["artifact"]
    print(f"\n综合：{run['decision'] or '（还没有产物）'}　"
          f"输入 {run['input_chars']} 字　"
          f"覆盖尝试 {run['coverage_attempts']} 次　综合尝试 {run['synthesis_attempts']} 次")
    if handoff["problems"]:
        print("  对账问题：" + "；".join(handoff["problems"]))
    else:
        print(f"  对账：冻结 {handoff['frozen']} 份 / 结论 {handoff['items']} 条"
              f"　送综合 {len(handoff['to_synthesis'])} 份"
              f"　写 absorbed {len(handoff['to_absorb'])} 份"
              f"　全覆盖：{'是' if handoff['all_covered'] else '否'}")
    print(f"  基准仍为当前版本：{'是' if payload['base_still_current'] else '否'}")
    if artifact["title"] or artifact["reason"]:
        print(f"  产物：{artifact['title'] or '（无标题）'}　{artifact['body_chars']} 字"
              f"　{artifact['reason'] or ''}")
    if payload["revisions"]:
        print("\n版本：")
        for revision in payload["revisions"]:
            mark = "←当前" if revision["id"] == payload["new_revision_id"] else ""
            print(f"  v{revision['revision_no']}　{revision['state']:10s}　"
                  f"{revision['body_chars']} 字　{revision['created_at']}　{mark}")
    if payload["sources"]:
        direct = [s for s in payload["sources"] if s["direct"]]
        carried = [s for s in payload["sources"] if not s["direct"]]
        print(f"\n来源：本版直接引用 {len(direct)} 份，沿革继承 {len(carried)} 份"
              "（两者不是一回事）")
        for source in direct:
            print(f"  直接　{source['material_id']}　段落 {source['paragraphs']}")
        for source in carried:
            print(f"  沿革　{source['material_id']}　来自版本 "
                  f"{source['carried_from_revision_id']}")
    if payload["dispositions"]:
        print("\n本轮处理记录：")
        for row in payload["dispositions"]:
            print(f"  {row['outcome']:12s}　{row['material_id']}"
                  f"　版本 {row['digest_revision_id'] or '（无）'}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="更新任务领取与覆盖检查（只读预览 / 显式执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="必须显式指定 --instance；没有 instance.json 时直接拒绝，不猜实例。",
    )
    parser.add_argument("--instance", required=True, help="实例目录（含 instance.json）")
    sub = parser.add_subparsers(dest="action", required=True)

    preview = sub.add_parser("preview", help="只读：谁该更新、为什么该/不该")
    preview.add_argument("--persona", help="人格 id（不给就是全部）")
    preview.add_argument("--topic", help="只看这一个主题（需同时给 --persona）")
    preview.add_argument("--json", action="store_true")

    run = sub.add_parser("run", help="领一份更新任务并跑覆盖检查（会调用模型）")
    run.add_argument("--persona", help="人格 id（不给就是全部）")
    run.add_argument("--topic", help="只领这一个主题（需同时给 --persona）")
    run.add_argument("--limit", type=int, default=1, help="最多领几份（默认 1）")
    run.add_argument("--json", action="store_true")

    show = sub.add_parser("show", help="只读：冻结输入、覆盖结论、综合产物与来源")
    show.add_argument("--run-id", required=True)
    show.add_argument("--json", action="store_true")

    synth = sub.add_parser(
        "synthesize", help="接 coverage_ready 往下走：综合并提交（全覆盖时不调大模型）",
    )
    synth.add_argument("--persona", help="人格 id（不给就是全部）")
    synth.add_argument("--run-id", help="只处理这一份任务")
    synth.add_argument("--limit", type=int, default=1, help="最多领几份（默认 1）")
    synth.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    instance_dir = Path(args.instance).expanduser().resolve()
    if not instance_dir.is_dir():
        _die(f"实例目录不存在：{instance_dir}")
    manifest = _load_manifest(instance_dir)
    settings, db_path, root = _resolve(
        instance_dir, manifest, upgrade_hint="scripts/upgrade_v109.py",
    )
    if not getattr(args, "json", False):
        _print_header(settings, db_path, root, str(manifest.get("role") or ""))

    try:
        if args.action == "show":
            payload = coverage.coverage_view(settings, args.run_id)
            extra = (synthesis.synthesis_view(settings, args.run_id)
                     if str(payload["run"]["kind"]) == "update" else None)
            if args.json:
                _dump({**payload, "synthesis": extra})
            else:
                _show_evidence(payload)
                if extra is not None:
                    _show_synthesis(extra)
            return EXIT_OK

        if args.action == "preview":
            payload = coverage.preview_updates(
                settings, persona_id=args.persona, topic_id=args.topic,
            )
            if args.json:
                _dump(payload)
                return EXIT_OK
            print(f"\n更新开关：{'开' if payload['enabled'] else '关'}　"
                  f"等待 {payload['wait_days']} 天（上限，不是频率）　"
                  f"模型：{payload['model'].get('model') or payload['model'].get('reason')}"
                  f"　模型调用 0（本子命令只读）")
            for view in payload["topics"]:
                _show_view(view, payload["now"])
            totals = payload["totals"]
            print(f"\n合计：{totals['topics']} 个 active 主题，"
                  f"{totals['ready']} 个该更新，待处理 {totals['pending']} 份。")
            return EXIT_OK

        if not settings.topic_update_enabled:
            print("拒绝：更新开关未开（AEVORA_TOPIC_UPDATE=1）。本次不发起任何模型调用。",
                  file=sys.stderr)
            return EXIT_REFUSED

        if args.action == "synthesize":
            summary = synthesis.run_update_synthesis_round(
                settings, persona_id=args.persona, run_id=args.run_id,
                limit=max(int(args.limit), 1),
            )
            if args.json:
                _dump(summary)
            else:
                _show_synthesis_run(summary)
            if summary.get("status") == "paused":
                return EXIT_REFUSED
            if not summary.get("claimed") and not summary.get("resumed"):
                return EXIT_DUPLICATE
            return EXIT_OK

        summary = coverage.run_update_round(
            settings, persona_id=args.persona, limit=max(int(args.limit), 1),
        )
        if args.json:
            _dump(summary)
        else:
            _show_run(summary)
        if summary.get("status") == "paused":
            return EXIT_REFUSED
        if not summary.get("claimed") and not summary.get("resumed"):
            return EXIT_DUPLICATE
        return EXIT_OK
    except NotFound as exc:
        print(f"找不到：{exc.message}", file=sys.stderr)
        return EXIT_CONFIG
    except (Conflict, InvalidRequest) as exc:
        print(f"拒绝：{exc.message}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
