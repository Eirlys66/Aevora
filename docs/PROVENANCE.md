# 历史来源审计（2026-11-14）

> 本报告仅对应 `ae77ac6`。之后新增或调整的代码未在这次比对范围内。当前分发说明见 [NOTICE](../NOTICE.md)。

本仓库代码主要由 AI 助手生成，作者提出设计意图与需求。设计与实现**参考了若干公开项目的思路**。

这份文件记录一次针对「本仓库是否含有上游代码片段」的技术审计，方法、数据与结论都在下面，供任何审阅者复核。

> **适用范围（本版）**
>
> - **审计对象**：GitHub `main` 的源码快照，commit **`ae77ac6`**（2026-11-14 首次公开）。
> - **覆盖范围**：该快照下全部 `.py` / `.ts` / `.tsx` 文件，共 208 个、76,977 行；其中满足下方纳入条件、实际参与比对的 198 个，合计 792,731 个 token。
> - **排除范围**：`node_modules`、`dist`、`build`、`assets`、`vendor`、`.venv`、`__pycache__`、备份目录与二进制文件；不足 300 token 的文件不参与比对。
> - **审计时间**：2026-11-14。
> - **上一版（2026-10-26）不适用于本快照**：那次审计的是当时尚未公开的开发版本，没有记录基线 commit SHA，也没有覆盖本次公开新增的文件，只能作为方法延续，**不能当作本次快照的审查证明**。

---

## 一、方法

把本仓库全部 `.py` / `.ts` / `.tsx` 源码，与下列上游仓库的全部源码做**token 级 6-gram 片段比对**。

- **分词**：标识符、数字、标点各自成 token；剔除纯注释行（`#`、`//`、`/*` 开头）与空行。
- **相似度指标**：`containment = |交集| / min(|A|, |B|)`，按**较短文件**计算——比 Jaccard 更适合发现「小文件被整体搬进大文件」。
- **过滤**：只纳入 ≥300 token 的文件；单文件上限 400 KB；跳过 `node_modules`、`dist`、`build`、`assets`、`vendor`、`.venv`、`__pycache__` 与备份目录。
- **核对方式**：先用倒排索引算出全部交集数，再对同源度 ≥0.08 的配对计算**最长连续重合 token 段**——这是区分「语言惯用写法」与「实质复制」的关键：抄代码会出现 200+ token 的连续块，巧合只会有十几个到几十个 token。

## 二、上游项目与许可证

| 项目 | 地址 | 许可证 | 比对所用副本 |
|---|---|---|---|
| Serein | github.com/Yinglianchun/Serein | MIT © 2026 ChiYouyu | 2026-10-23 解压快照，349 个源码文件 |
| Ombre Brain | github.com/P0luz/Ombre-Brain | MIT © 2026 P0lar1zzZ | 2026-10-18 解压快照，400 个源码文件 |
| AionsHome | github.com/death34018-hue/AionsHome | MIT © 2026 death34018-hue | 2026-10-17 解压快照，440 个源码文件 |
| 心潮念 | github.com/tianyupaipai-cmd/xinchao-nian | 顶层 AGPL-3.0；`xinchao/` 与 `bridge/` 为 MIT；`ombre-brain/` 为 MIT ＋ 二改者附加的非商业约束 | 2026-10-18 解压快照，142 个源码文件 |

## 三、结果

| 上游 | 最高同源度 | 超过 0.15 的配对数 | 最长连续重合 |
|---|---|---|---|
| Serein | 0.168 | 1 | 24 token |
| Ombre Brain | 0.138 | 0 | 37 token |
| AionsHome | 0.116 | 0 | 23 token |
| 心潮念 | 0.090 | 0 | 31 token |

各上游同源度最高的一对：

