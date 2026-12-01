# API 文档

本文档按当前代码实现整理，优先反映程序真实调用方式，而不是单纯复述上游平台的公开说明。

## 1. 配置与运行约定

项目通过 .env 注入配置，`Config` 会在启动时读取并校验这些变量：

| 变量名          | 必填 | 默认值                            | 说明                     |
|-----------------|------|-----------------------------------|--------------------------|
| API_BASE        | 是   | https://cloud.zectrix.com/open/v1 | Zectrix API 基础地址     |
| API_KEY         | 是   | 无                                | Zectrix API Key          |
| DEVICE_ID       | 是   | 无                                | Zectrix 设备 ID          |
| DIDA_TOKEN      | 是   | 无                                | DIDA365 Bearer Token     |
| DIDA_PROJECT_ID | 是   | inbox                             | DIDA365 默认项目（新建任务用） |
| DIDA_PROJECT_IDS | 否  | 空                                | 只读取这些清单，逗号分隔；留空=全部 |
| SYNC_COMPLETED  | 否   | false                             | 是否同步已完成任务       |
| AUTO_COMPLETE_MISSING | 否 | false                        | DIDA 侧找不到对应任务时是否自动标完成 |
| MAX_AUTO_COMPLETE | 否 | 3                                | 单轮自动完成上限         |
| MAP_REPEAT_TO_ZECTRIX | 否 | false                       | 是否把 repeatFlag 映射成 Zectrix 重复字段 |
| SYNC_ENGINE     | 否   | （已废弃）                        | v1 引擎已删除，读到非 v2 的值会告警并忽略 |
| SYNC_DELETIONS  | 否   | false                             | 是否传播删除（一端删除则删另一端，改动方胜） |
| DIDA_COMPLETED_MONTHS | 否 | （已废弃）                   | 由 SYNC_WINDOW_* 取代，见 5.10 |
| SYNC_WINDOW_BACK_DAYS | 否 | 366                          | 同步窗口往前天数；与 FORWARD 同时为 0 表示不限 |
| SYNC_WINDOW_FORWARD_DAYS | 否 | 365                       | 同步窗口往后天数         |
| SYNC_WINDOW_MAX_QUERIES | 否 | 30                          | 触顶 200 条时二分补拉的上限次数 |
| SYNC_UNDATED | 否 | false                              | 是否同步没有日期的任务 |
| DRY_RUN         | 否   | false                             | 只打印动作，不写远端、不落盘   |
| CONFLICT_PREFER | 否   | dida                              | 两端同改同一字段时的裁决方向   |
| SYNC_INTERVAL   | 否   | 300                               | 同步间隔时间（秒）       |
| SYNC_DIRECTION  | 否   | bidirectional                     | 同步方向（暂未实际使用） |

程序启动流程：

1. 加载 config/.env。
2. 创建 DidaAPI 和 ZectrixAPI 客户端。
3. 执行一次双向同步。
4. 仅当本轮无失败时，将上次同步完成时间与已见过的 DIDA 任务 ID 写入 data/sync_state.json。
5. 完成后退出，不再启动后台定时任务；退出码 0=成功，1=有失败或中止。

## 2. DIDA365 API

### 2.1 基础信息

- 基础地址: https://api.dida365.com/open/v1
- 认证方式: Bearer Token
- 请求头:

```http
Authorization: Bearer <DIDA_TOKEN>
Content-Type: application/json
```

### 2.2 获取项目列表

- 方法: GET
- 路径: /project
- 用途: 获取当前账号下可访问的项目列表。

返回值是一个项目数组，常用字段如下：

| 字段       | 说明                            |
|------------|---------------------------------|
| id         | 项目 ID                         |
| name       | 项目名称                        |
| kind       | 项目类型，常见值为 TASK 或 NOTE |
| viewMode   | list 或 kanban                  |
| permission | 共享项目权限                    |
| sortOrder  | 排序权重                        |

### 2.3 获取项目任务

- 方法: GET
- 路径: /project/{projectId}/data
- 用途: 拉取指定项目下的任务和列信息。

