# Zectrix DIDA365 Sync

Zectrix 墨水屏待办事项与 DIDA365（滴答清单开放 API）之间的同步工具。

## 项目目标

这个项目的核心目标是让 DIDA365 和 Zectrix 设备上的待办事项保持尽量一致。当前实现以双向同步为主：DIDA365 任务会写入 Zectrix，Zectrix 待办也会反向写回 DIDA365。

## 主要特性

- 支持 DIDA365 和 Zectrix 之间的双向同步。
- 通过在 Zectrix 的 description 中写入 [DIDA365:任务ID] 标记来建立关联。
- 支持标题、正文、截止日期、截止时间、优先级和完成状态同步。
- 使用 sync_state.json 持久化上次同步完成时间，降低双向覆盖风险。
- 仅执行一次同步，完成后退出。
- 内置重试和 API 错误处理。
- 运行日志同时输出到控制台和 logs 目录。

## 目录结构

- main.py: 程序入口。
- config.py: 环境变量加载与配置校验。
- dida_api.py: DIDA365 API 封装。
- zectrix_api.py: Zectrix API 封装。
- mapper.py: 两端字段和时间格式映射。
- sync.py: 对外入口 `SyncManager`（状态文件、运行抬头、统计、退出码）。
- syncer_v2.py: 同步引擎本体（拉取、一对一合并、新建、孤儿处理）。
- merge.py: 三路合并纯函数（无网络依赖，单测主力）。
- state.py: 状态文件读写（links 基线、seen ids、原子落盘）。
- stats.py: 单轮计数与统计文案。
- logfmt.py: 任务日志的对齐格式化。
- errors.py: 统一异常（`SyncAborted` / `AuthError`）。
- error_handler.py: 重试和 API 错误处理装饰器。
- logger.py: 日志配置。
- test.py: 本地验证脚本。
- doc/api.md: 接口与字段说明。

## 环境要求

- Python 3.10 或更高版本。
- 能访问 DIDA365 Open API 和 Zectrix Open API。

## 安装依赖

```bash
pip install -r requirements.txt
```

## 环境变量

项目通过 .env 文件加载配置。当前代码实际读取的变量如下：

| 变量名          | 必填 | 默认值                            | 说明                             |
| --------------- | ---- | --------------------------------- | -------------------------------- |
| API_BASE        | 是   | https://cloud.zectrix.com/open/v1 | Zectrix API 基础地址             |
| API_KEY         | 是   | 无                                | Zectrix API Key                  |
| DEVICE_ID       | 是   | 无                                | Zectrix 设备 ID，通常是 MAC 地址 |
| DIDA_TOKEN      | 是   | 无                                | DIDA365 Bearer Token             |
| DIDA_PROJECT_ID | 是   | inbox                             | DIDA365 默认项目 ID（新建任务用） |
| DIDA_PROJECT_IDS | 否  | 空                                | 只同步这些清单，逗号分隔；留空=全部清单 |
| SYNC_COMPLETED  | 否   | false                             | 是否同步已完成任务               |
| AUTO_COMPLETE_MISSING | 否 | false                        | DIDA 侧找不到对应任务时是否自动把 Zectrix 任务标完成 |
| MAX_AUTO_COMPLETE | 否 | 3                                | 单轮自动完成的上限，防止误标雪崩 |
| MAP_REPEAT_TO_ZECTRIX | 否 | false                        | 是否把 DIDA 的重复规则映射成 Zectrix 的 repeatType |
| SYNC_DELETIONS  | 否   | false                             | 是否传播删除（一端删除则删另一端；改动方胜） |
| SYNC_WINDOW_BACK_DAYS | 否 | 366                          | 只同步「今天往前 N 天」内的任务；0 且 FORWARD 也为 0 = 不限 |
| SYNC_WINDOW_FORWARD_DAYS | 否 | 365                       | 只同步「今天往后 N 天」内的任务 |
| SYNC_WINDOW_MAX_QUERIES | 否 | 30                          | 触顶 200 条时二分补拉，最多查几次 |
| SYNC_UNDATED | 否 | false                              | 是否同步没有日期的任务；默认不同步 |
| DRY_RUN         | 否   | false                             | 只打印动作，不写远端、不落盘（预览用） |
| CONFLICT_PREFER | 否   | dida                              | 两端同时改了同一字段时以哪端为准 |

示例：

```env
API_BASE=https://cloud.zectrix.com/open/v1
API_KEY=your-zectrix-api-key
DEVICE_ID=00:00:00:00:00:00

DIDA_TOKEN=your-dida-token
DIDA_PROJECT_ID=inbox
# 留空表示读取全部清单；填写后只同步这些清单
DIDA_PROJECT_IDS=

SYNC_COMPLETED=false
AUTO_COMPLETE_MISSING=false
```


