import logging
import sys

from src.zectrix_sync.config import Config
from src.zectrix_sync.dida_api import DidaAPI
from src.zectrix_sync.zectrix_api import ZectrixAPI
from src.zectrix_sync.sync import SyncManager
from src.zectrix_sync.logger import setup_logger

# 配置日志
setup_logger()
logger = logging.getLogger(__name__)


def main():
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

        # 执行一次同步
        logger.info("开始执行初始同步...")
        if not sync_manager.sync():
            exit_code = 1
    except Exception as e:
        logger.error(f"同步服务启动失败: {str(e)}")
        exit_code = 1
    finally:
        logging.shutdown()

    # 失败时返回非零退出码，便于计划任务/监控感知
    sys.exit(exit_code)


if __name__ == "__main__":
    main()
