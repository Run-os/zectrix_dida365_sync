import logging

import requests

from .error_handler import (
    handle_api_error,
    handle_write_error,
    retry_on_error,
)

logger = logging.getLogger(__name__)

# (连接超时, 读超时)
_DEFAULT_TIMEOUT = (5, 20)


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

    def task_exists(self, project_id, task_id):
        """确认任务是否还存在

        用来区分「用户删了」和「被 200 条上限挤出结果集」。删除是不可逆操作，
        所以这里不做重试、也不把错误当成「不存在」：

        Returns:
            True  -> 任务还在（只是没出现在 filter 结果里）
            False -> 服务端明确返回 404
            None  -> 查询失败，无法判断（调用方必须保持原状）
        """
        try:
            self._request("GET", f"/project/{project_id}/task/{task_id}")
            return True
        except requests.HTTPError as e:
            response = getattr(e, "response", None)
            if response is not None and response.status_code == 404:
                return False
            logger.warning(f"确认任务是否存在失败，按「不确定」处理：{str(e)}")
            return None
        except Exception as e:
            logger.warning(f"确认任务是否存在失败，按「不确定」处理：{str(e)}")
            return None
