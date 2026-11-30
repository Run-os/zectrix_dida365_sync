# 同步逻辑评审 v2（2026-11-30 复核）

> v1 的部分结论基于推断，本版按 **DIDA365 官方 OpenAPI**（developer.dida365.com）与 **Zectrix 官方文档**（wiki.zectrix.com/zh/software/api-docs，同步于 2026-10-13）+ **只读实测**重新校准。  
> 实测方式：对 `/open/v1/task/filter` 发起 6 组只读 POST，不写任何数据。

## 0. 复核结论：v1 有 4 条判断错误，已撤回

| # | v1 的判断                                                  | 复核结果                                                                               | 依据                                   |
| - | ------------------------------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------------ |
| 1 | DIDA `POST /task/{id}` 是整体替换，会清空 tags/items/reminders   | **错，撤回**。Update Task 只要求 `id` + `projectId` 必填，其余字段全部 optional，属于**部分更新**，未传字段不受影响 | 官方 spec 参数表：仅 `id`、`projectId` 标 Yes |
| 2 | Zectrix `PUT /todos/{id}` 全量替换，只传 description 会清空 title | **错，撤回**。文档明确列「请求体可更新字段」，示例就是只传 `{"title": "..."}`                                 | Zectrix 文档「更新待办」                     |
| 3 | 官方 API 没有 etag / 增量能力                                   | **半错**。任务对象**有** `etag` 和 `etimestamp`（实测 9/9 条均含），但没有基于 etag 的增量/游标端点             | 实测 + 官方 spec 无 sync token            |
| 4 | 子任务 items 无法同步、repeatFlag 可能不返回                         | **错，撤回**。CHECKLIST 任务正常返回 `items`；`repeatFlag` 也正常返回                               | 实测：CHECKLIST 键含 `items`、`repeatFlag` |



> v1 的 P0：失败降级为空列表 → 批量误标完成、toggle 非幂等、失败仍推进屏障、无 timeout **全部成立**，见下。

---

## 1. 平台能力事实（本版基线，已确认）

### DIDA365 OpenAPI（`/open/v1`）

| 事实                                                     | 证据                                                           |
| ------------------------------------------------------ | ------------------------------------------------------------ |
| `POST /task/filter` 支持 `status`（0/2）与 **`projectIds`** | 传真实 projectId 返回 2 条且全部属于该项目；传配置项返回 0 条（该项目确无未完成任务）          |
| **filter 结果最多 200 条**（硬上限，不受 startDate/endDate 影响）     | `status=[2]` → 200；`status=[0,2]` → 200；加时间区间 → 仍 200        |
| 任务字段按需省略（无 dueDate 就没有该键）                              | 9 条未完成任务中，有截止时间的 6 条带 `dueDate`/`startDate`                  |
| `POST /task/{id}` 部分更新，`status` **不在**可更新字段中           | 官方参数表无 `status`；完成任务只能用 `/project/{pid}/task/{tid}/complete` |
| **没有「取消完成」端点**                                         | 官方端点清单里不存在 uncomplete                                        |
| `GET /project/{pid}/data` 只返回**未完成**任务                 | 官方 spec 标注 "Undone tasks under project"                      |
| 无分页、无 limit 参数、无增量游标                                   | 官方 spec 未定义任何分页/增量机制                                         |

### Zectrix OpenAPI

| 事实                                                                                     | 证据                    |
| -------------------------------------------------------------------------------------- | --------------------- |
| `GET /todos` 仅支持 `status`、`deviceId`，**无分页/无 updatedSince**                            | 官方参数表只有这两个            |
| `PUT /todos/{id}` **部分更新**，可更新字段仅 `title`/`description`/`dueDate`/`dueTime`/`priority` | 官方「请求体可更新字段」表         |
| **`repeatType` 不在可更新字段内** → 重复规则创建后无法修改，只能删除重建                                         | 同上                    |
| `PUT /todos/{id}/complete` **无参数 = 翻转（toggle）**，是改变完成状态的唯一途径                           | 官方「标记完成/取消完成」         |
| 待办 `id` 为 **integer**                                                                  | 文档类型标注 + 示例 `"id": 1` |
| 无 tags / 子任务 / 提醒 概念                                                                   | 字段表                   |

