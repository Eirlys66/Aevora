#!/usr/bin/env python3
"""既有积压的接入入口（脚本版）：把 active 主题里没处理过的旧料接进更新轮。

为什么要有这个脚本：主题转正（active）之后，判定还在往它身上归材料，但综合只认
候选轮，那些材料就一直躺在早已关闭的候选轮里——不接它们，"增量更新"只对新材料
生效。这里补的就是"它属于哪个更新轮"这一件事，**不写处理结果、不改判定、不碰 T1、
不调任何模型**。

与 ``manual_round.py`` 同一套实例核验，理由也一样：这个脚本会推进轮次、改材料归属。
所以：

* 必须显式 ``--instance <实例目录>``；目录下必须有 ``instance.json``；
* ``role`` 是 ``production`` 直接拒，只接受 ``trial`` / ``staging``；
* 解析出的库路径必须与清单一致，且落在实例目录内；
* 库的 schema 必须是代码版本（旧库先跑 ``scripts/upgrade_v107.py``）。

两个子命令：:

    adopt_pending.py --instance DIR preview --persona P [--topic T] [--json]
    adopt_pending.py --instance DIR run     --persona P --topic T \
        [--material M ...] [--key K] [--note "..."] [--operator who] [--json]

``preview`` 一行都不写；``run`` 整笔一个事务（选轮、建/复用更新轮、登记成员、
推进轮次）。不给 ``--material`` = 接入该主题当前全部可接的积压。

退出码：0 已接入；2 配置/实例核验不通过；3 没有新增（幂等重放）；
4 被拒绝（非 active、材料失效、已释放……）。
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
from app.services import daily_topic_updates as updates  # noqa: E402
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


def _hours(value: str | None, now: str) -> float:
    if not value:
        return 0.0
    return updates._hours_between(value, now)


def _show_topic(view: dict[str, Any], now: str) -> None:
    topic = view["topic"]
    target = view["target_round"]
    wait = view["wait_line"]
    print(f"\n主题：{topic['name']}（{topic['id']}）　状态：{topic['status']}"
          f"　当前第 {topic['current_round_no']} 轮")
    if topic["blocked_reason"]:
        print(f"受阻原因：{topic['blocked_reason']}（{topic['blocked_at']}）")
    print(
        f"更新轮：第 {target['round_no']} 轮"
        f"（{'复用未关闭的更新轮' if target['mode'] == 'reuse' else '将新建'}）"
        f"　已有成员 {target['existing_members']} 份"
    )
    if wait["at"]:
        state = "已满足" if wait["satisfied"] else f"还差 {wait['hours_left']} 小时"
        print(f"最长等待线：{wait['at']}（{wait['wait_hours']} 小时，{state}）"
              "—— 这是上限不是截止，也不是频率限制")
    else:
        print(f"最长等待线：（没有待处理材料）")

    to_add = view["to_add"]
    print(f"\n可接入 {len(to_add)} 份（保留原归属时间，不是今天）：")
    if not to_add:
        print("  （没有）")
    for item in to_add:
        waited = _hours(item["first_added_at"], now)
        print(
            f"  《{item['memory_title']}》　{item['judgement']}　"
            f"段 {','.join(str(ref) for ref in item['judgement_paragraphs']) or '—'}　"
            f"原归属 {item['first_added_at']}　已等 {waited} 小时　"
            f"第 {'/'.join(str(no) for no in item['member_rounds'])} 轮　"
            f"{item['material_id']}"
        )
    already = view["already_in_round"]
    if already:
        print(f"已在更新轮里 {len(already)} 份（不会重复登记）：")
        for item in already:
            print(f"  = 《{item['memory_title']}》　{item['material_id']}")

    print(f"\n不接入 {len(view['skipped'])} 份：")
    if not view["skipped"]:
        print("  （没有）")
    for item in view["skipped"]:
        print(f"  × 《{item['memory_title']}》　{item['reason']}　{item['material_id']}")

    pending = view["pending"]
    threshold = view["threshold"]
    print(
        f"\n接入后待处理：{pending['materials']} 份 / {pending['paragraphs']} 段"
        f"（单份最宽 {pending['widest']} 段）　"
        f"阈值：{'已达' if threshold['met'] else '未达'}"
        f"（{threshold['min_materials']} 份或单份 {threshold['min_paragraphs']} 段、"
        f"且共 {threshold['min_paragraphs']} 段）"
    )
    print(f"轮次账本：{len(view['rounds'])} 行")
    for row in view["rounds"]:
        print(
            f"  第 {row['round_no']} 轮　{row['kind']}　{row['started_at']} → "
            f"{row['closed_at'] or '未关'}　{row['close_reason'] or '进行中'}　"
            f"成员 {row['member_count']}　跑过 {row['runs_total']} 次"
        )


def _show_preview(payload: dict[str, Any]) -> None:
    print(f"\n更新开关：{'开' if payload['update_enabled'] else '关（默认）'}"
          f"　最长等待 {payload['wait_days']} 天　模型调用 0（本步不接覆盖检查与综合）")
    for view in payload["topics"]:
        _show_topic(view, payload["now"])
    totals = payload["totals"]
    print(
        f"\n合计：{totals['topics']} 个 active 主题，{totals['with_backlog']} 个有积压；"
        f"可接入 {totals['to_add']} 份，不接入 {totals['skipped']} 份。"
    )


def _show_run(result: dict[str, Any]) -> None:
    if result["status"] == "noop":
        print(f"\n没有新增：{result['reason']}")
        print(f"当前更新轮：{result.get('round_no') or '（还没有）'}")
        if result.get("already_in_round"):
            print(f"已在轮内：{'、'.join(result['already_in_round'])}")
        print("模型调用：0")
        return
    print(f"\n主题：{result['name']}（{result['topic_id']}）")
    print(
        f"更新轮：第 {result['round_no']} 轮"
        f"（{'新建' if result['round_created'] else '复用'}）　"
        f"最长等待线 {result['round_expires_at']}"
        + ("　已满足" if result["wait_line"]["satisfied"] else
           f"　还差 {result['wait_line']['hours_left']} 小时")
    )
    print(f"\n接入 {len(result['adopted'])} 份（原归属时间保留）：")
    for item in result["adopted"]:
        print(
            f"  《{item['memory_title']}》　{item['judgement']}　"
            f"段 {','.join(str(ref) for ref in item['paragraphs']) or '—'}　"
            f"原归属 {item['added_at']}　{item['material_id']}"
        )
    if result["skipped"]:
        print(f"\n未接入 {len(result['skipped'])} 份：")
        for item in result["skipped"]:
            print(f"  × 《{item['memory_title']}》　{item['reason']}")
    pending = result["pending"]
    threshold = result["threshold"]
    print(
        f"\n待处理：{pending['materials']} 份 / {pending['paragraphs']} 段　"
        f"阈值：{'已达' if threshold['met'] else '未达'}"
    )
    print("模型调用：0（只登记归属，没有覆盖检查、没有综合）")
    if result.get("key"):
        print(f"幂等键：{result['key']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="既有积压接入更新轮（只读预览 / 显式执行）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="必须显式指定 --instance；没有 instance.json 时直接拒绝，不猜实例。",
    )
    # --instance 放最外层：它决定"动哪个库"，必须先于子命令被解析。
    parser.add_argument("--instance", required=True, help="实例目录（含 instance.json）")
    sub = parser.add_subparsers(dest="action", required=True)

    preview = sub.add_parser("preview", help="只读：哪些 active 主题有积压、接哪些")
    preview.add_argument("--persona", required=True, help="人格 id")
    preview.add_argument("--topic", help="只预览这一个主题")
    preview.add_argument("--json", action="store_true")

    run = sub.add_parser("run", help="接入（整笔一个事务）")
    run.add_argument("--persona", required=True)
    run.add_argument("--topic", required=True)
    run.add_argument("--material", action="append", default=[], help="点名材料（可重复）")
    run.add_argument("--key", default="", help="幂等标识：只记录，不参与去重")
    run.add_argument("--note", default="")
    run.add_argument("--operator",
                     default=os.environ.get("SUDO_USER") or os.environ.get("USER") or "")
    run.add_argument("--json", action="store_true")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    instance_dir = Path(args.instance).expanduser().resolve()
    if not instance_dir.is_dir():
        _die(f"实例目录不存在：{instance_dir}")
    manifest = _load_manifest(instance_dir)
    settings, db_path, root = _resolve(
        instance_dir, manifest, upgrade_hint="scripts/upgrade_v107.py",
    )
    if not getattr(args, "json", False):
        _print_header(settings, db_path, root, str(manifest.get("role") or ""))

    try:
        if args.action == "preview":
            payload = updates.preview_adoption(
                settings, persona_id=args.persona, topic_id=args.topic,
            )
            if args.json:
                _dump(payload)
            else:
                _show_preview(payload)
            return EXIT_OK

        result = updates.adopt_pending(
            settings, persona_id=args.persona, topic_id=args.topic,
            material_ids=args.material, key=args.key, note=args.note,
            operator=args.operator,
        )
        if args.json:
            _dump(result)
        else:
            _show_run(result)
        return EXIT_OK if result["status"] == "adopted" else EXIT_DUPLICATE
    except NotFound as exc:
        print(f"找不到：{exc.message}", file=sys.stderr)
        return EXIT_CONFIG
    except (Conflict, InvalidRequest) as exc:
        print(f"拒绝：{exc.message}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    raise SystemExit(main())
