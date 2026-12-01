import logging
from datetime import datetime, timedelta, timezone

import requests

from .error_handler import (
    handle_api_error,
    handle_write_error,
    retry_on_error,
)

logger = logging.getLogger(__name__)

# (连接超时, 读超时)
_DEFAULT_TIMEOUT = (5, 20)

_LOCAL_TZ = timezone(timedelta(hours=8))
_TS_FORMAT = "%Y-%m-%dT%H:%M:%S%z"
# filter 单次返回上限
_FILTER_LIMIT = 200
# 确认任务是否存在时，在它的日期前后各放宽几天（覆盖时区换算与跨日）
_EXISTS_SPAN_DAYS = 2


class DidaAPI:
    def __init__(self, token):
        self.base_url = "https://api.dida365.com/open/v1"
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}"
        })

    def _request(self, method, path, **kwargs):
        """统一出口：补超时、复用连接、统一抛 HTTPError"""
        kwargs.setdefault("timeout", _DEFAULT_TIMEOUT)
        response = self.session.request(
            method, f"{self.base_url}{path}", **kwargs)
        response.raise_for_status()
        if not response.text:
            return {}
        return response.json()

    @retry_on_error(max_retries=3, retry_interval=1, backoff_factor=2)
    @handle_api_error
    def get_projects(self):
        """获取项目列表"""
        return self._request("GET", "/project")

    @retry_on_error(max_retries=3, retry_interval=1, backoff_factor=2)
    @handle_api_error
    def get_project_tasks(self, project_id):
        """获取项目任务（仅返回该项目下的未完成任务）"""
        return self._request("GET", f"/project/{project_id}/data")

    @retry_on_error(max_retries=3, retry_interval=1, backoff_factor=2)
    @handle_api_error
    def get_tasks(self, status=0, project_ids=None,
                  start_date=None, end_date=None):
        """按状态过滤任务

        Args:
            status: 0=未完成, 2=已完成
            project_ids: 传入则只读取这些清单（filter 接口的 projectIds 参数）；
                         为 None 时读取账号下全部清单。
            start_date / end_date: 可选时间窗口（形如 2026-06-01T00:00:00+0800），
                         实测按 dueDate 过滤。
                         注意：单个请求最多返回 200 条。
        """
        payload = {"status": [status]}
        if project_ids:
            payload["projectIds"] = list(project_ids)
        if start_date and end_date:
            payload["startDate"] = start_date
            payload["endDate"] = end_date
        return self._request("POST", "/task/filter", json=payload)

    @handle_write_error
    def create_task(self, task_data):
        """创建任务（非幂等，不重试）"""
        return self._request("POST", "/task", json=task_data)

    @handle_write_error
    def update_task(self, task_id, task_data):
        """更新任务（非幂等，不重试）

        官方语义为部分更新：只提交传入的字段，未传字段保持不变。
        id 与 projectId 是必填项。
        """
        task_data.setdefault("id", task_id)
        if not task_data.get("projectId"):
            logger.error(
                f"更新任务缺少 projectId，已跳过以免覆盖错误清单，任务ID：{task_id}")
            return None
        return self._request("POST", f"/task/{task_id}", json=task_data)

    @handle_write_error
    def complete_task(self, project_id, task_id):
        """将任务标记为已完成（服务端幂等，仍不自动重试）"""
        result = self._request(
            "POST", f"/project/{project_id}/task/{task_id}/complete")
        return result if result else {"success": True}

    @handle_write_error
    def delete_task(self, project_id, task_id):
        """删除任务（非幂等，不重试）"""
        self._request("DELETE", f"/project/{project_id}/task/{task_id}")
        return {"success": True}

    def task_exists(self, project_id, task_id, due_date=None):
        """确认任务是否还存在

        ⚠️ 不能用 `GET /project/{pid}/task/{tid}`：实测任务被删除后它**仍然返回
        200 和完整对象**（`deleted` / `deletedTime` 都是 null），只有 `filter`
        会把已删任务排除。所以这里用「项目 + 该任务日期附近的时间窗」精确查询。

        Args:
            due_date: 任务的日期（Zectrix 风格 yyyy-MM-dd 即可）。没有日期就
                      无法界定结果集，直接返回 None，让调用方保持原状。

        Returns:
            True  -> 还在（只是没出现在本轮 200 条结果里）
            False -> 确实已删除
            None  -> 无法判断（没有日期 / 查询失败 / 该窗口结果仍触顶）
        """
        if not due_date:
            return None
        try:
            day = datetime.strptime(str(due_date)[:10], "%Y-%m-%d").replace(
                tzinfo=_LOCAL_TZ)
        except ValueError:
            return None

        span = timedelta(days=_EXISTS_SPAN_DAYS)
        payload = {
            "status": [0, 2],
            "projectIds": [project_id],
            "startDate": (day - span).strftime(_TS_FORMAT),
            "endDate": (day + span).replace(
                hour=23, minute=59, second=59).strftime(_TS_FORMAT),
        }

        try:
            tasks = self._request("POST", "/task/filter", json=payload)
        except Exception as e:
            logger.warning(f"确认任务是否存在失败，按「不确定」处理：{str(e)}")
            return None

        if not isinstance(tasks, list):
            logger.warning("确认任务是否存在失败（返回格式异常），按「不确定」处理")
            return None
        if len(tasks) >= _FILTER_LIMIT:
            logger.warning(
                f"该时间窗内任务过多（{len(tasks)} 条），无法确认任务 {task_id} 是否已删除")
            return None
        return any(task.get("id") == task_id for task in tasks)
