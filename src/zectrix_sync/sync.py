"""同步入口

v1（时间戳竞争引擎）已移除，现在只保留 v2 基线三路合并引擎。
`SyncManager` 作为对外薄封装，负责：状态文件、运行抬头、统计汇总、失败退出码；
具体的双向合并逻辑全部在 `syncer_v2.SyncV2`。
"""

import logging
import os
import time

from .errors import AuthError, SyncAborted
from .logfmt import format_task_log
from .state import SyncState
from .stats import SyncStats

logger = logging.getLogger(__name__)

_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_SYNC_STATE_FILE = os.path.join(_PROJECT_ROOT, "data", "sync_state.json")


class SyncManager:
    """对外同步入口：构造 → sync() 执行一轮"""

    ENGINE_NAME = "v2 三路合并引擎"

    def __init__(self, dida_api, zectrix_api, config):
        self.dida_api = dida_api
        self.zectrix_api = zectrix_api
        self.config = config
        self.stats = SyncStats()

        self.state = SyncState(_SYNC_STATE_FILE)
        self.last_sync_completion_time = self.state.last_sync_completion_time

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    @classmethod
    def _format_task_log(cls, task_name, status_msg):
        return format_task_log(task_name, status_msg)

    def _log_run_header(self):
        """每轮开头的固定抬头：引擎 + 本次生效的配置，便于事后对账"""
        logger.info(f"🔄 同步任务开始（{self.ENGINE_NAME}）")
        logger.info(f"   {self._describe_run_context()}")

    def _describe_run_context(self):
        project_ids = getattr(self.config, "dida_project_ids", None) or []
        scope = f"{len(project_ids)} 个清单" if project_ids else "全部清单"
        completed = ("同步" if getattr(self.config, "sync_completed", False)
                     else "不同步")
        mode = "DRY-RUN（只读）" if getattr(self.config, "dry_run", False) else "真写"
        return (f"范围：{scope} · 时间窗：{self._describe_window()}"
                f" · 已完成任务：{completed} · 模式：{mode}")

    def _describe_window(self):
        """把时间窗说成「2025-11-30 ~ 2027-12-01」，未设置则说明不限"""
        from .syncer_v2 import compute_window

        bounds = compute_window(
            getattr(self.config, "sync_window_back_days", 0),
            getattr(self.config, "sync_window_forward_days", 0))
        if bounds is None:
            return "不限"
        start, end = bounds
        return f"{start:%Y-%m-%d} ~ {end:%Y-%m-%d}"

    def _log_aborted(self, reason, started):
        logger.error(f"⛔ 本轮已中止，未推进同步屏障：{reason}")
        logger.info(f"📊 本轮结果：{self.stats.as_summary()}"
                    f"（耗时 {time.monotonic() - started:.1f}s）")

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def sync(self):
        """执行一次同步；返回 True 表示本轮完整成功"""
        from .syncer_v2 import SyncV2

        if self.state.load_error:
            # 坏文件已被改名留档；这里不再继续，避免拿空基线把设备侧内容按
            # DIDA 覆盖一遍（下一轮状态文件已不存在，会正常重建基线）
            logger.error("⛔ 同步状态文件已损坏，本轮中止，未做任何写入")
            logger.error(f"   原因：{self.state.load_error}")
            logger.error("   下一轮会重新建立基线；如需恢复请从备份文件还原")
            return False

        service = SyncV2(self.dida_api, self.zectrix_api, self.config,
                         self.state)
        self.stats = service.stats

        started = time.monotonic()
        self._log_run_header()

        try:
            service.run()
        except SyncAborted as e:
            self._log_aborted(e, started)
            self._persist(service)
            return False
        except AuthError as e:
            self._log_aborted(f"认证失败：{e}", started)
            self._persist(service)
            return False
        except Exception as e:
            logger.error(f"❌ 同步失败：{str(e)}")
            logger.info(f"📊 本轮结果：{service.stats.as_summary()}"
                        f"（耗时 {time.monotonic() - started:.1f}s）")
            self._persist(service)
            raise

        elapsed = time.monotonic() - started
        logger.info(f"📊 本轮结果：{service.stats.as_summary()}"
                    f"（耗时 {elapsed:.1f}s）")

        # 无论成败都落盘：links 只在对应写操作成功后才推进，失败的任务基线不动，
        # 下一轮仍会重试。但「已经成功新建」的关联必须留下，否则会重复创建。
        self._persist(service)

        if service.stats.failed:
            logger.warning(
                f"⚠️ 本轮有 {service.stats.failed} 处写入失败，"
                f"下一轮会重试未完成的部分")
            return False

        if service.dry_run:
            logger.info("🧪 DRY-RUN 结束：未写入远端数据，也未更新状态文件")
            return True

        logger.info("✅ 同步完成")
        return True

    def _persist(self, service):
        """落盘状态；dry-run 下什么都不写"""
        if service.dry_run:
            return
        self.state.save()
