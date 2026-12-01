"""同步引擎：基线三路合并（当前唯一引擎）

核心思路：
- 不靠「时间戳谁更新」猜方向，而是比对「本端现状 vs 基线快照」判断谁改了什么；
- 两端都改的字段按偏好裁决并记冲突，不再互相覆盖；
- 关联关系写进状态文件（links），description 里的 [DIDA365:xxx] 仅作冗余；
- 支持 dry-run：只打印将要执行的动作，不写任何远端数据。
"""

import logging
from datetime import datetime, timedelta, timezone

from .errors import AuthError, SyncAborted
from .logfmt import format_task_log
from .mapper import Mapper
from .merge import (
    apply_changes,
    dida_snapshot,
    merge_completed,
    merge_snapshots,
    zectrix_snapshot,
)
from .stats import SyncStats

logger = logging.getLogger(__name__)

# DIDA filter 单次返回上限
_FILTER_LIMIT = 200
# 时间窗口用固定 +08:00，与 mapper 的时区假设一致
_LOCAL_TZ = timezone(timedelta(hours=8))
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def _fmt_ts(value):
    return value.strftime(_TS_FORMAT)


def compute_window(back_days, forward_days, now=None):
    """计算同步时间窗，返回 (start, end)；两个方向都为 0 时返回 None（不限）

    默认 back=366 / forward=365：2026-12-01 这天得到
    2025-11-30 00:00:00 ~ 2027-12-01 23:59:59（+08:00）。
    """
    back_days = int(back_days or 0)
    forward_days = int(forward_days or 0)
    if back_days <= 0 and forward_days <= 0:
        return None

    now = now or datetime.now(_LOCAL_TZ)
    start = (now - timedelta(days=back_days)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    end = (now + timedelta(days=forward_days)).replace(
        hour=23, minute=59, second=59, microsecond=0)
    return start, end


# 二分补拉的最小时间片：细到这个粒度还触顶就只能告警，不再继续切
_MIN_SLICE = timedelta(hours=1)


def build_description(content, dida_id):
    clean = Mapper.remove_dida_id(content or "").strip()
    if not dida_id:
        return clean
    marker = f"[DIDA365:{dida_id}]"
    return f"{clean} {marker}" if clean else marker


class SyncV2:
    def __init__(self, dida_api, zectrix_api, config, state):
        self.dida_api = dida_api
        self.zectrix_api = zectrix_api
        self.config = config
        self.state = state
        self.stats = SyncStats()
        self.dry_run = bool(getattr(config, "dry_run", False))
        self.prefer = str(getattr(config, "conflict_prefer", "dida") or "dida")
        self.sync_deletions = bool(getattr(config, "sync_deletions", False))
        self._orphan_completed = 0
        # 无日期任务是否纳入同步（默认不纳入，见 _todo_in_scope 说明）
        self.include_undated = bool(getattr(config, "sync_undated", False))
        # 同步时间窗，整轮固定不变（跨零点运行时也不会中途换窗口）
        self.bounds = compute_window(
            getattr(config, "sync_window_back_days", 0),
            getattr(config, "sync_window_forward_days", 0))

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _info(self, title, message):
        logger.info(format_task_log(title, message))

    def _warn(self, title, message):
        logger.warning(format_task_log(title, message))

    _FIELD_NAMES = {
        "title": "标题", "content": "内容", "due": "日期", "priority": "优先级",
    }

    @classmethod
    def _fields_text(cls, fields):
        """['title','due'] -> '标题、日期'"""
        return "、".join(cls._FIELD_NAMES.get(f, f) for f in fields)

    @staticmethod
    def _done_text(completed):
        return "已完成" if completed else "未完成"

    def _winning_value(self, field, dida, zectrix, to_zectrix, to_dida):
        """取该字段合并后两端最终会采用的值"""
        if field in to_zectrix:
            return to_zectrix[field]
        if field in to_dida:
            return to_dida[field]
        if dida.get(field) == zectrix.get(field):
            return dida.get(field)
        return (zectrix.get(field) if self.prefer == "zectrix"
                else dida.get(field))

    def _conflict_note(self, conflicts, dida, zectrix):
        """把「哪个字段、选了谁、丢了什么」拼成一行可读的正文备注"""
        stamp = datetime.now().strftime("%Y-%m-%d")
        parts = []
        for field in conflicts:
            name = self._FIELD_NAMES.get(field, field)
            if self.prefer == "zectrix":
                kept, dropped = zectrix.get(field), dida.get(field)
                kept_side, dropped_side = "Zectrix", "DIDA365"
            else:
                kept, dropped = dida.get(field), zectrix.get(field)
                kept_side, dropped_side = "DIDA365", "Zectrix"
            parts.append(
                f"{name}采用{kept_side}「{self._show_value(kept)}」、"
                f"丢弃{dropped_side}「{self._show_value(dropped)}」")
        return f"〔同步冲突 {stamp}：{'；'.join(parts)}〕"

    @staticmethod
    def _append_note(content, note):
        content = (content or "").rstrip()
        return f"{content}\n{note}" if content else note

    @classmethod
    def _describe_conflicts(cls, fields, dida, zectrix):
        """只打印冲突字段的两端取值，不倾倒整个快照字典"""
        parts = []
        for field in fields:
            name = cls._FIELD_NAMES.get(field, field)
            parts.append(
                f"{name} DIDA365={cls._show_value(dida.get(field))}"
                f" / Zectrix={cls._show_value(zectrix.get(field))}")
        return "；".join(parts)

    @staticmethod
    def _show_value(value):
        if value is None or value == "" or value == []:
            return "空"
        if isinstance(value, (tuple, list)) and len(value) == 2:
            date_text, time_text = value
            return f"{date_text} {time_text}" if time_text else f"{date_text}（全天）"
        return str(value)

    # ------------------------------------------------------------------
    # 写入包装（统一处理 dry-run 与失败计数）
    # ------------------------------------------------------------------
    def _write(self, action, func):
        if self.dry_run:
            self.stats.planned += 1
            logger.info(f"[DRY-RUN] 跳过写入：{action}")
            return True
        try:
            return func() is not None
        except AuthError:
            raise
        except Exception as e:
            logger.error(f"写入失败（{action}）：{str(e)}")
            return False

    # ------------------------------------------------------------------
    # 拉取
    # ------------------------------------------------------------------
    def _fetch_dida(self, status):
        """按状态拉取任务，时间条件下发到查询里

        窗口开启时：
        1. 窗口查询：把 startDate/endDate 直接交给 filter，只取窗口内任务；
           单次最多 200 条，触顶时二分补拉；
        2. 无日期任务默认**不同步**（日期窗口本来就会把它们排除），
           这类任务没有时间基准，放开就等于把账号历史全量拉进来。
           需要时用 SYNC_UNDATED=true 打开，会额外补一次无窗口查询。

        窗口关闭（两个方向都为 0）时退回「一次全量查询」的旧行为。
        """
        if self.bounds is None:
            tasks, _ = self._query(status)
            return tasks

        start, end = self.bounds
        tasks, capped = self._query(status, _fmt_ts(start), _fmt_ts(end))
        if tasks is None:
            return None

        tasks = self._fill_slices(status, tasks, capped)
        if tasks is None:
            return None

        if not self.include_undated:
            return tasks

        undated = self._fetch_undated(status)
        if undated is None:
            return None

        merged = {t.get("id"): t for t in tasks if t.get("id")}
        for task in undated:
            merged[task["id"]] = task
        return list(merged.values())

    def _query(self, status, start_date=None, end_date=None):
        """发一次 filter 查询；配置了清单时按清单逐个查询后合并

        Returns:
            (tasks, capped)：tasks 为 None 表示查询失败；
            capped 表示是否有单次响应触到 200 条上限（结果可能不完整）
        """
        project_ids = getattr(self.config, "dida_project_ids", []) or []
        # 只有真的带窗口时才传日期参数，避免给旧调用方塞一堆 None
        kwargs = {"status": status}
        if start_date and end_date:
            kwargs["start_date"] = start_date
            kwargs["end_date"] = end_date

        if not project_ids:
            part = self.dida_api.get_tasks(**kwargs)
            if part is None:
                return None, False
            return part, len(part) >= _FILTER_LIMIT

        merged = {}
        capped = False
        for project_id in project_ids:
            part = self.dida_api.get_tasks(project_ids=[project_id], **kwargs)
            if part is None:
                return None, False
            if len(part) >= _FILTER_LIMIT:
                capped = True
            for task in part:
                dida_id = task.get("id")
                if dida_id:
                    merged[dida_id] = task
        return list(merged.values()), capped

    def _fill_slices(self, status, tasks, capped):
        """窗口查询触顶 200 条时，二分时间区间补拉，直到每段都不触顶

        不按自然月切：任务分布通常集中在最近几个月，二分能自适应，
        总量几百条时通常 3~5 次请求就收敛（按月切固定要 25 次以上）。
        """
        if not capped:
            return tasks

        limit = int(getattr(self.config, "sync_window_max_queries", 30) or 30)
        merged = {t.get("id"): t for t in tasks if t.get("id")}
        before = len(merged)
        pending = [tuple(self.bounds)]
        queried = 0
        give_up = False

        while pending and queried < limit:
            piece_start, piece_end = pending.pop(0)
            span = piece_end - piece_start
            if span < _MIN_SLICE:
                # 已经细到小时级还触顶，再切也没意义
                give_up = True
                continue

            middle = piece_start + span / 2
            for half in ((piece_start, middle),
                         (middle + timedelta(seconds=1), piece_end)):
                if half[0] > half[1]:
                    continue
                part, half_capped = self._query(
                    status, _fmt_ts(half[0]), _fmt_ts(half[1]))
                if part is None:
                    return None
                queried += 1
                if half_capped:
                    pending.append(half)
                for task in part:
                    if task.get("id"):
                        merged[task["id"]] = task

        if pending:
            give_up = True

        logger.info(
            f"   触顶 {_FILTER_LIMIT} 条，二分补拉 {queried} 次："
            f"{before} → {len(merged)} 条")
        if give_up:
            logger.warning(
                f"   仍有时间片触顶 {_FILTER_LIMIT} 条（已达补拉上限或已到小时级），"
                f"可能有任务未取到")
        return list(merged.values())

    def _fetch_undated(self, status):
        """补查没有 dueDate 的任务（日期窗口会把它们排除掉）"""
        tasks, capped = self._query(status)
        if tasks is None:
            return None
        undated = [t for t in tasks if not t.get("dueDate")]
        if capped:
            logger.info(
                f"   无日期补查触顶 {_FILTER_LIMIT} 条，无日期任务可能取不全")
        return undated

    def _todo_in_scope(self, todo):
        """设备侧待办是否在同步范围内

        没有 dueDate 的待办默认**不同步**（无法用时间窗界定范围）；
        `SYNC_UNDATED=true` 时才纳入。窗口整体关闭时退回旧行为，全部纳入。
        """
        if self.bounds is None:
            return True

        due_date = todo.get("dueDate")
        if not due_date:
            return self.include_undated
        try:
            day = datetime.strptime(str(due_date)[:10], "%Y-%m-%d")
        except ValueError:
            # 解析不了就不拦，宁可同步也不要静默丢
            return True

        start, end = self.bounds
        return start.date() <= day.date() <= end.date()

    @staticmethod
    def _is_syncable(task):
        kind = str(task.get("kind", "TEXT")).strip().upper()
        return kind in ("TEXT", "CHECKLIST")

    @staticmethod
    def _is_recurring(task):
        repeat_flag = task.get("repeatFlag")
        return bool(str(repeat_flag).strip()) if repeat_flag is not None else False

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def run(self):
        try:
            open_tasks = self._fetch_dida(0)
            if open_tasks is None:
                raise SyncAborted("获取DIDA365未完成任务失败")
            done_tasks = self._fetch_dida(2)
            if done_tasks is None:
                raise SyncAborted("获取DIDA365已完成任务失败（不降级为空列表）")
        except AuthError as e:
            raise SyncAborted(f"DIDA365 认证失败: {e}") from e

        dida_tasks = list(open_tasks) + list(done_tasks)
        self.state.remember_dida_tasks(dida_tasks)
        dida_map = {}
        for task in dida_tasks:
            dida_id = task.get("id")
            if dida_id:
                dida_map[dida_id] = task

        try:
            todos = self.zectrix_api.get_todos()
        except AuthError as e:
            raise SyncAborted(f"Zectrix 认证失败: {e}") from e
        if todos is None:
            raise SyncAborted("获取Zectrix待办列表失败")

        zectrix_by_marker = {}
        unmarked_todos = []
        linked_by_zectrix_id = self.state.zectrix_index()
        for todo in todos:
            dida_id = Mapper.extract_dida_id(todo.get("description") or "")
            if not dida_id:
                # 标记可能没回写成功（新建后写 description 失败），用 links 反查补上，
                # 否则这条待办会被当成「设备侧新建」再推一条到 DIDA
                dida_id = linked_by_zectrix_id.get(todo.get("id"))
            if dida_id:
                zectrix_by_marker[dida_id] = todo
            else:
                unmarked_todos.append(todo)

        logger.info("-" * 64)
        logger.info(f"① 检查 DIDA365 侧（→ Zectrix），DIDA365 共 {len(dida_map)} 条")
        skipped_kinds = {}
        for dida_id, task in dida_map.items():
            if not self._is_syncable(task):
                kind = str(task.get("kind") or "UNKNOWN").strip().upper()
                skipped_kinds[kind] = skipped_kinds.get(kind, 0) + 1
                self.stats.skipped += 1
                continue

            todo = zectrix_by_marker.get(dida_id)
            if todo:
                self._sync_pair(dida_id, task, todo)
                continue

            link = self.state.get_link(dida_id)
            if self.sync_deletions and link:
                # 这条 DIDA 任务有基线，但设备侧已经找不到对应待办：
                # 大概率是用户在设备上删了，按删除传播处理（而不是重建回设备）
                self._handle_zectrix_deletion(dida_id, task, link)
                continue

            if not self.config.sync_completed and task.get("status") == 2:
                self.stats.skipped += 1
            else:
                self._create_zectrix_todo(task)

        if skipped_kinds:
            logger.info(f"   跳过非任务类型：{self._describe_kinds(skipped_kinds)}")

        logger.info("-" * 64)
        logger.info(
            f"② 检查 Zectrix 侧（→ DIDA365），Zectrix 共 "
            f"{len(zectrix_by_marker) + len(unmarked_todos)} 条"
            f"（带标记 {len(zectrix_by_marker)}）")
        for dida_id, todo in zectrix_by_marker.items():
            if dida_id in dida_map:
                continue
            if todo.get("completed"):
                # 完成态的孤儿没有可联动的东西，静默跳过
                continue
            if not self._todo_in_scope(todo):
                # 待办不在同步范围内（日期超窗 / 无日期），属于「不管」的
                # 范围，不能算成待确认，否则每轮都会刷警告
                self.stats.out_of_scope += 1
                continue
            self._handle_missing_dida(todo, dida_id)

        for todo in unmarked_todos:
            if not self.config.sync_completed and todo.get("completed"):
                continue
            if not self._todo_in_scope(todo):
                self.stats.out_of_scope += 1
                continue
            self._create_dida_task(todo)

        return self.stats

    _KIND_NAMES = {"NOTE": "笔记", "TEXT": "任务", "CHECKLIST": "清单任务"}

    @classmethod
    def _describe_kinds(cls, counter):
        """把 {'NOTE': 2} 说成「笔记 2 条」，避免直接暴露接口枚举值"""
        return "、".join(
            f"{cls._KIND_NAMES.get(kind, kind)} {count} 条"
            for kind, count in counter.items())

    # ------------------------------------------------------------------
    # 删除传播
    # ------------------------------------------------------------------
    def _handle_zectrix_deletion(self, dida_id, task, link):
        """设备侧待办消失，而 DIDA 任务还在

        Zectrix 的列表是完整的（没有分页上限），所以"找不到"可以当作删除；
        但仍要判断 DIDA 侧有没有在这之后被改过 —— 改过就以改动方为准。
        """
        title = task.get("title")
        baseline = link.get("baseline") or {}

        if dida_snapshot(task) != baseline:
            self._warn(title, "设备侧已删除，但 DIDA365 有改动，以 DIDA365 为准重建")
            self.state.drop_link(dida_id)
            self._create_zectrix_todo(task)
            return

        project_id = (self.state.seen.get(dida_id)
                      or self.config.DIDA_PROJECT_ID)
        self._info(title, "设备侧已删除，同步删除 DIDA365")
        if self._write(
                f"删除 DIDA 任务 {dida_id}",
                lambda: self.dida_api.delete_task(project_id, dida_id)):
            self.state.drop_link(dida_id)
            self.stats.deleted_dida += 1
        else:
            self.stats.failed += 1

    def _handle_dida_deletion(self, todo, dida_id, link):
        """DIDA 任务确实被删了（已由按 id 查询确认），决定是否删设备侧"""
        title = todo.get("title")
        baseline = link.get("baseline") or {}

        if zectrix_snapshot(todo) != baseline:
            self._warn(title, "DIDA365 已删除，但设备侧有改动，以设备为准重建到滴答")
            self.state.drop_link(dida_id)
            self._create_dida_task(todo)
            return

        self._info(title, "DIDA365 已删除，同步删除设备侧待办")
        if self._write(
                f"删除 Zectrix 待办 {todo.get('id')}",
                lambda: self.zectrix_api.delete_todo(todo.get("id"))):
            self.state.drop_link(dida_id)
            self.stats.deleted_zectrix += 1
        else:
            self.stats.failed += 1

    # ------------------------------------------------------------------
    # 一对一合并
    # ------------------------------------------------------------------
    def _should_drop_repeating_cycle(self, task, zectrix):
        """重复任务的 Zectrix 旧周期该不该删

        开启 MAP_REPEAT_TO_ZECTRIX 后设备端会自己滚周期，再删就会产生重复任务。
        """
        if getattr(self.config, "map_repeat_to_zectrix", False):
            return False
        return zectrix["completed"] and self._is_recurring(task)

    def _drop_repeating_cycle(self, dida_id, todo, title):
        self._info(title, "删除 Zectrix 旧周期（重复任务已完成）")
        if self._write(
                f"删除 Zectrix 待办 {todo.get('id')}",
                lambda: self.zectrix_api.delete_todo(todo.get("id"))):
            self.state.drop_link(dida_id)
            self.stats.deleted_zectrix += 1
        else:
            self.stats.failed += 1

    def _bootstrap_pair(self, dida_id, todo, title, dida, zectrix):
        """首次见到某一对（还没有基线）时的对齐：以 DIDA365 为准，只单向拉取"""
        changed = False

        if dida != zectrix:
            self._info(title, "首次建基线，以 DIDA365 为准对齐")
            if not self._apply_to_zectrix(todo, dida, dida_id):
                self.stats.failed += 1
                return
            self.stats.updated_zectrix += 1
            changed = True

        # 完成态不在合并字段里，bootstrap 时同样要对齐，否则滴答已完成的任务
        # 在设备上会一直显示未完成。
        if dida["completed"] and not zectrix["completed"]:
            self._info(title, "完成联动：标记 Zectrix 完成")
            if not self._set_zectrix_completed(todo, True):
                self.stats.failed += 1
                return
            self.stats.completed_linked += 1
            changed = True

        # 反向（设备已完成、滴答未完成）留到下一轮由三路合并判定为「Zectrix 改动」
        # 再回写，避免升级瞬间产生一串非预期写入。
        self.state.set_link(dida_id, todo.get("id"), dida)
        if not changed:
            self.stats.skipped += 1

    def _sync_pair(self, dida_id, task, todo):
        title = task.get("title")
        dida = dida_snapshot(task)
        zectrix = zectrix_snapshot(todo)
        link = self.state.get_link(dida_id)

        # 重复任务：Zectrix 侧已完成时删除旧周期，等 DIDA 滚到下一周期后再重建。
        # 这一步不依赖基线，首次见到这一对时同样要执行，否则旧周期会一直留着。
        if self._should_drop_repeating_cycle(task, zectrix):
            self._drop_repeating_cycle(dida_id, todo, title)
            return

        if not link:
            # 首次见到这一对（升级或历史遗留 marker）：以 DIDA 为准建立基线，
            # 不做双向回推，避免升级瞬间把两边都改一遍。
            self._bootstrap_pair(dida_id, todo, title, dida, zectrix)
            return

        if dida == zectrix:
            # 两端已一致：刷新基线即可
            self.state.set_link(dida_id, todo.get("id"), dida)
            self.stats.skipped += 1
            return

        baseline = link.get("baseline") or {}
        to_zectrix, to_dida, conflicts = merge_snapshots(
            baseline, dida, zectrix, self.prefer)
        target_completed = merge_completed(
            baseline, dida, zectrix, self.prefer)

        if conflicts:
            self.stats.conflicts += len(conflicts)
            names = "、".join(self._FIELD_NAMES.get(f, f) for f in conflicts)
            self._warn(title, f"两端都改了{names}，已按 {self.prefer} 裁决")
            logger.info(f"   冲突明细：{self._describe_conflicts(conflicts, dida, zectrix)}")

            # 落败值同时写进两端正文：日志只保留 10 份，光靠日志留痕不够，
            # 用户事后还能在任务描述里看到当时被覆盖掉的是什么
            note = self._conflict_note(conflicts, dida, zectrix)
            winner = self._winning_value(
                "content", dida, zectrix, to_zectrix, to_dida)
            merged_content = self._append_note(winner, note)
            to_zectrix["content"] = merged_content
            to_dida["content"] = merged_content

        ok = True

        if to_zectrix:
            self._info(title, f"DIDA365 → Zectrix，更新{self._fields_text(to_zectrix)}")
            if self._apply_to_zectrix(todo, apply_changes(zectrix, to_zectrix),
                                      dida_id):
                self.stats.updated_zectrix += 1
            else:
                ok = False

        if to_dida:
            self._info(title, f"Zectrix → DIDA365，更新{self._fields_text(to_dida)}")
            if self._apply_to_dida(task, apply_changes(dida, to_dida)):
                self.stats.updated_dida += 1
            else:
                ok = False

        final_completed = target_completed
        if target_completed != zectrix["completed"]:
            self._info(
                title,
                f"完成联动：Zectrix {self._done_text(zectrix['completed'])} → {self._done_text(target_completed)}")
            if self._set_zectrix_completed(todo, target_completed):
                self.stats.completed_linked += 1
            else:
                ok = False

        if target_completed != dida["completed"]:
            if target_completed:
                self._info(title, "标记 DIDA365 完成")
                if self._complete_dida(task):
                    self.stats.completed_linked += 1
                else:
                    ok = False
            else:
                # DIDA 没有「取消完成」接口，只能保持现状并告警
                self._warn(title, "DIDA365 无取消完成接口，需在滴答手动取消")
                final_completed = dida["completed"]

        if not ok:
            self.stats.failed += 1
            return

        final = apply_changes(dida, to_dida)
        final = apply_changes(final, to_zectrix)
        final["completed"] = final_completed
        self.state.set_link(dida_id, todo.get("id"), final)

    # ------------------------------------------------------------------
    # 写入实现
    # ------------------------------------------------------------------
    def _apply_to_zectrix(self, todo, target, dida_id):
        payload = {
            "title": target.get("title", ""),
            "description": build_description(target.get("content"), dida_id),
            "priority": target.get("priority", 0),
        }
        due = target.get("due")
        if due:
            payload["dueDate"], payload["dueTime"] = due[0], due[1]
        else:
            payload["dueDate"] = None
            payload["dueTime"] = None

        return self._write(
            f"更新 Zectrix 待办 {todo.get('id')}",
            lambda: self.zectrix_api.update_todo(todo.get("id"), payload))

    def _apply_to_dida(self, task, target):
        payload = {
            "id": task.get("id"),
            "projectId": task.get("projectId") or self.config.DIDA_PROJECT_ID,
            "title": target.get("title", ""),
            "content": target.get("content", ""),
            "priority": Mapper.reverse_map_priority(target.get("priority", 0)),
        }
        due = target.get("due")
        if due:
            payload.update(Mapper.due_to_dida_fields(due[0], due[1]))
        else:
            payload.update(
                {"dueDate": None, "startDate": None, "isAllDay": False})

        return self._write(
            f"更新 DIDA 任务 {task.get('id')}",
            lambda: self.dida_api.update_task(task.get("id"), payload))

    def _set_zectrix_completed(self, todo, target):
        if bool(todo.get("completed")) == target:
            return True
        return self._write(
            f"切换 Zectrix 完成态 {todo.get('id')}",
            lambda: self.zectrix_api.complete_todo(todo.get("id")))

    def _complete_dida(self, task):
        project_id = task.get("projectId") or self.config.DIDA_PROJECT_ID
        return self._write(
            f"完成 DIDA 任务 {task.get('id')}",
            lambda: self.dida_api.complete_task(project_id, task.get("id")))

    # ------------------------------------------------------------------
    # 新建
    # ------------------------------------------------------------------
    def _create_zectrix_todo(self, task):
        snapshot = dida_snapshot(task)
        title = task.get("title")
        dida_id = task.get("id")

        payload = {
            "title": snapshot["title"],
            "description": build_description(snapshot["content"], dida_id),
            "priority": snapshot["priority"],
        }
        due = snapshot["due"]
        if due:
            payload["dueDate"], payload["dueTime"] = due[0], due[1]

        self._info(title, "新建到 Zectrix")
        if self.dry_run:
            self.stats.planned += 1
            logger.info("[DRY-RUN] 跳过写入：新建 Zectrix 待办")
            return

        created = self.zectrix_api.create_todo(payload)
        if created is None:
            self.stats.failed += 1
            self._warn(title, "新建 Zectrix 未成功")
            return
        self.stats.created_zectrix += 1

        created_id = self._extract_id(created)
        if not created_id:
            self.stats.failed += 1
            self._warn(title, "已新建但未返回任务 ID，无法建立关联（下轮可能重复创建）")
            return

        # Zectrix 创建接口不接受 status，已完成任务要补一次 toggle
        baseline = snapshot
        if snapshot["completed"]:
            if self._set_zectrix_completed({"id": created_id,
                                            "completed": False}, True):
                self.stats.completed_linked += 1
            else:
                self.stats.failed += 1
                # toggle 没成功：基线按设备实际状态（未完成）记，下一轮会再补一次；
                # 若基线谎称已完成，后续合并会反过来把滴答侧判成「被取消完成」
                baseline = dict(snapshot, completed=False)

        self.state.set_link(dida_id, created_id, baseline)

    def _create_dida_task(self, todo):
        snapshot = zectrix_snapshot(todo)
        title = todo.get("title")

        payload = {
            "title": snapshot["title"],
            "content": snapshot["content"],
            "priority": Mapper.reverse_map_priority(snapshot["priority"]),
            "projectId": self.config.DIDA_PROJECT_ID,
        }
        due = snapshot["due"]
        if due:
            payload.update(Mapper.due_to_dida_fields(due[0], due[1]))

        repeat_flag = Mapper.zectrix_repeat_to_dida(todo)
        if repeat_flag:
            payload["repeatFlag"] = repeat_flag

        self._info(title, "新建到 DIDA365")
        if self.dry_run:
            self.stats.planned += 1
            logger.info("[DRY-RUN] 跳过写入：新建 DIDA 任务")
            return

        created = self.dida_api.create_task(payload)
        if created is None:
            self.stats.failed += 1
            self._warn(title, "新建 DIDA365 未成功")
            return
        self.stats.created_dida += 1

        created_id = self._extract_id(created)
        if not created_id:
            self.stats.failed += 1
            self._warn(title, "已新建但未返回任务 ID，无法建立关联（下轮可能重复创建）")
            return

        # 先记关联再回写标记：回写失败时 links 仍记得这条对应关系，
        # 下一轮能认回来，不会在 DIDA 侧再建一条重复任务。
        self.state.set_link(created_id, todo.get("id"), snapshot)

        # 回写关联标记
        description = build_description(snapshot["content"], created_id)
        if not self._write(
                f"回写 Zectrix 关联标记 {todo.get('id')}",
                lambda: self.zectrix_api.update_todo(
                    todo.get("id"), {"description": description})):
            self.stats.failed += 1
            self._warn(title, "回写 DIDA ID 到 Zectrix 未成功（已靠 links 记住关联）")
        else:
            self.stats.updated_zectrix += 1

        # 新建的 DIDA 任务状态为未完成；若 Zectrix 侧已完成则补一次完成
        if snapshot["completed"]:
            if self._complete_dida({"id": created_id,
                                    "projectId": payload["projectId"]}):
                self.stats.completed_linked += 1
            else:
                self.stats.failed += 1
                # 同上：基线按 DIDA 实际状态（未完成）记，下一轮会重新判定并再补一次
                self.state.set_link(created_id, todo.get("id"),
                                    dict(snapshot, completed=False))

    # ------------------------------------------------------------------
    # 孤儿任务
    # ------------------------------------------------------------------
    @staticmethod
    def _due_of(todo, link):
        """取任务的日期：优先设备侧，退化到基线快照（用于确认删除时界定窗口）"""
        due = todo.get("dueDate")
        if due:
            return due
        baseline = (link or {}).get("baseline") or {}
        due = baseline.get("due")
        if isinstance(due, (list, tuple)) and due:
            return due[0]
        return None

    def _handle_missing_dida(self, todo, dida_id):
        title = todo.get("title")

        # 开了删除传播才去确认「是不是真被删了」：filter 有 200 条上限，
        # 单看「本轮没返回」不足以下结论，误判会直接删掉用户的待办。
        link = self.state.get_link(dida_id)
        if self.sync_deletions and link:
            project_id = (self.state.seen.get(dida_id)
                          or self.config.DIDA_PROJECT_ID)
            exists = self.dida_api.task_exists(
                project_id, dida_id, self._due_of(todo, link))
            if exists is False:
                # 已确认删除并处理完，不算「待确认」
                self._handle_dida_deletion(todo, dida_id, link)
                return
            if exists is None:
                self.stats.orphan += 1
                self._warn(title, "无法确认 DIDA 任务是否已删除（缺少日期或查询失败），保持原状")
                return

        self.stats.orphan += 1

        if self.state.has_seen(dida_id):
            self._info(
                title, "DIDA 任务本轮未返回（可能超出 200 条上限或已归档），保持原状")
            return

        if not getattr(self.config, "auto_complete_missing", False):
            self._warn(
                title,
                f"DIDA 任务 {dida_id} 未找到（AUTO_COMPLETE_MISSING=false），跳过")
            return

        max_auto = getattr(self.config, "max_auto_complete", 3)
        if self._orphan_completed >= max_auto:
            self._warn(title, f"已达单轮自动完成上限 {max_auto}，跳过")
            return

        if self._set_zectrix_completed(todo, True):
            todo["completed"] = True
            self._orphan_completed += 1
            self.stats.completed_linked += 1
            self._info(title, "DIDA 任务不存在，已标记 Zectrix 完成")
        else:
            self.stats.failed += 1

    # ------------------------------------------------------------------
    @staticmethod
    def _extract_id(result):
        if isinstance(result, dict):
            if result.get("id"):
                return result.get("id")
            data = result.get("data")
            if isinstance(data, dict) and data.get("id"):
                return data.get("id")
        return None
