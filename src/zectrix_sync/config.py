import logging
import os

from dotenv import load_dotenv


def _split_csv(value):
    """把逗号分隔的配置值解析成列表"""
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _int_env(name, default):
    """读取整数型环境变量，非法值退回默认值"""
    try:
        return int(os.getenv(name, str(default)) or default)
    except ValueError:
        return default


class Config:
    def __init__(self):
        # 加载环境变量
        project_root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        )
        env_path = os.path.join(project_root, "config", ".env")
        load_dotenv(env_path)

        # Zectrix API 配置
        self.api_base = os.getenv(
            "API_BASE", "https://cloud.zectrix.com/open/v1")
        self.api_key = os.getenv("API_KEY")
        self.device_id = os.getenv("DEVICE_ID")

        # DIDA365 配置
        self.dida_token = os.getenv("DIDA_TOKEN")

        # 同步配置
        # SYNC_INTERVAL 单位为秒
        try:
            self.sync_interval = int(
                os.getenv("SYNC_INTERVAL", "300"))  # 默认300秒（5分钟）
        except ValueError:
            self.sync_interval = 300  # 默认300秒（5分钟）

        self.sync_direction = os.getenv(
            "SYNC_DIRECTION", "bidirectional")  # 默认双向同步
        self.DIDA_PROJECT_ID = os.getenv("DIDA_PROJECT_ID", "inbox")  # 默认收集箱
        self.sync_completed = os.getenv(
            "SYNC_COMPLETED", "false").lower() == "true"  # 默认同步已完成任务

        # 读取范围：留空表示读取账号下所有清单（保持旧行为）。
        # 填了则只读取这些清单，格式为逗号分隔的 projectId 或 inboxId。
        # DIDA 的 filter 接口支持 projectIds 参数，可避免其他清单任务混入设备。
        self.dida_project_ids = _split_csv(os.getenv("DIDA_PROJECT_IDS", ""))

        # 当 Zectrix 任务带 DIDA 标记、但本轮在 DIDA 侧找不到对应任务时，
        # 是否自动把 Zectrix 任务标记完成。
        # 默认关闭：filter 接口最多返回 200 条，任务"找不到"也可能只是被挤出
        # 结果集，自动完成会造成不可逆的误标。
        self.auto_complete_missing = os.getenv(
            "AUTO_COMPLETE_MISSING", "false").lower() == "true"
        try:
            self.max_auto_complete = int(os.getenv("MAX_AUTO_COMPLETE", "3"))
        except ValueError:
            self.max_auto_complete = 3

        # 是否把 DIDA 的 repeatFlag 转成 Zectrix 的 repeatType/repeatWeekday 等。
        # 默认关闭：Zectrix 侧沿用「删除旧周期 + 重新同步」的策略；若同时写入
        # 重复规则，设备端会自己滚周期，与 DIDA 生成的周期撞车产生重复任务。
        self.map_repeat_to_zectrix = os.getenv(
            "MAP_REPEAT_TO_ZECTRIX", "false").lower() == "true"

        # 是否传播删除。默认关闭：删除不可逆，宁可两端各自保留。
        # 开启后：一端删除且另一端自上次同步没再改过 → 同步删除另一端；
        # 一端删除但另一端改过 → 保留改动方（并告警），不删。
        self.sync_deletions = os.getenv(
            "SYNC_DELETIONS", "false").lower() == "true"

        # 同步时间窗：只同步 dueDate 落在 [今天-back天, 今天+forward天] 的任务。
        # 条件是查询时下发给 filter 的 startDate/endDate，不是拉全量回来再筛。
        # 两者都为 0 表示不限（旧行为）。
        # 注意：实测日期窗口会排除「没有 dueDate」的任务，所以无日期任务要
        # 额外用一次无窗口查询补回来（见 syncer_v2._fetch_undated）。
        self.sync_window_back_days = _int_env("SYNC_WINDOW_BACK_DAYS", 366)
        self.sync_window_forward_days = _int_env("SYNC_WINDOW_FORWARD_DAYS", 365)
        # 窗口内单次查询最多 200 条；触顶时二分补拉，这里限制最多查几次
        self.sync_window_max_queries = _int_env("SYNC_WINDOW_MAX_QUERIES", 30)
        # 是否同步「没有日期」的任务。默认不同步：这类任务无法用时间窗界定范围，
        # 放开就会把账号里的历史无日期任务全部拉进来，「只同步近两年」随之失效。
        self.sync_undated = os.getenv(
            "SYNC_UNDATED", "false").lower() == "true"

        # DIDA_COMPLETED_MONTHS 已被「时间窗 + 二分补拉」取代，读到只做提示
        legacy_months = str(os.getenv("DIDA_COMPLETED_MONTHS", "")).strip()
        if legacy_months:
            logging.getLogger(__name__).warning(
                f"⚠️ DIDA_COMPLETED_MONTHS={legacy_months} 已失效（由 "
                f"SYNC_WINDOW_* 时间窗与二分补拉取代），可以从 .env 删掉这一行")

        # 同步引擎：v1 已移除，现在固定为 v2 基线三路合并。
        # 保留 SYNC_ENGINE 的读取只为提示老配置失效，不影响行为。
        legacy_engine = str(os.getenv("SYNC_ENGINE", "")).strip().lower()
        if legacy_engine and legacy_engine != "v2":
            logging.getLogger(__name__).warning(
                f"⚠️ SYNC_ENGINE={legacy_engine} 已失效（v1 引擎已移除），"
                f"仍按 v2 执行；可以从 .env 删掉这一行")
        self.sync_engine = "v2"

        # 只打印动作不写远端、不落盘
        self.dry_run = os.getenv("DRY_RUN", "false").lower() == "true"
        # 两端同时修改同一字段时以哪端为准（dida / zectrix）
        self.conflict_prefer = str(
            os.getenv("CONFLICT_PREFER", "dida")).strip().lower()

        # 验证必要的配置
        if not self.api_key:
            raise ValueError("API_KEY is required")
        if not self.device_id:
            raise ValueError("DEVICE_ID is required")
        if not self.dida_token:
            raise ValueError("dida_token is required")