---

## 2. P0：会丢数据 / 会写错状态（复核后仍成立）

### 2.1 已完成列表拉取失败 → 批量把 Zectrix 任务标成完成

`sync.py:251-254` 把 `get_tasks(status=2)` 的 `None` 降级成 `[]`，于是 `dida_task_map` 缺全部已完成任务，`sync.py:342-354` 判「DIDA 里已不存在」→ 逐个 `complete_todo`。

**修法**：拉取失败即中止本轮，且不落盘屏障。

### 2.2 filter 的 200 条上限会造成「看不见的任务」（新发现，v1 未识别）

`dida_task_map` 只覆盖最近 200 条已完成任务。由此产生三个连锁后果：

1. **误标完成**：Zectrix 任务对应的 DIDA 任务若已完成且排在 200 条之外 → 走「任务不存在」分支 → 被标记完成（若它其实还该做，就是错的）；
2. **重复建任务**：若上一步的 `complete_todo` 失败（未写回 `completed=True`），进入反向同步时 `dida_id not in dida_task_map` → 落到 `sync.py:516-529` 的 create 分支 → **每轮新建一条重复任务**；
3. **状态漂移不可逆**：老任务永远「看不见」，任何状态变化都不会被发现。

**修法**（按代价从低到高）：

- 本地 `sync_state.json` 持久化「已见过的 DIDA id 集合」，凡命中历史集合但本轮未返回的任务，一律**保持原状、不判删除**（这条最关键，比任何分页都稳）；
- 拉已完成任务时**按项目分批**（`projectIds` 逐个项目请求），先覆盖你关心的清单；
- 再用 `startDate`/`endDate` 按时间窗滚动拉取历史（每窗 ≤200）。

### 2.3 `complete_todo` 是 toggle 且被自动重试包裹

`zectrix_api.py:76-81` + `error_handler.py:22`（`retryable_exceptions=(Exception,)`）。官方文档确认该接口**无参数、纯翻转**。5xx/超时后重试会把已成功的翻转再翻回来。

**修法**：写操作（complete/create/delete）不进重试白名单；改为「读状态 → 不一致才调 → 调用后回读校验」。

### 2.4 有失败也推进「上次同步屏障」

`sync.py:194` 无条件 `_save_last_sync_time()`，而 `bidirectional_sync` 内部多处静默 `return`。本轮没同步的 Zectrix 修改，下一轮被 `sync.py:480-489` 永久跳过。

另：`error_handler.py:57-60` 把 401/403 归为 4xx → 返回 `None`，token 过期表现为「同步成功」。

**修法**：本轮有失败就不落盘；401/403 抛 `AuthError` 中止；屏障改为「本轮成功处理的最大远端时间戳」。

### 2.5 所有请求没有 timeout

`dida_api.py` 与 `zectrix_api.py` 全部 `requests.*` 无 `timeout=`，半开连接会让进程无限挂起，与下一轮 cron 叠加成并发写。

---

## 3. P1：逻辑缺陷（复核后调整）

### 3.1 全天任务时区往返错位（确认 bug）

`mapper.py:134`：`dt_utc.strftime(...) + "Z"` 把本地 0 点当 UTC 发出。改为 `dt_utc.isoformat().replace("+00:00", "Z")`，并显式写 `isAllDay=True`。

### 3.2 `isAllDay` 从不回写（升级：因为 DIDA 是部分更新，缺省字段不会被改）

`zectrix_to_dida()` 不产出 `isAllDay`，而部分更新不会重算它 → DIDA 侧 `isAllDay` **永远停留在旧值**。这是「部分更新」语义下的新后果。

### 3.3 「取消完成」在 DIDA 侧无解（新发现，语义死结）

- DIDA Update Task **不接受 `status`**，只有 `/complete`，且**没有 uncomplete 端点**；
- 所以「在 Zectrix 取消勾选」→ `zectrix_to_dida` 传 `status=0` → 被忽略 → 下一轮 DIDA 仍为已完成 → 反向又把 Zectrix 标完成 → **用户无法取消完成**。

`sync.py:330-341` 的「Zectrix 已完成 → DIDA 完成」是单向且不可逆的。**建议在文档/日志里明确这条限制**，并让 `SYNC_COMPLETED=false` 保持默认。

