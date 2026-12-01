"""单实例锁

定时任务与手动排障、或上一轮超时未结束时下一轮启动，都可能让两个进程同时
读同一份 sync_state.json、各自基于旧基线判断改动 —— 结果是同一件事被做两遍
（最典型就是重复建任务）。这里用 flock 做进程级互斥：进程退出（含被 kill）
时锁自动释放，不会留下需要人工清理的死锁文件。
"""

import logging
import os

try:
    import fcntl
except ImportError:  # Windows 无 fcntl，测试环境跳过；线上是 Linux
    fcntl = None

logger = logging.getLogger(__name__)


class SingleInstanceLock:
    def __init__(self, path):
        self.path = path
        self._fh = None

    def acquire(self):
        """拿到锁返回 True；已有实例在跑则返回 False"""
        if fcntl is None:
            logger.debug("当前平台无 fcntl，跳过单实例锁")
            return True

        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)

        fh = open(self.path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False

        # 写入 PID，方便 ps 对照是哪个进程占着
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def release(self):
        if self._fh is None:
            return
        try:
            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None

    @property
    def holder_pid(self):
        """锁被别的进程持有时，读出它的 PID（仅用于日志）"""
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                return f.read().strip() or None
        except OSError:
            return None
