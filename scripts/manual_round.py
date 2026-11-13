#!/usr/bin/env python3
"""人工恢复入口（脚本版，不做界面）：重开一轮 / 人工接受逾期产物。

为什么必须有 ``--instance``：这个脚本会**推进轮次、发布摘要**，一旦解析错库就是
在正式数据上动手。所以它不接受"默认实例"：

* 必须显式给 ``--instance <实例目录>``；
* 该目录下必须有 ``instance.json`` 清单，缺了直接拒绝（**不猜、不回落到正式库**）；
* 清单里 ``role`` 是 ``production`` 也拒绝——正式环境的人工恢复需要单独决定、
  单独开口子，不是这个脚本顺手就能做的事；
* 解析出的 ``db_path`` 必须与清单一致，且真实路径落在实例目录内；
* 库的 schema 版本必须与代码一致（旧库请先跑 ``scripts/upgrade_v107.py``）。

清单长这样（``<实例目录>/instance.json``）::

    {
      "name": "aevora-trial",
      "role": "trial",
      "env_file": "/opt/aevora/trial.env",
      "db_path": "/opt/aevora/data/aevora.db"
    }

四个子命令：:

    manual_round.py --instance DIR preview-reopen  --persona P --topic T \
        [--material M ...] [--include-released]
    manual_round.py --instance DIR reopen-round    --persona P --topic T --key K \
        [--material M ...] [--include-released] [--note "..."] [--operator who]
    manual_round.py --instance DIR preview-accept  --persona P --topic T --run-id R
    manual_round.py --instance DIR accept-artifact --persona P --topic T --run-id R --key K \
        [--note "..."] [--operator who]

退出码：0 成功；2 配置/实例核验不通过；3 幂等重放（这次没做新动作）；
4 被拒绝（租约在跑、轮次不对、材料不合法……）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.errors import Conflict, InvalidRequest, NotFound  # noqa: E402
from app.services import daily_topic_recovery as recovery  # noqa: E402
from _instance import (  # noqa: E402 — 与本脚本同目录，实例核验共用一份
    EXIT_CONFIG,
    EXIT_DUPLICATE,
    EXIT_OK,
    EXIT_REFUSED,
    die as _die,
    load_manifest as _load_manifest,
    print_header as _print_header_shared,
    resolve as _resolve_shared,
)

_manifest_role = ""


def _resolve(instance_dir, manifest):
    return _resolve_shared(instance_dir, manifest, upgrade_hint="scripts/upgrade_v107.py")


def _print_header(settings, db_path, instance_dir) -> None:
    _print_header_shared(settings, db_path, instance_dir, _manifest_role)


def _dump(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


# ─────────────────────────────────────────────────────────────
# 预览：重开
# ─────────────────────────────────────────────────────────────
def _show_preview_reopen(view: dict[str, Any]) -> None:
    topic = view["topic"]
    print(f"\n主题：{topic['name']}（{topic['id']}）　状态：{topic['status']}")
    print(
        f"当前轮次：第 {topic['round_no']} 轮　"
        f"{topic['round_started_at']} → {topic['round_expires_at']}"
        f"（{'已到期' if topic['expired'] else '未到期'}）"
    )
    if topic["blocked_reason"]:
        print(f"受阻原因：{topic['blocked_reason']}（{topic['blocked_at']}）")
    print(f"重开后可开：第 {view['next_round_no']} 轮，到期 {view['next_round_expires_at']}")
    print(
        "结论："
        + ("可以重开" if view["can_reopen"] else "现在不能重开")
        + ("；" + "；".join(view["blockers"]) if view["blockers"] else "")
    )

    print("\n可选材料（默认一份都不带，必须点名）：")
    if not view["available_materials"]:
        print("  （没有可纳入的材料；重开等于开一轮空的，等新材料）")
    for item in view["available_materials"]:
        mark = "可" if item["selectable"] else "×"
        note = f"　{item['note']}" if item["note"] else ""
        print(
            f"  [{mark}] {item['memory_title']}　{item['judgement']}　"
            f"段 {item['paragraphs']}　{item['material_id']}{note}"
        )

    print(f"\n本次点名：{view['requested'] or '（未点名，将开一轮空的）'}")
    print(f"实际可纳入：{len(view['selected'])} 份")
    for problem in view["problems"]:
        print(f"  × 不通过：{problem}")
    threshold = view["threshold"]
    print(
        f"阈值：{'已达' if threshold['met'] else '未达'}　"
        f"材料 {threshold['materials']}/{threshold['min_materials']}　"
        f"段 {threshold['paragraphs']}/{threshold['min_paragraphs']}　"
        f"单份最宽 {threshold['widest']} 段"
    )

    print("\n旧轮未完成任务（重开时一律收成 discarded，产物留在库里与磁盘）：")
    if not view["unfinished_runs"]:
        print("  （没有）")
    for run in view["unfinished_runs"]:
        print(
            f"  {run['id']}　{run['status']}　第 {run['attempt_no']} 次　"
            f"{run['artifact_decision'] or '无产物'}　租约到 {run['lease_until']}"
        )

    print("\n轮次账本：")
    if not view["rounds"]:
        print("  （这次之前没有账本行；旧轮从下一次关轮开始记）")
    for row in view["rounds"]:
        print(
            f"  第 {row['round_no']} 轮　{row['started_at']} → "
            f"{row['closed_at'] or '未关'}　{row['close_reason'] or '进行中'}　"
            f"成员 {row['member_count']}　跑过 {row['runs_total']} 次"
        )


def _show_reopen(result: dict[str, Any]) -> None:
    if result["status"] == "duplicate":
        print("\n这次是幂等重放：同一个 key 之前已经开过轮，没有再开一轮。")
        prior = result.get("result") or {}
        if prior:
            print(
                f"当时结果：第 {prior.get('previous_round')} 轮 → 第 "
                f"{prior.get('round_no')} 轮，材料 {len(prior.get('included') or [])} 份"
            )
        print(f"操作记录：{result['op_id']}")
        return
    print(
        f"\n已重开：第 {result['previous_round']} 轮 → 第 {result['round_no']} 轮\n"
        f"新轮起止：{result['round_started_at']} → {result['round_expires_at']}"
        f"（{result['ttl_days']} 天，人工授权）"
    )
    print(f"纳入材料：{result['included'] or '（无）'}")
    if result["released_reincluded"]:
        print(f"其中已释放重新纳入：{result['released_reincluded']}（旧释放记录未改）")
    if result["discarded_runs"]:
        print("结束的旧任务：")
        for run in result["discarded_runs"]:
            print(
                f"  {run['run_id']}　{run['previous_status']} → discarded　"
                f"产物保留：{'是' if run['artifact_kept'] else '无'}"
            )
    threshold = result["threshold"]
    print(
        f"阈值：{'已达' if threshold['met'] else '未达'}　"
        f"材料 {threshold['materials']}/{threshold['min_materials']}　"
        f"段 {threshold['paragraphs']}/{threshold['min_paragraphs']}　"
        f"单份最宽 {threshold['widest']} 段"
        + ("" if threshold["met"] else "　（新轮会继续等材料，到期后照样收）")
    )
    print(f"操作记录：{result['op_id']}")


# ─────────────────────────────────────────────────────────────
# 预览：接受逾期产物
# ─────────────────────────────────────────────────────────────
def _show_preview_accept(view: dict[str, Any]) -> None:
    topic = view["topic"]
    run = view["run"]
    print(f"\n主题：{topic['name']}（{topic['id']}）　状态：{topic['status']}　第 {topic['round_no']} 轮")
    print(
        f"产物：run {run['id']}　{run['status']}　第 {run['round_no']} 轮第 "
        f"{run['attempt_no']} 次　开始 {run['started_at']}"
    )
    print(f"期限过后：{view['expired_by_seconds']} 秒（只剩这一条会被豁免）")
    print("结论：" + ("可以接受" if view["can_accept"] else "不能接受"))
    for blocker in view["blockers"]:
        print(f"  × {blocker}")
    art = view["artifact"]
    print(f"\n产物：{art['decision']}　{art['title']}　{art['body_chars']} 字")
    print("─" * 60)
    print(art["body"] or "（空）")
    print("─" * 60)
    print("来源：")
    for source in art["sources"]:
        print(
            f"  《{source['memory_title']}》{source['judgement']}　"
            f"引用段 {source['cited_paragraphs']}　{source['material_id']}"
        )
        if source["paragraph_texts"] is None:
            print("    （正文文件读不到，只列段号）")
        for ref, text in zip(source["cited_paragraphs"], source["paragraph_texts"] or []):
            print(f"    [{ref}] {text}")
    print(f"\n豁免：{'、'.join(view['waived_checks'])}")
    print(f"照旧核验：{'、'.join(view['kept_checks'])}")


def _show_accept(result: dict[str, Any]) -> None:
    outcome = result.get("outcome") or {}
    if result["status"] == "duplicate":
        print("\n这次是幂等重放：同一个 key 之前已经处理过，没有再发布一次。")
        print(f"当时结果：{json.dumps(result.get('result') or {}, ensure_ascii=False)}")
        print(f"操作记录：{result['op_id']}")
        return
    print(f"\n结果：{result['status']}　{outcome.get('status')}")
    if result.get("recovered"):
        # 补账和"这次刚发布"看起来一样，必须分开说：否则人会以为又发了一份。
        print("这条是补账：上一次的发布早就提交了，这次只补齐操作记录与审计，"
              "没有重新发布、也没有再调模型。")
    if outcome.get("revision_id"):
        print(f"新摘要版本：{outcome['revision_id']}")
    if outcome.get("sources") is not None:
        print(f"来源 {outcome['sources']} 份，未采用 {outcome.get('considered')} 份")
    if outcome.get("reason"):
        print(f"原因：{outcome['reason']}")
    print(f"豁免核验：期限（round_expires_at）")
    print(f"操作记录：{result['op_id']}")


# ─────────────────────────────────────────────────────────────
# 入口
# ─────────────────────────────────────────────────────────────
def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--persona", required=True, help="人格 id")
    parser.add_argument("--topic", required=True, help="主题 id")
    parser.add_argument("--json", action="store_true", help="输出原始 JSON")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="人工恢复入口：重开一轮 / 人工接受逾期产物",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="必须显式指定 --instance；没有 instance.json 时直接拒绝，不猜实例。",
    )
    # --instance 放在最外层：它决定"动哪个库"，必须先于子命令被解析，
    # 也让"忘了写实例"这件事在第一时间就报出来。
    parser.add_argument("--instance", required=True, help="实例目录（含 instance.json）")
    sub = parser.add_subparsers(dest="action", required=True)

    preview_reopen = sub.add_parser("preview-reopen", help="只读：能不能重开、能选哪些材料")
    _add_common(preview_reopen)
    preview_reopen.add_argument("--material", action="append", default=[], help="点名材料（可重复）")
    preview_reopen.add_argument("--include-released", action="store_true",
                                help="允许已按到期释放的材料回流（显式确认）")

    reopen = sub.add_parser("reopen-round", help="开新一轮（整笔提交）")
    _add_common(reopen)
    reopen.add_argument("--material", action="append", default=[], help="点名材料（可重复）")
    reopen.add_argument("--include-released", action="store_true")
    reopen.add_argument("--key", required=True, help="幂等键：同一次动作重试要用同一个")
    reopen.add_argument("--note", default="", help="写进操作记录与轮次账本的说明")
    reopen.add_argument("--operator", default=os.environ.get("SUDO_USER") or os.environ.get("USER") or "")

    preview_accept = sub.add_parser("preview-accept", help="只读：逾期产物正文与来源")
    _add_common(preview_accept)
    preview_accept.add_argument("--run-id", required=True)

    accept = sub.add_parser("accept-artifact", help="人工接受逾期产物（零模型调用）")
    _add_common(accept)
    accept.add_argument("--run-id", required=True)
    accept.add_argument("--key", required=True)
    accept.add_argument("--note", default="")
    accept.add_argument("--operator", default=os.environ.get("SUDO_USER") or os.environ.get("USER") or "")

    return parser


def main() -> int:
    global _manifest_role
    args = build_parser().parse_args()
    instance_dir = Path(args.instance).expanduser().resolve()
    if not instance_dir.is_dir():
        _die(f"实例目录不存在：{instance_dir}")
    manifest = _load_manifest(instance_dir)
    _manifest_role = str(manifest.get("role") or "")
    settings, db_path, root = _resolve(instance_dir, manifest)
    if not args.json:
        _print_header(settings, db_path, root)

    persona, topic = args.persona, args.topic
    try:
        if args.action == "preview-reopen":
            view = recovery.preview_reopen(
                settings, persona_id=persona, topic_id=topic,
                material_ids=args.material, include_released=args.include_released,
            )
            if args.json:
                _dump(view)
            else:
                _show_preview_reopen(view)
            return EXIT_OK
        if args.action == "reopen-round":
            result = recovery.reopen_round(
                settings, persona_id=persona, topic_id=topic,
                material_ids=args.material, include_released=args.include_released,
                idempotency_key=args.key, note=args.note, operator=args.operator,
            )
            if args.json:
                _dump(result)
            else:
                _show_reopen(result)
            return EXIT_DUPLICATE if result["status"] == "duplicate" else EXIT_OK
        if args.action == "preview-accept":
            view = recovery.preview_accept(
                settings, persona_id=persona, topic_id=topic, run_id=args.run_id,
            )
            if args.json:
                _dump(view)
            else:
                _show_preview_accept(view)
            return EXIT_OK
        result = recovery.accept_expired_artifact(
            settings, persona_id=persona, topic_id=topic, run_id=args.run_id,
            idempotency_key=args.key, note=args.note, operator=args.operator,
        )
        if args.json:
            _dump(result)
        else:
            _show_accept(result)
        if result["status"] == "duplicate":
            return EXIT_DUPLICATE
        return EXIT_OK if result["status"] == "accepted" else EXIT_REFUSED
    except NotFound as exc:
        print(f"找不到：{exc.message}", file=sys.stderr)
        return EXIT_CONFIG
    except (Conflict, InvalidRequest) as exc:
        print(f"拒绝：{exc.message}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
