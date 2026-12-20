#!/usr/bin/env python3
"""发布前预检：schema 版本一致性检查（跑 test-full.sh 之前先跑这个）。

背景：SCHEMA_VERSION 每次提升后，旧迁移用例的升级链、硬编码断言、
迁移脚本与 schema.sql 的"两处同写"都可能跟不上，全量跑到一半才炸。
本脚本把这类问题在跑全量之前一次性列出来。

检查项：
  [1] scripts/upgrade_v<当前>.py 存在，SOURCE_VERSION=上一版、TARGET_VERSION=当前
  [2] scripts/migrations/schema_v<上一版>.sql 存在（新迁移用例的旧库 fixture 需要）
  [3] schema.sql 相对上一版快照的新增表，全部出现在 upgrade_v<当前>.py（两处同写）
  [4] 各迁移用例的升级链是否接到当前版本；构造旧库又调 init_db/起服务的用例必须含当前版升级
  [5] 硬编码的 SCHEMA_VERSION=='NNN' 断言是否还指旧版本

退出码：0 = 无需调整；1 = 存在需要调整的项（逐条列出文件与行号）。
用法：python3 scripts/preflight_schema_check.py   （仓库根目录下任意位置可跑）
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
problems = []
notes = []


def read(p):
    return p.read_text(encoding="utf-8")


# ---- 当前版本 ----
db_py = read(ROOT / "backend/app/db.py")
m = re.search(r"SCHEMA_VERSION\s*=\s*[\"'](\d+)[\"']", db_py)
if not m:
    print("无法从 backend/app/db.py 解析 SCHEMA_VERSION")
    sys.exit(2)
cur = m.group(1)
cur_line = db_py[: m.start()].count("\n") + 1
prev = str(int(cur) - 1)
print("当前 SCHEMA_VERSION: %s（backend/app/db.py:%d），上一版 %s" % (cur, cur_line, prev))

# ---- [1] 当前版升级脚本 ----
up = ROOT / ("scripts/upgrade_v%s.py" % cur)
if not up.exists():
    problems.append("[1] 缺少 scripts/upgrade_v%s.py（受控迁移脚本）" % cur)
else:
    txt = read(up)
    s = re.search(r"SOURCE_VERSION\s*=\s*[\"'](\d+)[\"']", txt)
    t = re.search(r"TARGET_VERSION\s*=\s*[\"'](\d+)[\"']", txt)
    if not s or not t:
        problems.append("[1] scripts/upgrade_v%s.py 缺少 SOURCE_VERSION/TARGET_VERSION 定义" % cur)
    else:
        if s.group(1) != prev:
            problems.append(
                "[1] upgrade_v%s.py SOURCE_VERSION=%s，应为上一版 %s" % (cur, s.group(1), prev))
        if t.group(1) != cur:
            problems.append(
                "[1] upgrade_v%s.py TARGET_VERSION=%s，应为当前版本 %s" % (cur, t.group(1), cur))
        if not problems:
            print("[1] upgrade_v%s.py: %s → %s ✓" % (cur, s.group(1), t.group(1)))

# ---- [2] 上一版 schema 快照 ----
snap = ROOT / ("scripts/migrations/schema_v%s.sql" % prev)
if not snap.exists():
    problems.append(
        "[2] 缺少 scripts/migrations/schema_v%s.sql——新迁移用例的旧库 fixture 需要"
        "它（参照 schema_v%s.sql，从 git 历史的 schema.sql 生成）" % (prev, prev))
else:
    print("[2] 旧版快照 scripts/migrations/schema_v%s.sql 存在 ✓" % prev)

# ---- [3] schema.sql 新增表 vs 迁移脚本两处同写 ----
def table_names(text):
    return set(re.findall(r"CREATE TABLE\s+(?:IF NOT EXISTS\s+)?[\"']?(\w+)[\"']?", text))

tables_cur = table_names(read(ROOT / "backend/app/schema.sql"))
if snap.exists():
    tables_prev = table_names(read(snap))
    new_tables = tables_cur - tables_prev
    if up.exists():
        up_txt = read(up)
        created = table_names(up_txt)
        altered = set(re.findall(r"ALTER\s+TABLE\s+[\"']?(\w+)[\"']?", up_txt, re.I))
        added_cols = re.findall(r"ADD\s+COLUMN\s+[\"']?(\w+)[\"']?", up_txt, re.I)
        if added_cols:
            notes.append(
                "[3] upgrade_v%s.py 用 ALTER TABLE 新增列 %s——历史导出型迁移测试"
                "（test_upgrade_v133.py 的 old fixture 把当前库行导进冻结 schema）"
                "可能因新列报错，先单跑该文件确认（已按目标表列集合过滤则免改）"
                % (cur, ", ".join(sorted(set(added_cols)))))
        missing = [t for t in sorted(new_tables) if t not in created and t not in altered]
        if missing:
            problems.append(
                "[3] 新表 %s 未出现在 upgrade_v%s.py——迁移脚本必须自包含，两处同写"
                % (", ".join(missing), cur))
        else:
            if new_tables:
                print("[3] schema.sql 新增/变更表 %s，均已在 upgrade_v%s.py 中处理 ✓"
                      % (", ".join(sorted(new_tables)), cur))
            else:
                print("[3] schema.sql 相对 v%s 无新增表（纯列变更或无变更）✓" % prev)
    else:
        notes.append("[3] 因缺少 upgrade_v%s.py，跳过两处同写检查" % cur)

# ---- [4][5] 迁移用例链与硬编码断言 ----
flagged = set()


def iter_blocks(src):
    """按顶层 def 切分（装饰器行并入其后的定义块），返回 (起始行号, 块文本)。"""
    lines = src.splitlines()
    def_starts = [i for i, ln in enumerate(lines) if re.match(r"^(?:async )?def ", ln)]
    for idx, s in enumerate(def_starts):
        e = def_starts[idx + 1] if idx + 1 < len(def_starts) else len(lines)
        a = s
        while a > 0 and re.match(r"^@", lines[a - 1]):
            a -= 1
        yield a, "\n".join(lines[a:e])


def block_name(block):
    m = re.search(r"^\s*(?:async )?def\s+(\w+)", block, re.M)
    return m.group(1) if m else ""


def builds_old_db(src_text):
    """块内是否写入旧版 schema_version（覆盖 INSERT/SET/赋值三种写法）。"""
    vs = re.findall(r"schema_version[\"']\s*,\s*[\"'](\d+)", src_text)
    if "schema_version" in src_text:
        vs += re.findall(r"[\"']value[\"']\]\s*=\s*[\"'](\d{2,3})[\"']", src_text)
        vs += re.findall(r"SET\s+value\s*=\s*[\"'](\d{2,3})[\"']", src_text, re.I)
    return [v for v in vs if int(v) < int(cur)]


def touches_guard(src_text):
    """块内是否调用 init_db / start_api / TestClient。"""
    return bool(re.search(r"\binit_db\(|start_api|TestClient", src_text))


tests_dir = ROOT / "backend/tests"
upgraded_tests = []
for p in sorted(tests_dir.rglob("test_*.py")):
    txt = read(p)
    own = re.match(r"test_upgrade_v(\d+)\.py", p.name)
    own_v = own.group(1) if own else None
    chain = set(re.findall(r"upgrade_v(\d+)", txt))
    if own_v:
        chain.add(own_v)
        upgraded_tests.append((p, txt, chain))
    # [5] 硬编码 SCHEMA_VERSION 断言（文件级，足够精确）
    for mm in re.finditer(r"SCHEMA_VERSION\s*={1,3}\s*[\"'](\d+)[\"']", txt):
        line = txt[: mm.start()].count("\n") + 1
        if mm.group(1) != cur:
            problems.append(
                "[5] %s:%d 断言 SCHEMA_VERSION=='%s'，当前已是 %s——改为读库 meta 与"
                " SCHEMA_VERSION 常量比较（升版免改），或更新字面量"
                % (p.relative_to(ROOT), line, mm.group(1), cur))
    # [5b] 跟随旧版升级模块常量的断言：如 SCHEMA_VERSION == upgrade_v135.TARGET_VERSION
    #      上次修 v133 时这么写过，链尾升到 v136 后同样会挂，必须一并识别。
    for mm in re.finditer(
            r"SCHEMA_VERSION\s*={1,3}\s*upgrade[_v]*(\d+)\.(?:TARGET|SOURCE)_VERSION", txt):
        line = txt[: mm.start()].count("\n") + 1
        if mm.group(1) != cur:
            problems.append(
                "[5] %s:%d 断言跟随 upgrade_v%s 的版本常量，当前已是 v%s——改为读库 meta 与"
                " SCHEMA_VERSION 常量比较（升版免改），或更新到当前版模块"
                % (p.relative_to(ROOT), line, mm.group(1), cur))
    # [4] 按函数粒度：fixture/测试造了旧库，同函数（或其 fixture）又触碰版本守卫
    #     先收集造旧库的 fixture 名，再把测试函数与其引用的 fixture 归并判断。
    old_fixtures = {}
    blocks = list(iter_blocks(txt))
    for _, blk in blocks:
        if "@pytest.fixture" in blk:
            vs = builds_old_db(blk)
            if vs:
                old_fixtures[block_name(blk)] = max(vs, key=int)
    for lineno, blk in blocks:
        if "@pytest.fixture" in blk or not block_name(blk):
            continue
        params = re.search(r"def\s+\w+\s*\(([^)]*)\)", blk)
        args = set(re.findall(r"\w+", params.group(1))) if params else set()
        old_used = [v for name, v in old_fixtures.items() if name in args]
        own_old = builds_old_db(blk)
        olds = own_old + old_used
        # pytest.raises 包着的 init_db 是守卫测试（预期被拒），不算缺口
        if olds and touches_guard(blk) and cur not in chain and "pytest.raises" not in blk:
            problems.append(
                "[4] %s:%d 构造了 v%s 旧库且调用 init_db/start_api/TestClient，"
                "但升级链只到 v%s——会被版本守卫拒绝，需在链尾追加 upgrade_v%s"
                % (p.relative_to(ROOT), lineno + 1, max(olds, key=int),
                   max(chain, key=int) if chain else "（无升级链）", cur))
            flagged.add(p.relative_to(ROOT).__str__())

if upgraded_tests:
    print("[4] 迁移用例升级链：")
    for p, txt, chain in upgraded_tests:
        rel = p.relative_to(ROOT)
        tail = max(chain, key=int) if chain else "无"
        guard = "（不触碰版本守卫）" if not touches_guard(txt) else ""
        mark = "✓" if cur in chain or str(rel) not in flagged else "✗"
        print("    %s 链尾 v%s %s%s" % (rel, tail, mark, guard))
else:
    print("[4] 未发现 test_upgrade_v*.py 用例")

# ---- 汇总 ----
if notes:
    print()
    for n in notes:
        print("提示: " + n)
if problems:
    print()
    print("需要调整（共 %d 项）：" % len(problems))
    for x in problems:
        print("  - " + x)
    print("先处理以上问题再跑全量。")
    sys.exit(1)
print()
print("预检通过，无版本一致性问题，可以跑全量。")