返回对象包含：

- project: 项目信息。
- tasks: 任务列表。
- columns: 看板列列表。

任务字段中，当前代码实际会用到：

| 字段         | 说明                 |
|--------------|----------------------|
| id           | 任务 ID              |
| projectId    | 所属项目             |
| title        | 标题                 |
| content      | 正文                 |
| dueDate      | 截止时间             |
| startDate    | 开始时间             |
| priority     | 优先级，0/1/3/5      |
| status       | 状态，0=待办，2=完成 |
| modifiedTime | 最后修改时间         |
| isAllDay     | 是否全天             |

### 2.4 创建任务

- 方法: POST
- 路径: /task
- 用途: 在 DIDA365 中创建任务。

请求体常用字段：

| 字段      | 必填 | 说明                |
|-----------|------|---------------------|
| title     | 是   | 任务标题            |
| projectId | 否   | 项目 ID，默认收集箱 |
| content   | 否   | 任务内容            |
| startDate | 否   | 开始时间，ISO 8601  |
| dueDate   | 否   | 截止时间，ISO 8601  |
| priority  | 否   | 0/1/3/5             |
| status    | 否   | 0=待办，2=完成      |

代码会把 Zectrix 待办转换成 DIDA 任务后调用这个接口。

### 2.5 更新任务

- 方法: POST
- 路径: /task/{taskId}
- 用途: 更新已有任务。

注意：当前代码使用的是 POST，不是 PUT。

更新时通常会补齐这些字段：

- id
- projectId
- title

### 2.6 标记完成

- 方法: POST
- 路径: /project/{projectId}/task/{taskId}/complete
- 用途: 将指定任务标记为已完成。

如果该任务已存在于 DIDA365 中但 Zectrix 已完成，SyncManager 会调用这个接口同步完成状态。

### 2.7 按状态过滤任务

- 方法: POST
- 路径: /task/filter
- 用途: 按条件筛选任务。

请求体中的 status 参数：

| status 值 | 说明       |
|-----------|------------|
| 0         | 未完成任务 |
| 2         | 已完成任务 |

当前代码的实际行为：

- 调用 `get_tasks(status=0)` 获取未完成任务列表。
- 调用 `get_tasks(status=2)` 获取已完成任务列表。
- 两列表合并后用于完成态联动和常规同步。

请求示例（获取未完成任务）：

```bash
curl --request POST \
  --url https://api.dida365.com/open/v1/task/filter \
  --header 'Authorization: Bearer xxxxxxx' \
  --header 'content-type: application/json' \
  --data '{
  "status": [0]
}'
```

返回示例：

```json
[
  {
    "id": "69a85785b9061f3c217e9de6",
    "projectId": "69a850f41c20d2030e148fdf",
    "sortOrder": -2199023255552,
    "title": "task1",
    "content": "",
    "desc": "",
    "startDate": "2026-03-05T00:00:00.000+0000",
    "dueDate": "2026-03-05T00:00:00.000+0000",
    "timeZone": "America/Los_Angeles",
    "isAllDay": false,
    "priority": 0,
    "status": 0,
    "tags": [
      "tag"
    ],
    "etag": "cic6e3cg",
    "kind": "TEXT"
  },
  {
    "id": "69a8ea79b9061f4d803f6b32",
    "projectId": "69a850f41c20d2030e148fdf",
    "sortOrder": -3298534883328,
    "title": "task2",
    "content": "",
    "startDate": "2026-03-05T00:00:00.000+0000",
    "dueDate": "2026-03-05T00:00:00.000+0000",
    "timeZone": "America/Los_Angeles",
    "isAllDay": false,
    "priority": 0,
    "status": 0,
    "tags": [
      "tag"
    ],
    "etag": "0nvpcxzh",
    "kind": "TEXT"
  }
]
```

kind 字段说明：

| kind 值   | 说明                             |
|-----------|----------------------------------|
| TEXT      | 普通待办任务                     |
| NOTE      | 便签                             |
| CHECKLIST | 待办清单，清单内可包含多个子任务 |