### 3.4 时间戳截断死锁窗口（确认）

DIDA `modifiedTime` 毫秒被 `int()` 截到秒，与 Zectrix 秒级 `updateDate` 相等时两个 `should_update_*` 都返回 `False`。

### 3.5 读取未按项目过滤（确认，且正在发生）

实测 9 条未完成任务分布在 **4 个项目**（含 inbox 与 3 个清单），配置的 `DIDA_PROJECT_ID`（`67ea77d1...`）并不在这 4 个里面。也就是说**其他清单的任务正在被同步到墨水屏**。

**修法（已验证可行）**：`{"status":[0], "projectIds":[pid]}` 生效。增加 `DIDA_PROJECT_IDS`（多值）配置，读取与新建都用它。

### 3.6 `status` 在 Zectrix 创建时被忽略（新发现）

`Mapper.dida_to_zectrix()` 产出 `status`，但 Zectrix 创建/更新的可更新字段里**没有 status**。所以 `SYNC_COMPLETED=true` 时，把一条已完成的 DIDA 任务新建到 Zectrix，结果是**未完成任务**。

**修法**：创建成功后，若目标为已完成，再调一次 `complete_todo`（新建必为未完成，翻转一次即可，不需要回读）。

### 3.7 重复任务：只能「删了重建」，不能改规则

Zectrix 的 `repeatType` 仅创建时可写。所以：

- 创建时可以按 `repeatFlag`（RRULE）写 `repeatType`/`repeatWeekday`/`repeatMonth`/`repeatDay`；
- **已有任务改重复规则无法同步**，只能删除重建（现在的实现方向没错，只是粗暴且丢失 Zectrix 侧历史）。

### 3.8 子任务 items 可同步但未实现

CHECKLIST 任务实测返回 `items`（`[{title, status, ...}]`），Zectrix 无对应结构，只能以文本形式拼进 `description`，且完成后状态无法回传。

---

## 4. 方案：基线三路合并（结论不变，约束更新）

因两端都**没有分页、没有增量游标**（DIDA 有 etag 但无游标），全量拉取不可避免。所以重点不是省请求，而是**状态正确性**。

`data/sync_state.json` 建议：

```json
{
  "version": 2,
  "last_run": {"started": 1796050000, "status": "ok", "done_max_ts": 1796049900},
  "seen_dida_ids": ["...", "..."],
  "links": {
    "dida:<id>": {
      "zectrix_id": 123,
      "baseline_hash": "sha1:...",
      "dida_etag": "cic6e3cg",
      "zectrix_update": 1796049900
    }
  }
}
```

`seen_dida_ids` 直接解决 200 条上限带来的误判；`baseline_hash` 三路合并解决时钟不可靠与死锁窗口；`links` 让关联不再依赖 description 里的 marker（marker 保留仅为兼容）。

判定表：

| DIDA 变了 | Zectrix 变了 | 动作                                           |
| ------- | ---------- | -------------------------------------------- |
| 否       | 否          | 跳过                                           |
| 是       | 否          | DIDA → Zectrix                               |
| 否       | 是          | Zectrix → DIDA（若为「取消完成」则记 warning，DIDA 无此能力） |
| 是       | 是          | 字段级合并 + 冲突日志；完成态按「完成优先」单向收敛                  |

---

## 5. 建议落地顺序（按修正后优先级）

1. **止血**：2.1（失败即中止）、2.4（失败不落盘 + 401 中止）、2.5（timeout）、2.3（写操作不重试）—— 纯防御，不动模型。
2. **修 200 条上限的误判**：引入 `seen_dida_ids`（改动小、收益最大，直接消灭「误标完成 / 重复建任务」）。
3. **项目过滤**：`projectIds`（已验证可用），停止把其他清单灌进设备。
4. **映射修正**：3.1 时区、3.2 `isAllDay`、3.4 时间戳兜底、3.6 已完成任务创建后补 toggle。
5. **功能补齐**：repeatFlag ↔ repeatType（仅创建时）、items → description 文本。
6. **v2**：三路合并 + links 表 + 汇总日志 + 纯函数单测。
