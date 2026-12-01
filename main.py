import argparse
import logging
import os
import shutil
import sys
from datetime import datetime

from src.zectrix_sync.config import Config
from src.zectrix_sync.dida_api import DidaAPI
from src.zectrix_sync.lock import SingleInstanceLock
from src.zectrix_sync.logger import setup_logger
from src.zectrix_sync.sync import SyncManager
from src.zectrix_sync.zectrix_api import ZectrixAPI

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_LOCK_FILE = os.path.join(_PROJECT_ROOT, "data", ".sync.lock")
_STATE_FILE = os.path.join(_PROJECT_ROOT, "data", "sync_state.json")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Zectrix ↔ DIDA365 双向同步（基线三路合并）",
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="只打印拟执行动作，不写远端、不改状态文件")
    parser.add_argument("--resync", action="store_true",
                        help="备份当前状态文件后重建基线（以 DIDA365 为准对齐一次）")
    parser.add_argument("--only-completed", action="store_true",
                        help="本次临时同步已完成任务（覆盖 SYNC_COMPLETED）")
    parser.add_argument("--deletions", action="store_true",
                        help="本次临时开启删除传播（覆盖 SYNC_DELETIONS）")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="输出 DEBUG 级别日志")
    return parser.parse_args(argv)


def apply_overrides(config, args):
    if args.dry_run:
        config.dry_run = True
    if args.only_completed:
        config.sync_completed = True
    if args.deletions:
        config.sync_deletions = True


def backup_state_for_resync():
    """把现有状态文件改名留档，让本轮从零重建基线"""
    if not os.path.exists(_STATE_FILE):
        return None
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    backup = f"{_STATE_FILE}.bak-{stamp}"
    shutil.move(_STATE_FILE, backup)
    return backup


def main(argv=None):
    args = parse_args(argv)

    # 配置日志（--verbose 需要在 basicConfig 之后调整）
    setup_logger()
    logger = logging.getLogger(__name__)
    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    if args.dry_run and args.resync:
        logger.error("⛔ --dry-run 与 --resync 不能同时使用："
                     "前者不写状态文件，后者要重建状态文件")
        logging.shutdown()
        return 2

    # 单实例：两个进程同时跑会基于同一份旧基线重复建任务
    lock = SingleInstanceLock(_LOCK_FILE)
    if not lock.acquire():
        logger.warning(
            f"⚠️ 已有同步实例在运行（PID {lock.holder_pid or '未知'}），本次跳过")
        logging.shutdown()
        return 0

    exit_code = 0
    try:
        # 加载配置
        config = Config()
        apply_overrides(config, args)

        if args.resync:
            backup = backup_state_for_resync()
            if backup:
                logger.warning(
                    f"♻️ 已把旧状态备份为 {os.path.basename(backup)}，"
                    f"本轮将重建基线（以 DIDA365 为准对齐一次）")
            else:
                logger.warning("♻️ 没有历史状态文件，本轮直接建立基线")

        # 初始化API客户端
        dida_api = DidaAPI(config.dida_token)
        zectrix_api = ZectrixAPI(
            config.api_base, config.api_key, config.device_id)

        # 初始化同步管理器
        sync_manager = SyncManager(dida_api, zectrix_api, config)

        # 执行一次同步（抬头、统计、耗时都由同步层输出）
        if not sync_manager.sync():
            exit_code = 1
    except Exception as e:
        logger.error(f"❌ 启动失败，本轮未执行同步：{str(e)}")
        exit_code = 1
    finally:
        lock.release()
        logging.shutdown()

    return exit_code


if __name__ == "__main__":
    # 失败时返回非零退出码，便于计划任务/监控感知
    sys.exit(main())