## 3. Zectrix API

### 3.1 基础信息

- 基础地址: 由 API_BASE 指定，默认 https://cloud.zectrix.com/open/v1
- 认证方式: API Key
- 请求头:

```http
X-API-Key: <API_KEY>
Content-Type: application/json
```

### 3.2 获取待办列表

- 方法: GET
- 路径: /todos
- 查询参数:

| 参数     | 必填 | 说明               |
|----------|------|--------------------|
| deviceId | 是   | 设备 ID            |
| status   | 否   | 0=未完成，1=已完成 |

当前代码的实际行为：

- 如果显式传入 status，就只获取对应状态。
- 如果不传 status，就分别获取 status=0 和 status=1，然后合并去重。

返回结构为：

```json
{
  "code": 0,
  "msg": "success",
  "data": []
}
```

常用字段如下：

| 字段        | 说明                   |
|-------------|------------------------|
| id          | 待办 ID                |
| title       | 标题                   |
| description | 描述                   |
| dueDate     | 截止日期，yyyy-MM-dd   |
| dueTime     | 截止时间，HH:mm        |
| priority    | 0=普通，1=重要，2=紧急 |
| completed   | 是否完成               |
| updateDate  | Unix 时间戳            |
| deviceId    | 设备 ID                |

### 3.3 创建待办

- 方法: POST
- 路径: /todos
- 用途: 在设备上创建待办事项。

请求体常用字段：

| 字段          | 必填 | 说明                             |
|---------------|------|----------------------------------|
| title         | 是   | 标题                             |
| description   | 否   | 描述                             |
| dueDate       | 否   | yyyy-MM-dd                       |
| dueTime       | 否   | HH:mm                            |
| repeatType    | 否   | none/daily/weekly/monthly/yearly |
| repeatWeekday | 否   | 周几，weekly 使用                |
| repeatMonth   | 否   | 月份，yearly 使用                |
| repeatDay     | 否   | 日，monthly/yearly 使用          |
| priority      | 否   | 0/1/2                            |
| deviceId      | 否   | 设备 ID，空则为个人待办          |

如果请求体没有 deviceId，代码会自动补上当前设备 ID。

### 3.4 更新待办

- 方法: PUT
- 路径: /todos/{todoId}
- 用途: 更新已有待办。

当前代码会保持以下字段可空：

- dueDate
- dueTime

这两个字段如果为 None，会原样写成 null。

### 3.5 完成/取消完成

- 方法: PUT
- 路径: /todos/{todoId}/complete
- 用途: 切换待办的完成状态。

当前同步逻辑里，这个接口既用于把未完成标记为完成，也用于维持与 DIDA365 的完成状态一致。

### 3.6 删除待办

- 方法: DELETE
- 路径: /todos/{todoId}
- 用途: 删除指定待办事项。

当前代码中，该接口用于处理重复任务的旧周期清理：当 Zectrix 已完成且对应的 DIDA 任务为重复任务（repeatFlag 非空）时，会调用此接口删除 Zectrix 中的旧周期任务，以便 DIDA 侧生成新周期任务后重新同步。

## 4. 数据映射规则

### 4.1 DIDA365 -> Zectrix

当前由 Mapper.dida_to_zectrix 执行，输出的是 Zectrix 的待办更新/创建 payload。

