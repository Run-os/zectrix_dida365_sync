import logging
import os
import sys

from src.zectrix_sync.config import Config
from src.zectrix_sync.dida_api import DidaAPI
from src.zectrix_sync.lock import SingleInstanceLock
from src.zectrix_sync.logger import setup_logger
from src.zectrix_sync.sync import SyncManager
from src.zectrix_sync.zectrix_api import ZectrixAPI

_PROJECT_ROOT = os.path.dirname(os.path.abspath(__file__))
_LOCK_FILE = os.path.join(_PROJECT_ROOT, "data", ".sync.lock")

# 配置日志
setup_logger()
logger = logging.getLogger(__name__)


def main():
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
