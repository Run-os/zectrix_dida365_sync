import json
import logging
import os
import time
from datetime import datetime, timezone

from .error_handler import AuthError
from .errors import SyncAborted
from .logfmt import display_width, fit_display_width, format_task_log
from .mapper import Mapper
from .state import SyncState
from .stats import SyncStats

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_SYNC_STATE_FILE = os.path.join(_PROJECT_ROOT, "data", "sync_state.json")


class SyncManager:
    _SYNCABLE_DIDA_KINDS = {"TEXT", "CHECKLIST"}
    _TASK_NAME_WIDTH = 40

    def __init__(self, dida_api, zectrix_api, config):
        self.dida_api = dida_api
        self.zectrix_api = zectrix_api
        self.config = config
        self.stats = SyncStats()
        self._orphan_completed = 0

        self.state = SyncState(_SYNC_STATE_FILE)
        self.last_sync_completion_time = self.state.last_sync_completion_time
        self.seen_dida_ids = self.state.seen

    # ------------------------------------------------------------------
    # 状态文件
    # ------------------------------------------------------------------
    def _save_state(self):
        """落盘状态：同步完成时间 + 已见过的 DIDA 任务 ID + 关联基线"""
        self.state.save()

    def _remember_dida_ids(self, dida_tasks):
        """记录本轮见到的 DIDA 任务 ID"""
        self.state.remember_dida_tasks(dida_tasks)

    # ------------------------------------------------------------------
    # 通用工具
    # ------------------------------------------------------------------
    @staticmethod
    def _extract_created_task_id(result):
        """从创建接口返回中提取任务ID"""
        if not isinstance(result, dict):
            return None

        if result.get("id"):
            return result.get("id")

        data = result.get("data")
        if isinstance(data, dict):
            if data.get("id"):
                return data.get("id")
            nested_id = SyncManager._extract_created_task_id(data)
            if nested_id:
                return nested_id

        return None

    @staticmethod
    def _build_zectrix_description(description, dida_id):
        """把DIDA任务ID写回Zectrix描述"""
        clean_description = Mapper.remove_dida_id(description).strip()
        marker = f"[DIDA365:{dida_id}]"
        if clean_description:
            return f"{clean_description} {marker}"
        return marker

    @classmethod
    def _format_task_log(cls, task_name, status_msg):
        """统一任务日志格式：任务名按显示宽度左对齐，状态字段独立"""
        return format_task_log(task_name, status_msg)

    @staticmethod
    def _display_width(text):
        """按终端显示宽度计算文本长度：中文等宽字符=2，英文等窄字符=1。"""
        return display_width(text)

    @classmethod
    def _fit_display_width(cls, text, target_width):
        """将任务名裁剪并补空格到指定显示宽度，保证状态列垂直对齐。"""
        return fit_display_width(text, target_width)

    def _log_task_info(self, task_name, status_msg):
        logger.info(self._format_task_log(task_name, status_msg))

    def _log_task_warning(self, task_name, status_msg):
        logger.warning(self._format_task_log(task_name, status_msg))

    # ------------------------------------------------------------------
    # 字段判定
    # ------------------------------------------------------------------
    @staticmethod
    def _is_syncable_dida_kind(dida_task):
        """仅同步 TEXT 和 CHECKLIST，跳过 NOTE 等其他类型"""
        kind = str(dida_task.get("kind", "TEXT")).strip().upper()
        return kind in SyncManager._SYNCABLE_DIDA_KINDS

    @staticmethod
    def _is_recurring_dida_task(dida_task):
        """repeatFlag 非空则视为重复任务"""
        repeat_flag = dida_task.get("repeatFlag")
        return bool(str(repeat_flag).strip()) if repeat_flag is not None else False

    @staticmethod
    def _normalize_text(value):
        """统一文本比较口径：空值转空字符串并去首尾空白"""
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _normalize_due_fingerprint(due_date, due_time):
        """统一截止时间比较口径：日期+时间二元组"""
        return (
            SyncManager._normalize_text(due_date),
            SyncManager._normalize_text(due_time)
        )

    @staticmethod
    def _build_dida_sync_fingerprint(dida_task):
        """构建 DIDA 侧统一字段指纹（title/content/dueDate/status）"""
        mapped = Mapper.dida_to_zectrix(dida_task)
        return {
            "title": SyncManager._normalize_text(dida_task.get("title")),
            "content": SyncManager._normalize_text(dida_task.get("content")),
            # 统一使用映射后的本地日期/时间表达，避免时区格式差异导致误判。
            "due": SyncManager._normalize_due_fingerprint(
                mapped.get("dueDate"), mapped.get("dueTime")
            ),
            "status": 2 if dida_task.get("status", 0) == 2 else 0,
        }

    @staticmethod
    def _build_zectrix_sync_fingerprint(zectrix_todo):
        """构建 Zectrix 侧统一字段指纹（title/content/dueDate/status）"""
        return {
            "title": SyncManager._normalize_text(zectrix_todo.get("title")),
            "content": SyncManager._normalize_text(
                Mapper.remove_dida_id(zectrix_todo.get("description", ""))
            ),
            "due": SyncManager._normalize_due_fingerprint(
                zectrix_todo.get("dueDate"), zectrix_todo.get("dueTime")
            ),
            "status": 2 if bool(zectrix_todo.get("completed", False)) else 0,
        }

    @staticmethod
    def _is_fingerprint_unchanged(dida_task, zectrix_todo):
        """判断双端核心字段是否一致：title/content/dueDate/status"""
        dida_fp = SyncManager._build_dida_sync_fingerprint(dida_task)
        zectrix_fp = SyncManager._build_zectrix_sync_fingerprint(zectrix_todo)
        return dida_fp == zectrix_fp

    def should_update_from_dida(self, dida_modified_time, zectrix_update_date):
        """判断是否应该从DIDA更新到Zectrix

        用浮点秒比较，避免毫秒被 int() 截断；两侧时间相同时也判 DIDA 胜，
        否则一旦两端时间戳落在同一秒，两个方向都会返回 False 而永久不同步。
        """
        try:
            if not dida_modified_time or not zectrix_update_date:
                return True
            dt = datetime.fromisoformat(
                dida_modified_time.replace("Z", "+00:00"))
            return dt.timestamp() >= float(zectrix_update_date)
        except Exception:
            # 解析失败时默认更新
            return True

    def should_update_from_zectrix(self, zectrix_update_date, dida_modified_time):
        """判断是否应该从Zectrix更新到DIDA（时间相同时让 DIDA 胜）"""
        try:
            if not zectrix_update_date or not dida_modified_time:
                return True
            dt = datetime.fromisoformat(
                dida_modified_time.replace("Z", "+00:00"))
            return float(zectrix_update_date) > dt.timestamp()
        except Exception:
            return True

    # ------------------------------------------------------------------
    # 数据拉取
    # ------------------------------------------------------------------
    def _fetch_dida_tasks(self, status):
        """按状态拉取 DIDA 任务；失败返回 None（由调用方中止本轮）"""
        project_ids = getattr(self.config, "dida_project_ids", []) or []
        if not project_ids:
            return self.dida_api.get_tasks(status=status)

        merged = {}
        for project_id in project_ids:
            part = self.dida_api.get_tasks(
                status=status, project_ids=[project_id])
            if part is None:
                return None
            for task in part:
                dida_id = task.get("id")
                if dida_id:
                    merged[dida_id] = task
        return list(merged.values())

    # ------------------------------------------------------------------
    # 完成态联动
    # ------------------------------------------------------------------
    def _handle_missing_dida_task(self, zectrix_todo, dida_id):
        """Zectrix 带标记但本轮没拿到对应 DIDA 任务时的处理

        filter 接口最多返回 200 条，任务"找不到"不等于"被删除"，
        所以默认只记录、不改状态，避免误标完成。
        """
        title = zectrix_todo.get("title")
        zectrix_todo_id = zectrix_todo.get("id")

        # 已经是完成态的任务没有可联动的东西，静默跳过，避免每轮刷警告
        if zectrix_todo.get("completed"):
            return

        self.stats.orphan += 1

        if dida_id in self.seen_dida_ids:
            self._log_task_info(
                title,
                "DIDA 任务本轮未返回（可能超出 200 条上限或已归档），保持原状")
            return

        if not getattr(self.config, "auto_complete_missing", False):
            self._log_task_warning(
                title,
                f"DIDA 任务 {dida_id} 未找到（AUTO_COMPLETE_MISSING=false），跳过")
            return

        if zectrix_todo.get("completed") or not zectrix_todo_id:
            return

        max_auto = getattr(self.config, "max_auto_complete", 3)
        if self._orphan_completed >= max_auto:
            self._log_task_warning(
                title,
                f"已达单轮自动完成上限 {max_auto}，DIDA 任务 {dida_id} 仍未找到")
            return

        logger.info(
            f"完成联动：DIDA365 任务不存在 → 标记 Zectrix 完成，任务 {zectrix_todo_id}")
        if self.zectrix_api.complete_todo(zectrix_todo_id):
            zectrix_todo["completed"] = True
            self._orphan_completed += 1
            self.stats.completed_linked += 1
        else:
            self.stats.failed += 1

    def _sync_completion_state(self, dida_task_map, zectrix_todos):
        """先处理完成态，避免后续常规更新把状态拉回"""
        deleted_repeating_ids = set()

        for zectrix_todo in zectrix_todos:
            description = zectrix_todo.get("description", "")
            dida_id = Mapper.extract_dida_id(description)
            if not dida_id:
                continue

            zectrix_todo_id = zectrix_todo.get("id")
            zectrix_completed = bool(zectrix_todo.get("completed", False))

            if dida_id not in dida_task_map:
                self._handle_missing_dida_task(zectrix_todo, dida_id)
                continue

            dida_task = dida_task_map[dida_id]
            if not self._is_syncable_dida_kind(dida_task):
                continue

            dida_status = dida_task.get("status", 0)
            is_recurring = self._is_recurring_dida_task(dida_task)

            # 规则3：Zectrix 已完成且该任务为重复任务时，仅删除 Zectrix 任务。
            # 若开启了重复规则映射（设备端自己滚周期），则不能再删，否则会重复。
            if (zectrix_completed and is_recurring and zectrix_todo_id
                    and not getattr(self.config, "map_repeat_to_zectrix", False)):
                self._log_task_info(
                    dida_task.get("title"),
                    f"重复任务且Zectrix已完成，删除Zectrix旧周期任务，任务ID：{zectrix_todo_id}"
                )
                if self.zectrix_api.delete_todo(zectrix_todo_id):
                    deleted_repeating_ids.add(zectrix_todo_id)
                    self.stats.deleted_zectrix += 1
                else:
                    self.stats.failed += 1
                    self._log_task_warning(
                        dida_task.get("title"),
                        f"❌ 删除Zectrix旧周期任务失败，任务ID：{zectrix_todo_id}"
                    )
                continue

            # 规则2：DIDA 已完成时，联动完成 Zectrix 任务。
            if dida_status == 2 and not zectrix_completed and zectrix_todo_id:
                self._log_task_info(
                    dida_task.get("title"),
                    f"DIDA已完成，联动完成Zectrix任务，任务ID：{zectrix_todo_id}"
                )
                if self.zectrix_api.complete_todo(zectrix_todo_id):
                    zectrix_todo["completed"] = True
                    self.stats.completed_linked += 1
                else:
                    self.stats.failed += 1
                    self._log_task_warning(
                        dida_task.get("title"),
                        f"❌ DIDA已完成联动Zectrix失败，任务ID：{zectrix_todo_id}"
                    )
                continue

            if zectrix_completed and dida_status != 2:
                project_id = dida_task.get(
                    "projectId") or self.config.DIDA_PROJECT_ID
                task_title = dida_task.get("title", "")
                logger.info(
                    f"完成联动：Zectrix 已完成 → 标记 DIDA365 完成，"
                    f"任务 {dida_id}，标题：{task_title}")
                result = self.dida_api.complete_task(project_id, dida_id)
                if result is None:
                    self.stats.failed += 1
                    logger.warning(
                        f"失败：完成联动未成功，DIDA365 任务 {dida_id}")
                else:
                    dida_task["status"] = 2
                    self.stats.completed_linked += 1

        return deleted_repeating_ids

    # ------------------------------------------------------------------
    # DIDA365 -> Zectrix
    # ------------------------------------------------------------------
    def _sync_dida_to_zectrix(self, syncable_dida_tasks, zectrix_todo_map):
        for dida_task in syncable_dida_tasks:
            # 跳过已完成任务（如果配置了不同步已完成任务）
            if not self.config.sync_completed and dida_task.get("status") == 2:
                continue

            dida_id = dida_task.get("id")
            dida_modified_time = dida_task.get("modifiedTime")
            title = dida_task.get("title")
            zectrix_todo_data = Mapper.dida_to_zectrix(
                dida_task,
                include_repeat=getattr(
                    self.config, "map_repeat_to_zectrix", False))
            new_completed = bool(zectrix_todo_data.get("completed"))

            if dida_id in zectrix_todo_map:
                existing_todo = zectrix_todo_map[dida_id]

                if self._is_fingerprint_unchanged(dida_task, existing_todo):
                    self._log_task_info(title, "核心字段未变化，跳过")
                    self.stats.skipped += 1
                    continue

                zectrix_update_date = existing_todo.get("updateDate")
                existing_completed = bool(existing_todo.get("completed"))

                if not self.should_update_from_dida(
                        dida_modified_time, zectrix_update_date):
                    self.stats.skipped += 1
                    continue

                self._log_task_info(title, "DIDA365 → Zectrix")
                result = self.zectrix_api.update_todo(
                    existing_todo.get("id"), zectrix_todo_data)
                if result is None:
                    self.stats.failed += 1
                    self._log_task_warning(title, "更新 Zectrix 未成功")
                    continue
                self.stats.updated_zectrix += 1

                if existing_completed != new_completed:
                    self._log_task_info(
                        title, f"状态切换：{existing_completed} → {new_completed}")
                    if self.zectrix_api.complete_todo(existing_todo.get("id")):
                        self.stats.completed_linked += 1
                    else:
                        self.stats.failed += 1
                        self._log_task_warning(title, "切换完成态未成功")
                continue

            # 创建新待办
            self._log_task_info(title, "新建到 Zectrix")
            created = self.zectrix_api.create_todo(zectrix_todo_data)
            if created is None:
                self.stats.failed += 1
                self._log_task_warning(title, "新建 Zectrix 未成功")
                continue
            self.stats.created_zectrix += 1

            # Zectrix 创建接口不接受 status，新建出来一律未完成；
            # 若目标态是已完成，补一次 toggle（新建必为未完成，翻一次即可）。
            created_id = self._extract_created_task_id(created)
            if new_completed and created_id:
                if self.zectrix_api.complete_todo(created_id):
                    if isinstance(created, dict):
                        created["completed"] = True
                        created["description"] = zectrix_todo_data.get(
                            "description")
                    self.stats.completed_linked += 1
                else:
                    self.stats.failed += 1
                    self._log_task_warning(title, "新建成功但标记完成未成功")

            if created_id:
                zectrix_todo_map[dida_id] = created

    # ------------------------------------------------------------------
    # Zectrix -> DIDA365
    # ------------------------------------------------------------------
    def _sync_zectrix_to_dida(self, zectrix_todos, dida_task_map,
                              deleted_repeating_ids):
        for zectrix_todo in zectrix_todos:
            if zectrix_todo.get("id") in deleted_repeating_ids:
                continue

            if not self.config.sync_completed and zectrix_todo.get("completed"):
                continue

            title = zectrix_todo.get("title")
            zectrix_update_date = zectrix_todo.get("updateDate")
            dida_task_data = Mapper.zectrix_to_dida(zectrix_todo)
            dida_id = dida_task_data.get("id")

            # 有 DIDA 标记就必须走更新，绝不能落到新建分支：
            # 标记存在但本轮没拿到任务，多半是超出 200 条上限，重建会产生重复任务。
            if dida_id and dida_id not in dida_task_map:
                # 该任务已在完成态联动阶段计入 orphan，这里只负责拦下新建
                self._log_task_warning(
                    title,
                    f"关联的 DIDA 任务 {dida_id} 本轮未返回，跳过（不新建，避免重复）")
                continue

            if dida_id:
                original_task = dida_task_map[dida_id]

                if not self._is_syncable_dida_kind(original_task):
                    self._log_task_info(
                        title,
                        f"kind={original_task.get('kind')}，跳过 NOTE 等非同步类型"
                    )
                    self.stats.skipped += 1
                    continue

                if self._is_fingerprint_unchanged(original_task, zectrix_todo):
                    self._log_task_info(title, "核心字段未变化，跳过")
                    self.stats.skipped += 1
                    continue

                dida_modified_time = original_task.get("modifiedTime")

                # 更新时间不超过上次同步完成时间，说明是上轮同步写回而非用户修改
                if (
                    self.last_sync_completion_time
                    and zectrix_update_date
                    and zectrix_update_date <= self.last_sync_completion_time
                ):
                    self._log_task_info(
                        title,
                        "⌛️ Zectrix更新时间未超过上次同步完成时间，跳过反向更新"
                    )
                    self.stats.skipped += 1
                    continue

                if not self.should_update_from_zectrix(
                        zectrix_update_date, dida_modified_time):
                    self._log_task_info(title, "DIDA365 较新，跳过")
                    self.stats.skipped += 1
                    continue

                self._log_task_info(title, "Zectrix → DIDA365")
                dida_task_data.setdefault("id", dida_id)
                dida_task_data.setdefault(
                    "projectId", original_task.get("projectId"))
                dida_task_data.setdefault("title", title)

                # 用户在 Zectrix 清空了日期：必须显式传 null，
                # 否则部分更新会保留 DIDA 侧原有的截止时间。
                if ("dueDate" not in dida_task_data
                        and original_task.get("dueDate")):
                    dida_task_data["dueDate"] = None
                    dida_task_data["startDate"] = None
                    dida_task_data["isAllDay"] = False
                    self._log_task_info(title, "清空 DIDA365 截止时间")

                if self.dida_api.update_task(dida_id, dida_task_data) is None:
                    self.stats.failed += 1
                    self._log_task_warning(title, "更新 DIDA365 未成功")
                else:
                    self.stats.updated_dida += 1
                continue

            # 无标记：Zectrix 侧新建任务，推到 DIDA
            self._log_task_info(title, "新建到 DIDA365")
            dida_task_data.pop("id", None)
            dida_task_data["projectId"] = self.config.DIDA_PROJECT_ID

            # Zectrix 的重复规则只能在这里一次性带过去（创建后改不了）
            repeat_flag = Mapper.zectrix_repeat_to_dida(zectrix_todo)
            if repeat_flag:
                dida_task_data["repeatFlag"] = repeat_flag

            result = self.dida_api.create_task(dida_task_data)
            if result is None:
                self.stats.failed += 1
                self._log_task_warning(title, "新建 DIDA365 未成功")
                continue
            self.stats.created_dida += 1

            created_dida_id = self._extract_created_task_id(result)
            zectrix_todo_id = zectrix_todo.get("id")
            if not (created_dida_id and zectrix_todo_id):
                continue

            updated_description = self._build_zectrix_description(
                zectrix_todo.get("description", ""), created_dida_id)
            if updated_description == zectrix_todo.get("description", ""):
                continue

            if self.zectrix_api.update_todo(
                    zectrix_todo_id, {"description": updated_description}) is None:
                self.stats.failed += 1
                self._log_task_warning(title, "回写 DIDA ID 到 Zectrix 未成功")
            else:
                zectrix_todo["description"] = updated_description

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    def bidirectional_sync(self):
        """双向同步，避免循环更新"""
        try:
            dida_open_tasks = self._fetch_dida_tasks(0)
            if dida_open_tasks is None:
                raise SyncAborted("获取DIDA365未完成任务失败")

            # 已完成任务拉取失败必须中止：若降级为空列表，
            # 所有带标记的 Zectrix 任务都会被判成「DIDA 已不存在」而误标完成。
            dida_completed_tasks = self._fetch_dida_tasks(2)
            if dida_completed_tasks is None:
                raise SyncAborted("获取DIDA365已完成任务失败（不降级为空列表）")
        except AuthError as e:
            raise SyncAborted(f"DIDA365 认证失败: {e}") from e

        dida_tasks = list(dida_open_tasks) + list(dida_completed_tasks)
        self._remember_dida_ids(dida_tasks)

        dida_task_map = {}
        syncable_dida_tasks = []
        for task in dida_tasks:
            dida_id = task.get("id")
            if dida_id:
                dida_task_map[dida_id] = task
            if self._is_syncable_dida_kind(task):
                syncable_dida_tasks.append(task)

        try:
            zectrix_todos = self.zectrix_api.get_todos()
        except AuthError as e:
            raise SyncAborted(f"Zectrix 认证失败: {e}") from e
        if zectrix_todos is None:
            raise SyncAborted("获取Zectrix待办列表失败")

        zectrix_todo_map = {}
        for todo in zectrix_todos:
            dida_id = Mapper.extract_dida_id(todo.get("description", ""))
            if dida_id:
                zectrix_todo_map[dida_id] = todo

        deleted_repeating_ids = self._sync_completion_state(
            dida_task_map, zectrix_todos)

        logger.info("-" * 64)
        logger.info(f"① 检查 DIDA365 侧（→ Zectrix），DIDA365 共 {len(syncable_dida_tasks)} 条")
        self._sync_dida_to_zectrix(syncable_dida_tasks, zectrix_todo_map)

        logger.info("-" * 64)
        logger.info(f"② 检查 Zectrix 侧（→ DIDA365），Zectrix 共 {len(zectrix_todos)} 条")
        self._sync_zectrix_to_dida(
            zectrix_todos, dida_task_map, deleted_repeating_ids)

    def sync(self):
        """执行一次同步；返回 True 表示本轮完整成功"""
        engine = str(getattr(self.config, "sync_engine", "v1")).lower()
        if engine == "v2":
            return self._sync_with_v2()

        started = time.monotonic()
        self._log_run_header("v1 时间戳竞争引擎")

        try:
            self.bidirectional_sync()
        except SyncAborted as e:
            self._log_aborted(e, started)
            return False
        except AuthError as e:
            self._log_aborted(f"认证失败：{e}", started)
            return False
        except Exception as e:
            logger.error(f"❌ 同步失败：{str(e)}")
            logger.info(f"📊 本轮结果：{self.stats.as_summary()}"
                        f"（耗时 {time.monotonic() - started:.1f}s）")
            raise

        logger.info(f"📊 本轮结果：{self.stats.as_summary()}"
                    f"（耗时 {time.monotonic() - started:.1f}s）")

        if self.stats.failed:
            logger.warning(
                f"⚠️ 本轮有 {self.stats.failed} 处写入失败，"
                f"未推进同步屏障，下一轮会重试")
            return False

        self._save_state()
        logger.info("✅ 同步完成")
        return True

    # ------------------------------------------------------------------
    # v2 引擎（基线三路合并）
    # ------------------------------------------------------------------
    def _sync_with_v2(self):
        from .syncer_v2 import SyncV2

        service = SyncV2(self.dida_api, self.zectrix_api, self.config,
                         self.state)
        self.stats = service.stats

        started = time.monotonic()
        self._log_run_header("v2 三路合并引擎")

        try:
            service.run()
        except SyncAborted as e:
            self._log_aborted(e, started)
            return False
        except AuthError as e:
            self._log_aborted(f"认证失败：{e}", started)
            return False
        except Exception as e:
            logger.error(f"❌ 同步失败：{str(e)}")
            logger.info(f"📊 本轮结果：{service.stats.as_summary()}"
                        f"（耗时 {time.monotonic() - started:.1f}s）")
            raise

        elapsed = time.monotonic() - started
        logger.info(f"📊 本轮结果：{service.stats.as_summary()}"
                    f"（耗时 {elapsed:.1f}s）")

        if service.stats.failed:
            logger.warning(
                f"⚠️ 本轮有 {service.stats.failed} 处写入失败，"
                f"未推进同步屏障，下一轮会重试")
            return False

        if service.dry_run:
            logger.info("🧪 DRY-RUN 结束：未写入远端数据，也未更新状态文件")
            return True

        self._save_state()
        logger.info("✅ 同步完成")
        return True

    # ------------------------------------------------------------------
    # 运行上下文日志
    # ------------------------------------------------------------------
    def _log_run_header(self, engine_name):
        """每轮开头的固定抬头：引擎 + 本次生效的配置，便于事后对账"""
        logger.info(f"🔄 同步任务开始（{engine_name}）")
        logger.info(f"   {self._describe_run_context()}")

    def _describe_run_context(self):
        project_ids = getattr(self.config, "dida_project_ids", None) or []
        scope = f"{len(project_ids)} 个清单" if project_ids else "全部清单"
        completed = ("同步" if getattr(self.config, "sync_completed", False)
                     else "不同步")

        engine = str(getattr(self.config, "sync_engine", "v1")).strip().lower()
        want_dry_run = bool(getattr(self.config, "dry_run", False))
        # DRY_RUN 只有 v2 实现；v1 下若照抄「只读」会误导，必须如实告警
        if want_dry_run and engine != "v2":
            logger.warning("⚠️ DRY_RUN 仅在 v2 引擎生效，v1 下本轮仍会真实写入")
        mode = "DRY-RUN（只读）" if (want_dry_run and engine == "v2") else "真写"
        return f"范围：{scope} · 已完成任务：{completed} · 模式：{mode}"

    def _log_aborted(self, reason, started):
        logger.error(f"⛔ 本轮已中止，未推进同步屏障：{reason}")
        logger.info(f"📊 本轮结果：{self.stats.as_summary()}"
                    f"（耗时 {time.monotonic() - started:.1f}s）")