| DIDA365 字段                   | Zectrix 字段      | 实际规则                                                                                                                                                                                                                              |
|--------------------------------|-------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| title                          | title             | 直接映射，缺省为空字符串。                                                                                                                                                                                                            |
| content                        | description       | 先取 content 文本，再在末尾拼接 DIDA 标记 [DIDA365:{id}]。                                                                                                                                                                            |
| id                             | description       | 只要存在 id，就写入标记；若 content 非空，格式为 content + 空格 + 标记；若 content 为空，则 description 仅为标记。                                                                                                                    |
| dueDate / startDate / isAllDay | dueDate / dueTime | 1) 若 dueDate 与 startDate 都为空，dueDate/dueTime 都置为 null。2) 若 dueDate 存在，按 ISO 里的偏移解析后转 Asia/Shanghai。3) dueDate 固定输出 yyyy-MM-dd。4) isAllDay=true（或老数据缺字段且时间为 00:00）时 dueTime 置空；否则输出 HH:mm，**00:00 也照常输出**。 |
| repeatFlag                     | repeatType 等     | 仅在 `MAP_REPEAT_TO_ZECTRIX=true` 时映射，见 4.5。 |
| priority(0/1/3/5)              | priority(0/1/2)   | 0->0, 1->0, 3->1, 5->2，未知值默认 0。                                                                                                                                                                                                |
| status(0/2)                    | status(0/1)       | status=2 映射为 1（完成），否则为 0（未完成）。同时返回 completed 布尔值；Zectrix 的写接口不接受 status/completed，由同步层用 toggle 接口改状态。                                                                                     |

补充说明：

- 该函数返回 status 和 completed；completed 在同步层用于比较/状态切换。
- description 的 DIDA 标记是跨端关联主键来源，后续反向同步依赖该标记提取 DIDA 任务 ID。

### 4.2 Zectrix -> DIDA365

当前由 Mapper.zectrix_to_dida 执行，输出的是 DIDA 任务更新/创建 payload。

| Zectrix 字段                    | DIDA365 字段        | 实际规则                                                                                                                                                                                          |
|---------------------------------|---------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| description 中的 [DIDA365:{id}] | id                  | 先从 description 解析标记作为 DIDA 任务 ID；若无标记则 id 为 None。                                                                                                                               |
| title                           | title               | 直接映射，缺省为空字符串。                                                                                                                                                                        |
| description                     | content             | 去除 DIDA 标记后的纯文本写入 content。                                                                                                                                                            |
| dueDate / dueTime               | startDate / dueDate | 1) dueDate+dueTime 同时存在：按北京时间的墙钟解析，转 UTC 后 startDate=dueDate，isAllDay=false。2) 仅 dueDate 存在：按**北京时间 0 点**解析转 UTC（即前一天 16:00Z），isAllDay=true。3) dueDate 为空：不写时间字段，由同步层在「原任务有日期」时显式传 null 清空。 |
| dueDate / dueTime               | isAllDay / timeZone | 存在日期时显式写 isAllDay，并固定 timeZone=Asia/Shanghai，保证 DIDA 侧显示的日期与设备一致。 |
| repeatType 等（仅新建时）        | repeatFlag          | 见 4.5；Zectrix 的重复规则不可更新，只在创建 DIDA 任务时带过去。 |
| priority(0/1/2)                 | priority(0/3/5)     | 0->0, 1->3, 2->5，未知值默认 0。                                                                                                                                                                  |

补充说明：

- zectrix_to_dida 结果里仅在 due_date 非空时才附带 startDate / dueDate / isAllDay / timeZone。
- 反向更新时若 id 存在，会走更新；id 不存在则走新建并强制补 projectId。
- 不再输出 status 字段：DIDA 的更新接口不接受 status，完成任务只能用 /complete。

### 4.3 时间处理

代码中的时间处理有几个关键点：

- DIDA365 的时间字符串会兼容 Z 和 +0000 格式。
- DIDA365 到 Zectrix 时会按 Asia/Shanghai 转换成 yyyy-MM-dd 和 HH:mm。
- Zectrix 到 DIDA365 时会按 Asia/Shanghai 组装后再转 UTC。

这部分逻辑由 mapper.py 中的 _parse_dida_datetime、dida_to_zectrix 和 zectrix_to_dida 实现。

### 4.4 快照口径（三路合并的比较单位）

每个任务在两端各归一成一个快照，参与比较的字段是 `title` / `content` / `due` / `priority`，完成态 `completed` 单独处理：

```python
{"title": str, "content": str, "due": (date, time) | None,
 "priority": int, "completed": bool}
```

归一规则：

