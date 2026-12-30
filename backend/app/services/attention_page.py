"""同一读事务内合并星核各来源。只有当前页进入展示层。"""
from dataclasses import dataclass
import json
from typing import Callable


@dataclass(frozen=True)
class Source:
    # 内部静态 SQL，提供 id、attention_key、updated_at 以及展示所需字段。
    query: str
    render: Callable
    waiting: bool = False
    own_receipts: bool = False
    params: tuple = ()


class AttentionPage:
    def __init__(self, conn, limit, offset):
        self.conn = conn
        self.limit = limit
        self.offset = offset
        self.total = self.unread = 0
        self.candidates = []
        self.grouped = {}

    def add(self, key, updated, render, *, waiting=False):
        """已按业务单位聚合或须经 Python 资格判断的来源。"""
        self.grouped[key] = (waiting, updated or "", render)

    def source(self, source: Source):
        # 操作通知直接使用原表回执。其余来源按事件键关联星核回执。
        base = f"FROM ({source.query}) a"
        receipt = "a.read_at"
        if not source.own_receipts:
            base += " LEFT JOIN starcore_activity_reads r ON r.activity_key=a.attention_key"
            receipt = "r.read_at"
        total, seen = self.conn.execute(f"SELECT count(*),count({receipt}) {base}", source.params).fetchone()
        self.total += total
        self.unread += total - seen
        if not self.limit or not total:
            return
        # 仅取各来源前 offset+limit 个排序键。标题、诊断与书稿快照留到选页后。
        for row in self.conn.execute(
            f"SELECT a.id,a.updated_at,a.attention_key,{receipt} AS seen {base} "
            "ORDER BY a.updated_at DESC,a.attention_key DESC LIMIT ?", (*source.params, self.offset + self.limit)
        ):
            self.candidates.append((source.waiting, row["updated_at"] or "", row["attention_key"],
                                    source, row["id"], row["seen"]))

    def result(self):
        if self.grouped:
            reads = dict(self.conn.execute(
                "SELECT activity_key,read_at FROM starcore_activity_reads "
                "WHERE activity_key IN (SELECT value FROM json_each(?))",
                (json.dumps(list(self.grouped)),),
            ))
            self.total += len(self.grouped)
            self.unread += len(self.grouped) - len(reads)
            if self.limit:
                for key, (waiting, updated, _) in self.grouped.items():
                    self.candidates.append((waiting, updated, key, None, None, reads.get(key)))
        self.candidates.sort(key=lambda item: item[:3], reverse=True)
        page = self.candidates[self.offset:self.offset + self.limit]
        batches = {}
        cards = {}
        for _, _, key, source, ident, seen in page:
            if source is None:
                cards[key] = self.grouped[key][2]()
            else:
                batches.setdefault(source, []).append(ident)
        for source, ids in batches.items():
            rows = self.conn.execute(
                f"SELECT * FROM ({source.query}) WHERE id IN (SELECT value FROM json_each(?))",
                (*source.params, json.dumps(ids)),
            )
            for row in rows:
                cards[row["attention_key"]] = source.render(row)
        items = []
        for _, _, key, _, _, seen in page:
            card = cards[key]
            card["read_at"] = seen
            items.append(card)
        return {"items": items, "total": self.total, "unread": self.unread}