## 运行方式

直接启动主程序：

```bash
python main.py
```

程序启动后会执行一次同步，完成后退出。

命令行参数（覆盖 `.env` 里的对应开关）：

```bash
python main.py --dry-run          # 只看会做什么，不写远端、不改状态
python main.py --resync           # 备份旧状态后重建基线（以 DIDA365 为准对齐一次）
python main.py --only-completed   # 本次临时同步已完成任务
python main.py --deletions        # 本次临时开启删除传播
python main.py -v                 # DEBUG 日志
```

同一时刻只允许一个实例运行：进程通过 `data/.sync.lock` 互斥，拿不到锁会打印
`已有同步实例在运行（PID …），本次跳过` 并以退出码 0 结束（不算失败）。

## 验证脚本

```bash
PYTHONPATH=. python tests/test.py
```

覆盖字段映射、三路合并纯函数、dry-run 零写入、冲突裁决、首次建基线、孤儿任务、重复任务、完成联动等；测试会把状态文件重定向到临时路径，不会污染 `data/sync_state.json`。

## 同步规则

### 同步时间窗

默认只同步「近两年」的任务，条件是**查询时下发**给滴答的 `filter` 接口，而不是把全量拉回来再本地筛：

```
窗口 = 今天 - SYNC_WINDOW_BACK_DAYS 天  ~  今天 + SYNC_WINDOW_FORWARD_DAYS 天
```

默认 366 / 365，所以在 2026-12-01 这天窗口是 `2025-11-30 ~ 2027-12-01`。日志抬头会打印本轮实际生效的窗口：

```
12-01 23:50:01 [INFO]    范围：全部清单 · 时间窗：2025-11-30 ~ 2027-12-01 · 已完成任务：不同步 · 模式：真写
```

两条实现细节值得知道：

1. **没有 `dueDate` 的任务默认不同步**。滴答的日期窗口本来就会把它们排除（实测：未完成 9 条 → 加窗口后只剩 5 条，差的 4 条全是无日期），而这类任务没有时间基准，放开就等于把账号里的历史无日期任务全拉进来，「只同步近两年」随之失效。需要时可以 `SYNC_UNDATED=true` 打开——那时会额外补一次不带窗口的查询（同样受 200 条上限约束）。
2. **窗口内单次查询仍受 200 条上限**。任一窗口查询返回正好 200 条时，会把该时间区间**二分**再查一遍，递归到每段都不触顶为止（实测两年内 370 条已完成，6 次请求收敛）。补拉次数上限由 `SYNC_WINDOW_MAX_QUERIES` 控制，细到小时级仍触顶则告警、不再切分。

设备侧超出窗口、或没有日期的待办一律跳过，不计入「待确认」，统计里单列「范围外 N」。

### 数据关联

Zectrix 没有可直接保存外部 ID 的字段，所以项目使用 description 末尾的标记建立关联：

```text
[DIDA365:任务ID]
```

当 description 原本有内容时，标记会追加到末尾；同步回写时会先移除旧标记，再重新写入新的标记。

### 字段映射

- title 直接同步。
- DIDA365 的 content 映射到 Zectrix 的 description。
- DIDA365 的 dueDate 会转换为 Zectrix 的 dueDate 和 dueTime。
- Zectrix 的 dueDate 和 dueTime 会合并后转换回 DIDA365 的 startDate 和 dueDate。
- DIDA365 优先级 0/1/3/5 映射到 Zectrix 0/0/1/2。
- Zectrix 优先级 0/1/2 映射回 DIDA365 0/3/5。
- DIDA365 status 2 表示完成，对应 Zectrix completed=true。

### 时间处理

- DIDA365 时间字符串会兼容 Z、+0000、+08:00 这类格式。
- DIDA365 到 Zectrix 时会按 Asia/Shanghai 处理。
- Zectrix 到 DIDA365 时会把本地时间换算成 UTC 再写回。

这部分逻辑由 mapper.py 统一处理。

### 完成状态联动

同步时会先处理完成状态，再处理普通字段更新，目的是避免状态被后续更新覆盖：

- 如果 Zectrix 待办已完成，而 DIDA 任务仍未完成，会先把 DIDA 任务标记为完成。
- 如果 Zectrix 中存在 DIDA 标记，但 DIDA 任务已经不存在，当前实现会倾向于把 Zectrix 任务也标记为完成。

### 反向覆盖保护