1. 文本去掉首尾空白，`None` 视作空字符串。
2. `due` 统一成 `(dueDate, dueTime)` 二元组，空日期为 `None`；DIDA 侧先经 `dida_to_zectrix` 映射，避免时区与格式差异导致误判。
3. Zectrix 的 `content` 先移除 `[DIDA365:xxx]` 标记再比较（标记只用于冗余关联，不参与内容判定）。
4. 快照与状态文件里的 `baseline` 逐字段对比：谁偏离基线谁就是改动方，见「6. 同步引擎」。

### 4.5 重复规则映射（`MAP_REPEAT_TO_ZECTRIX`）

DIDA 用 `repeatFlag`（RFC 5545 RRULE），Zectrix 用 `repeatType` + `repeatWeekday`/`repeatMonth`/`repeatDay`。

| RRULE | Zectrix |
|---|---|
| `FREQ=DAILY;INTERVAL=1` | `repeatType=daily` |
| `FREQ=WEEKLY;BYDAY=MO` | `repeatType=weekly`, `repeatWeekday=1`（SU=0…SA=6） |
| `FREQ=MONTHLY;BYMONTHDAY=15` | `repeatType=monthly`, `repeatDay=15` |
| `FREQ=YEARLY;BYMONTH=3;BYMONTHDAY=8` | `repeatType=yearly`, `repeatMonth=3`, `repeatDay=8` |

约束：

- `INTERVAL` 不为 1 的规则（例如 `INTERVAL=350`）Zectrix 无法表达，**直接放弃映射**，不降级成 daily。
- `MAP_REPEAT_TO_ZECTRIX` 默认 false：DIDA→Zectrix 方向沿用「Zectrix 完成后删除旧周期、等 DIDA 生成新周期再同步」的策略。开启后会写入重复字段，同时**停用**删除旧周期规则（否则设备端与 DIDA 各滚一套周期会重复）。
- Zectrix→DIDA 方向不受该开关影响：新建 DIDA 任务时，若 Zectrix 侧有有效重复规则就带 `repeatFlag`（创建后 Zectrix 改不了重复规则）。

## 5. 同步行为

### 5.1 每轮流程

1. 拉取 DIDA365 未完成（status=0）与已完成（status=2）任务。**任一拉取失败即中止本轮**，不降级为空列表。
2. 拉取 Zectrix 设备待办。
3. 按 description 中的 `[DIDA365:xxx]` 建立 dida_id → todo 映射，其余进「无标记」列表。
4. ① DIDA 侧：`kind` 非 TEXT/CHECKLIST 的按类型汇总跳过；有配对的走三路合并；无配对的（且允许同步已完成）新建到 Zectrix。
5. ② Zectrix 侧：有标记但本轮没拿到 DIDA 任务的（孤儿）单独处理，见 5.5。
6. 无标记的 Zectrix 待办新建到 DIDA365。
7. 本轮无失败才落盘状态文件，失败则不推进（下一轮重试）。

### 5.2 去重与关联

关联有两份，各司其职：

- **`links`（状态文件，主）**：`dida_id → {zectrix_id, baseline}`。方向判定完全依赖它。
- **description 里的 `[DIDA365:xxx]`（冗余）**：用于首次建立关联、以及状态文件丢失后重建。

因此：有标记但本轮没拿到对应 DIDA 任务时**绝不新建**（避免 200 条上限造成重复任务）；无标记的 Zectrix 待办一律视为「设备侧新建」，推到 DIDA。

### 5.3 一对一合并

每对任务按三路合并判定（见「6. 同步引擎」的决策表）。特殊分支：

- **没有基线（首次见到这一对）**：以 DIDA365 为准对齐一次，不双向回推。对齐同时处理两件不在合并字段里的事——滴答已完成则设备补标完成；重复任务且设备已完成则删掉设备侧旧周期。反向（设备已完成、滴答未完成）留到下一轮由合并判定。
- **两端快照完全一致**：只刷新基线。

### 5.4 完成状态

- 目标是「完成」而设备未完成 → 调 Zectrix `complete_todo`（独立接口，不是靠 update 写 `completed`）。
- 目标是「完成」而滴答未完成 → 调 DIDA `complete_task`。
- 目标是「未完成」而滴答已完成 → DIDA 无 uncomplete 接口，记一次 warning 并在本地收敛，不会每轮重试。

