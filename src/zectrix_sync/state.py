import json
import logging
import os
import shutil
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

_STATE_VERSION = 3
# 历史见过的 DIDA 任务 ID 上限（保序裁剪）
_MAX_SEEN_DIDA_IDS = 10000


class SyncState:
    """同步状态文件

    结构（v3）：
        version / last_sync_completion_time / seen_dida_ids / links

    links 保存「DIDA 任务 <-> Zectrix 待办」的对应关系与基线快照，
    是三路合并的判断依据。旧版（只有时间戳）文件可直接读取。

    读取失败时会把坏文件改名成 `<path>.corrupt-<时间戳>` 并记在 load_error 上，
    由调用方决定是否继续 —— 静默按空状态跑会以 DIDA 为准覆盖设备侧内容。
    """

    def __init__(self, path):
        self.path = path
        self.load_error = None
        data = self._load()
        self.seen = dict(data.get("seen_dida_ids") or {})
        self.links = dict(data.get("links") or {})
        self.last_sync_completion_time = data.get(
            "last_sync_completion_time")

    def _load(self):
        if not os.path.exists(self.path):
            return {}
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            self.load_error = self._quarantine(e)
            return {}
        if not isinstance(data, dict):
            self.load_error = self._quarantine(
                ValueError(f"顶层不是对象，而是 {type(data).__name__}"))
            return {}
        return data

    def _quarantine(self, error):
        """把坏文件改名留存，返回给日志用的描述"""
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        backup = f"{self.path}.corrupt-{stamp}"
        try:
            shutil.move(self.path, backup)
            message = f"{error}（已备份到 {os.path.basename(backup)}）"
        except OSError as move_error:
            message = f"{error}（备份失败：{move_error}）"
        logger.error(f"同步状态文件无法解析：{message}")
        return message

    # ------------------------------------------------------------------
    # 已见过的 DIDA 任务
    # ------------------------------------------------------------------
    def remember_dida(self, dida_id, project_id=""):
        if not dida_id:
            return
        # 先删后插，让最近见到的排到末尾，便于按上限裁剪
        self.seen.pop(dida_id, None)
        self.seen[dida_id] = project_id or ""

    def remember_dida_tasks(self, tasks):
        for task in tasks:
            self.remember_dida(task.get("id"), task.get("projectId"))

    def has_seen(self, dida_id):
        return dida_id in self.seen

    # ------------------------------------------------------------------
    # 关联与基线
    # ------------------------------------------------------------------
    def get_link(self, dida_id):
        """取关联；baseline 里的 due 从 JSON 数组还原成元组

        状态文件是 JSON，元组会被写成数组。若不还原，读回来是 list，
        与内存快照的 tuple 比较永远不相等，会导致每轮都误判"有改动"。
        """
        link = self.links.get(dida_id)
        if not link:
            return None

        baseline = link.get("baseline") or {}
        due = baseline.get("due")
        if isinstance(due, list):
            baseline = dict(baseline)
            baseline["due"] = tuple(due)
            link = dict(link)
            link["baseline"] = baseline
        return link

    def set_link(self, dida_id, zectrix_id, baseline, extra=None):
        link = {
            "zectrix_id": zectrix_id,
            "baseline": baseline,
        }
        if extra:
            link.update(extra)
        self.links[dida_id] = link
        return link

    def drop_link(self, dida_id):
        self.links.pop(dida_id, None)

    def zectrix_index(self):
        """zectrix_id -> dida_id

        description 里的 [DIDA365:xxx] 只是冗余标记：新建时若回写标记失败，
        下一轮就只剩 links 这一条线索，靠它把待办认回来，避免重复创建。
        """
        index = {}
        for dida_id, link in self.links.items():
            zectrix_id = link.get("zectrix_id")
            if zectrix_id:
                index[zectrix_id] = dida_id
        return index

    # ------------------------------------------------------------------
    # 落盘
    # ------------------------------------------------------------------
    def save(self):
        """原子写入；返回写入的时间戳"""
        ts = int(datetime.now(timezone.utc).timestamp())

        if len(self.seen) > _MAX_SEEN_DIDA_IDS:
            self.seen = dict(
                list(self.seen.items())[-_MAX_SEEN_DIDA_IDS:])

        payload = {
            "version": _STATE_VERSION,
            "last_sync_completion_time": ts,
            "seen_dida_ids": self.seen,
            "links": self.links,
        }

        try:
            directory = os.path.dirname(self.path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            tmp_path = self.path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            os.replace(tmp_path, self.path)
            self.last_sync_completion_time = ts
        except Exception as e:
            logger.warning(f"保存同步状态失败: {str(e)}")

        return ts