程序每次同步完成后会把 UTC 时间戳写入 sync_state.json 的 last_sync_completion_time。

当执行 Zectrix -> DIDA365 更新时，如果某条 Zectrix 任务的 updateDate 不晚于上次同步完成时间，系统会认为这次变更可能来自上轮同步写回而非用户操作，从而跳过反向更新，避免把 DIDA365 上较新的内容覆盖掉。

## 错误处理

- 请求失败会自动重试，最多 3 次。
- 4xx 错误会记录日志并返回 None，通常表示参数或权限问题。
- 5xx 错误会继续走重试机制。
- 同步过程中如果某个项目或接口失败，日志会记录下来，尽量继续处理后续任务。

## 日志

日志同时写入控制台与 `logs/sync_YYYYMMDD.log`（保留最新 10 份），每行带 `月-日 时:分:秒` 与级别：

```
12-01 00:42:02 [INFO] 🔄 同步任务开始（v2 三路合并引擎）
12-01 00:42:02 [INFO]    范围：全部清单 · 已完成任务：不同步 · 模式：真写
12-01 00:42:03 [INFO] ----------------------------------------------------------------
12-01 00:42:03 [INFO] ① 检查 DIDA365 侧（→ Zectrix），DIDA365 共 209 条
12-01 00:42:03 [INFO]    跳过非任务类型：笔记 2 条
12-01 00:42:03 [INFO] ----------------------------------------------------------------
12-01 00:42:03 [INFO] ② 检查 Zectrix 侧（→ DIDA365），Zectrix 共 12 条（带标记 12）
12-01 00:42:03 [INFO] 任务：宽带续费                                 状态：核心字段未变化，跳过
12-01 00:42:03 [INFO] 📊 本轮结果：无变更，跳过 209 项（耗时 0.8s）
12-01 00:42:03 [INFO] ✅ 同步完成
```

几点约定：

- 抬头固定打印**引擎 + 本次生效的配置**（范围 / 是否同步已完成 / 真写还是 DRY-RUN），事后对账不用翻 `.env`。
- 逐任务行统一为 `任务：<标题>  状态：<结论>`，状态一律「结论在前」，失败以 `WARNING` 级别输出，便于 `grep WARNING` 定位。
- 无变更时统计收敛成一行；有变更或异常时展开为 `新建 Zectrix 1 · 更新 DIDA365 2 · …` 全量明细。
- 笔记（`kind=NOTE`）这类不参与同步的类型不再逐条打印，按类型汇总成一行。

## 同步引擎

只有一套：**基线三路合并**。状态文件里记录每个任务上次一致时的快照（`links.baseline`），每轮比对「本端现状 vs 基线」判断谁改了什么；两端都改同一字段时按 `CONFLICT_PREFER` 裁决并记冲突日志。

历史上的 v1（字段指纹 + 时间戳竞争）已删除，`SYNC_ENGINE` 不再有开关作用——老配置里留着 `SYNC_ENGINE=v1` 会在启动时告警提示删掉。

首次运行（状态文件里还没有 `links`）会以 DIDA365 为准对齐一次并建立基线，之后才进入双向合并。想先看它打算做什么：

```bash
DRY_RUN=true python main.py    # 只打印拟执行动作，不写远端、不落盘
```

## 已知限制

- DIDA365 的 `POST /task/filter` 单次最多返回 200 条，历史任务可能不在结果里。程序会把"本轮没拿到、但以前见过"的任务视为不可见并保持原状，不会据此自动标完成。
- 同步时间窗只覆盖 `dueDate` 在窗口内的任务：一条日期很老的任务如果被设备侧改到窗口内，它在滴答侧的旧日期仍会把这条任务挡在窗口之外，改动要等到滴答侧日期也进入窗口才会传播。
- 没有日期的任务整类不参与同步（`SYNC_UNDATED=true` 才纳入）：两端各自保留已有副本，但之后在这类任务上的改动不会互传。
- DIDA365 Open API 没有"取消完成"接口（更新任务时也不接受 `status`），所以在 Zectrix 把任务取消勾选无法回传，下一轮会被 DIDA 的已完成状态覆盖回来。
- Zectrix 的重复规则（`repeatType`）只在创建时生效，创建后无法通过更新接口修改；已有任务改重复规则只能删除重建。
- Zectrix 没有标签、子任务、提醒字段，这些数据只在 DIDA 侧保留，不会双向同步。
- 程序的退出码：本轮完整成功为 0；出现写失败、拉取失败或认证失败为 1（便于计划任务告警）。


## 相关文档

- [接口文档](doc/api.md)