### 5.5 孤儿任务（有标记但 DIDA 侧找不到）

按顺序判定：

1. 已在该状态文件 `seen_dida_ids` 里 → 视为「超出 200 条上限或被归档」，保持原状。
2. `AUTO_COMPLETE_MISSING=false`（默认）→ 只记 warning，不改状态。
3. `AUTO_COMPLETE_MISSING=true` → 才调 Zectrix `complete_todo`，并受 `MAX_AUTO_COMPLETE` 单轮上限约束。

### 5.6 重复任务

DIDA 有 `repeatFlag` 且 Zectrix 侧已完成 → 删除 Zectrix 旧周期任务，等 DIDA 滚到下一周期后重新同步。

开启 `MAP_REPEAT_TO_ZECTRIX` 后改为让设备端自己滚周期，此时**不再删除**（否则两端各滚一套会重复）。

### 5.7 新建后的关联回写

- Zectrix → DIDA 新建成功：把 description 规范化为「纯描述 + `[DIDA365:new_id]`」回写 Zectrix，同时写入 `links`。
- DIDA → Zectrix 新建成功：直接把 `links` 记上（设备侧不需要额外标记）。

### 5.8 状态落盘

仅在本轮无失败时写入 `data/sync_state.json`：

- `links`：每条关联的最后一致快照（baseline），方向判定的唯一依据。
- `seen_dida_ids`：历史见过的 DIDA 任务 ID，用于区分「被删除」与「被挤出 200 条上限」。
- `last_sync_completion_time`：最近一次成功同步的时间戳，仅作排查用。
- `version`：状态文件格式版本（当前 3）。

### 5.9 删除传播（`SYNC_DELETIONS`，默认关闭）

关闭时（默认）任一端删除都只影响自己那一侧：设备删了 → DIDA 任务保留，下轮重新建成待办；
DIDA 删了 → 设备侧待办保持原状。删除不可逆，所以默认选择「两端各自保留」。

开启后按「改动方胜」传播：

| 场景 | 动作 |
|---|---|
| 设备侧待办消失，DIDA 任务自基线以来**没改过** | 删除 DIDA 任务 |
| 设备侧待办消失，DIDA 任务**改过** | 保留 DIDA，按 DIDA 内容重新建成待办 |
| DIDA 任务消失且**确认已删除**，设备侧待办没改过 | 删除设备侧待办 |
| DIDA 任务消失且确认已删除，设备侧待办**改过** | 保留设备侧，按设备内容重新建到 DIDA |
| DIDA 任务消失但无法确认（无日期 / 查询失败 / 窗口内仍触顶） | 保持原状，不做任何删除 |

⚠️ 两个关键前提：

1. `filter` 有 200 条上限，「本轮没返回」不等于「被删了」。
2. **`GET /open/v1/project/{projectId}/task/{taskId}` 不能用来判断是否删除**。实测任务被删除后
   它仍然返回 200 和完整对象（`deleted` / `deletedTime` 都是 null），只有 `filter` 会把已删任务
   排除。早期版本按 GET 的 200/404 判断，导致「滴答删了 → 设备不删」这条路径从未生效。

所以确认方式是「项目 + 该任务日期前后各 2 天的窗口」查 `filter`：

```json
{"status": [0, 2], "projectIds": ["...<pid>"], 
 "startDate": "2026-12-13T00:00:00+0800", "endDate": "2026-12-17T23:59:59+0800"}
```

按 id 命中 = 还在；窗口内查不到 = 已删除；窗口内结果又是 200 条满额、或任务没有日期 → 返回
「不确定」，调用方保持原状。这个探测只在开启 `SYNC_DELETIONS` 且存在基线时才发起，数量很少。

### 5.10 同步时间窗（`SYNC_WINDOW_*`）

默认只同步近两年的任务，**条件下发到查询**，不是拉全量回来再本地筛：