| 本仓库文件 | 上游文件 | 同源度 | 最长重合 | 重合内容 |
|---|---|---|---|---|
| backend/app/services/daily_memories.py | Serein `src/serein/adapters/bridge.py` | 0.168 | 24 token | `"role": row["role"], "created_at": row["created_at"]` |
| scripts/update_round.py | Ombre Brain `tools/debug_decision.py` | 0.138 | 20 token | `def build_parser() -> argparse.ArgumentParser: parser = argparse.ArgumentParser(description="` |
| backend/app/services/daily.py | AionsHome `aion-chat/message_dedup.py` | 0.116 | 21 token | `ensure_ascii=False, sort_keys=True, separators=(",", ":")` |
| sandbox/run.py | 心潮念 `ombre-brain/.../code_fingerprint.py` | 0.090 | 28 token | `def main(argv: list[str] \| None = None) -> int: parser = argparse.ArgumentParser` |

全库最长的连续重合段是 37 个 token，出现在 `backend/tests/test_drafter_config.py` 与 Ombre Brain `tests/mcp_llm_stub.py` 之间，内容为一段 `http.server` 的响应样板：

```python
self.send_response(200)
self.send_header("Content-Type", "application/json")
```

这类代码在任何用 `http.server` 写测试桩的地方都会出现，不含业务逻辑。

四段最长重合之外，其余命中同样集中在固定写法上：类型标注（`-> list[dict[str, Any]]`）、参数解析（`parser.add_argument("--json", action="store_true", ...)`）、JSON 序列化参数、`hashlib.sha256(...).hexdigest()`、SQL 单行查询。**没有出现业务分支、状态机、提示词或数据模型的成段重合。**

## 四、结论

**在「接触成立」的前提下（见第六节），本次审计没有发现上游代码被复制进 `ae77ac6` 的证据。**

- 文本层面：最高同源度 0.168，最长连续重合 37 个 token，内容均为语言惯用写法。
- 结构层面：与四个上游的表名无任何领域性重合（仅 `events` / `jobs` / `messages` / `tasks` 这类通用词）；共享标识符全部为 FastAPI / Pydantic / SQLite 框架词汇；记忆模型分属两套不同范式——上游为「桶管理＋衰减＋投影」，本仓库为「不可变版本＋来源引用＋事件流」。

这句话不等于「证明不存在」。本方法有明确盲区，见下节。任何据此作出的判断都应当与盲区一起阅读。

## 五、方法局限

1. **识别不了重写**：把函数改写一遍实现同样算法，相似度会很低。本方法只能排除「文本相似」，不能排除「逻辑相似」。
2. **抓不到短片段**：不足 300 token 的文件不纳入比对，其中可能藏着短函数。
3. **不评估结构相似**：接口顺序、模块划分、流程编排这一层的相似（SSO）属于法律判断，不是文本比对能回答的。
4. **上游副本没有版本号**：四次比对使用的是开发服务器上的解压快照（时间见第二节），不是 git 克隆，**无法给出对应的上游 commit SHA**。若上游在此之后改动，本次结论只对上述快照成立。
5. **只比对上述四个上游**，未覆盖其他可能存在影响的来源。

## 六、参考方式与接触情况

本项目在设计与实现阶段，作者明确指示 AI 助手**参考上述项目的实现方式**，但效果须达到作者自己描述的目标。上述项目的源码副本与开发环境在同一台服务器上。

**因此本说明不声称「未接触过上游代码」。** 接触是成立的——这是一个「看过参考实现、按自己的设计重写」的过程，不是干净房间（clean room）。

把这一点写明的理由：一份基于「我从没看过」的说明，一旦被证明看过就整体失效；而一份承认看过、并用可复核数据说明「没有复制表达」的说明，反而更稳。第三、五节的数据正是在这个前提下才有意义。

## 七、关于 AI 生成代码

本仓库代码由 AI 助手按作者的设计意图生成。作者提供需求、效果描述与判断标准，并对是否采纳参考实现中的具体做法作出取舍。

若日后发现某段代码与上游实质相同，将按对应上游的许可证要求处理：MIT 部分补充版权与许可声明；涉及 AGPL-3.0 或非商业附加约束的部分，重写或移除。