```
窗口 = 今天 - SYNC_WINDOW_BACK_DAYS 天  ~  今天 + SYNC_WINDOW_FORWARD_DAYS 天
默认 366 / 365 → 2026-12-01 这天为 2025-11-30 00:00:00 ~ 2027-12-01 23:59:59 (+08:00)
```

每轮对 `status=0` / `status=2` 各做两步：

| 步骤 | 请求 | 说明 |
|---|---|---|
| ① 窗口查询 | `{"status":[n],"startDate":...,"endDate":...}` | 只取 `dueDate` 在窗口内的任务 |
| ①-a 二分补拉 | 同上，把时间区间对半切 | 仅当上一步返回正好 200 条时触发，递归到每段都不触顶 |
| ② 无日期补查（可选） | `{"status":[n]}` | 仅 `SYNC_UNDATED=true` 时执行 |

**无日期任务默认整类不同步**：实测日期窗口本来就会排除没有 `dueDate` 的任务（账号里 9 条未完成，加窗口后只剩 5 条，差的 4 条全是无日期），而这类任务没有时间基准——纳入就等于把账号历史无日期任务全量拉进来，「只同步近两年」失效。所以默认不查、不建、不推；需要时 `SYNC_UNDATED=true` 才额外补一次无窗口查询，补查结果只保留 `dueDate` 为空的那些。

**二分补拉**：整窗查询若返回 200 条，就把区间对半切再查，触顶的那一半继续切，直到每段都 <200。不按自然月切是因为任务通常集中在最近几个月，按月切固定要 25 次以上，二分通常 3~6 次收敛。实测（2026-12-01）：整窗 200 条触顶，二分 6 次后 200 → 370 条。补拉次数上限 `SYNC_WINDOW_MAX_QUERIES`（默认 30，设 0 按 30 处理）；细到小时级仍触顶则告警「可能有任务未取到」。

**设备侧**：`get_todos` 没有日期参数，因此在本地按 `dueDate` 判断是否在窗内。超窗的、以及没有日期的待办（除非 `SYNC_UNDATED=true`）都直接跳过，计入统计的「范围外」，不算「待确认」。

两个方向都设为 0 时退回旧行为：一次全量查询、不做窗口判断。

## 6. 同步引擎：基线三路合并

当前唯一引擎。历史版本里的 v1（时间戳竞争 + 字段指纹）已删除，`SYNC_ENGINE` 不再有开关作用（留了 `v1` 会在启动时告警提示删掉这行配置）。

### 6.1 为什么这么判定

靠「谁的时间戳更新」判断方向有两个问题：依赖两端时钟与秒级精度；两端同时改时后写的一方直接覆盖另一方。现在改成比对基线：

```
baseline = 上次同步成功时两端一致的内容快照
dida_changed   = 当前 DIDA  快照 != baseline
zectrix_changed = 当前 Zectrix 快照 != baseline
```

### 6.2 决策表

| DIDA 变了 | Zectrix 变了 | 动作 |
|---|---|---|
| 否 | 否 | 跳过，刷新基线 |
| 是 | 否 | 字段写入 Zectrix |
| 否 | 是 | 字段写入 DIDA |
| 是 | 是 | 逐字段：只有一端改的用该端；两端都改且不一致 → 记冲突，按 `CONFLICT_PREFER` 裁决 |

完成态单独处理（单值语义）：用同一套「谁偏离基线」判断方向，因此 **Zectrix 取消完成可以被识别**；但 DIDA 没有 uncomplete 接口，该方向只能告警并在本地收敛，不会每轮重试。

### 6.3 首次运行与 dry-run

- 状态文件里没有 `links` 时，会**以 DIDA365 为准对齐一次**并写入基线，日志打印「首次建基线，以 DIDA365 为准对齐」。之后才进入双向合并，避免升级瞬间把两边各改一遍。
- 首次对齐时同样处理两件不在合并字段里的事：滴答已完成 → 设备补标完成；重复任务且设备已完成 → 删除设备侧旧周期。反向（设备已完成、滴答未完成）留给下一轮由合并判定为「Zectrix 改动」再回写。
- `DRY_RUN=true` 只打印 `[DRY-RUN] 跳过写入：…`，不调用任何写接口，也不更新状态文件；统计行会显示「拟变更 N 项（DRY-RUN 未写入）」。
- 任一条任务的写操作失败 → 该任务不更新基线，本轮不计成功，下轮重试；整体失败会导致进程退出码为 1。

### 6.4 设计取舍

- `last_sync_completion_time` 不再作为反向同步屏障（基线本身就能识别"上轮写回"），只在状态文件里留作最近一次成功同步的时间戳。
- 重复任务：Zectrix 已完成且 DIDA 有 `repeatFlag` 时删除 Zectrix 旧周期；开启 `MAP_REPEAT_TO_ZECTRIX` 后改由设备端自己滚周期，此时不删。
- 新建任务后立即写入 `links`，同一轮内不会重复创建。

## 7. 错误处理与重试

读接口与写接口使用不同的装饰器组合：

- 读接口（获取列表/项目）：`retry_on_error` + `handle_api_error`，失败可重试。
- 写接口（创建/更新/完成/删除）：只用 `handle_write_error`，**不重试**。

当前策略：

| 错误类型             | 行为                                  |
|----------------------|---------------------------------------|
| 网络异常 / 5xx（读） | 最多重试 3 次，间隔按 1s、2s、4s 递增 |
| 网络异常 / 5xx（写） | 直接返回 None 并计失败，不重试（避免重复创建与状态翻转） |
| 401                  | 抛 AuthError，中止本轮且不推进同步屏障 |
| 其他 4xx（读）       | 记录错误并返回 None                   |

同步层的失败处理：

- 拉取未完成/已完成任务失败、拉取 Zectrix 列表失败 → 中止本轮，不写状态文件。
- 任一写操作失败 → 本轮视为不完整，不推进屏障，退出码 1。

## 8. 同步状态文件

程序会在项目 data 目录下维护 data/sync_state.json，核心字段如下：

```json
{
  "version": 3,
  "last_sync_completion_time": 1712999999,
  "seen_dida_ids": {
    "66f0c1a2b3d4e5f60718293a": "67ea77d1eba6f600000003ee"
  },
  "links": {
    "66f0c1a2b3d4e5f60718293a": {
      "zectrix_id": 221864,
      "baseline": {
        "title": "买牛奶",
        "content": "",
        "due": ["2026-03-20", "09:00"],
        "priority": 1,
        "completed": false
      }
    }
  }
}
```

`links` 是唯一的方向判定依据，**不要手工编辑**。删掉某条 link 等于让该任务重新「首次建基线」（以 DIDA 为准对齐一次）；整个文件删掉则会触发全量重建基线。

用途：

- `last_sync_completion_time`：最近一次完整同步结束的 UTC Unix 时间戳，仅作展示/排查，不参与方向判定。
- `links`：每条关联的最后一致快照（baseline），用于三路合并。
- `seen_dida_ids`：历史见过的 DIDA 任务 ID，用于区分「任务被删除」与「被挤出 200 条上限」。

## 9. 调试提示

- 如果配置加载失败，优先检查 DIDA_TOKEN、API_KEY、DEVICE_ID 是否存在。
- 如果 Zectrix 任务没有和 DIDA 任务对应，先确认 description 中是否带有 [DIDA365:任务ID]，或状态文件 `links` 里是否有这条关联。
- 如果时间看起来偏移，优先检查是否按 Asia/Shanghai 处理。
- 如果只看到部分待办，确认 Zectrix 的 status=0 和 status=1 是否都已拉取。
- 如果重复任务未正确同步，检查 DIDA 任务的 repeatFlag 字段是否非空，以及旧周期 Zectrix 任务是否已被删除。
- 日志里同一条任务每轮都在「首次建基线」，说明状态文件没写成功（检查 `data/` 目录权限与磁盘空间）。
- 日志里出现「两端都改了X，已按 dida 裁决」表示真冲突，附带的「冲突明细」会打印两端取值。
