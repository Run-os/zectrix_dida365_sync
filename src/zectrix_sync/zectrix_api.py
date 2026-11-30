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

# 只读字段：Zectrix 的创建/更新接口不接受这些，传了也没用，统一剥掉
_READ_ONLY_FIELDS = ("status", "completed", "updateDate", "createDate")


def _strip_read_only(payload):
    return {k: v for k, v in payload.items() if k not in _READ_ONLY_FIELDS}


class ZectrixAPI:
    def __init__(self, api_base, api_key, device_id):
        self.base_url = api_base.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "X-API-Key": api_key
        })
        self.device_id = device_id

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
    def get_todos(self, status=None):
        """获取待办列表

        接口本身不支持分页，只能全量拉取。
        不传 status 时分别拉取未完成(0)与已完成(1)再合并去重。
        """
        def fetch_by_status(todo_status):
            params = {"deviceId": self.device_id, "status": todo_status}
            data = self._request("GET", "/todos", params=params)
            return data.get("data", []) if isinstance(data, dict) else []

        if status is not None:
            return fetch_by_status(status)

        merged_todos = []
        seen_ids = set()
        for todo_status in (0, 1):
            todos = fetch_by_status(todo_status)
            for todo in todos:
                todo_id = todo.get("id")
                if todo_id and todo_id in seen_ids:
                    continue
                if todo_id:
                    seen_ids.add(todo_id)
                merged_todos.append(todo)

        return merged_todos

    @handle_write_error
    def create_todo(self, todo_data):
        """创建待办（非幂等，不重试）"""
        todo_data = _strip_read_only(todo_data)
        if "deviceId" not in todo_data:
            todo_data["deviceId"] = self.device_id
        data = self._request("POST", "/todos", json=todo_data)
        return data.get("data") if isinstance(data, dict) else None

    @handle_write_error
    def update_todo(self, todo_id, todo_data):
        """更新待办（部分更新：只提交传入的字段）"""
        todo_data = _strip_read_only(todo_data)
        # dueDate / dueTime 传 None 表示清空，需保持字段存在
        if "dueDate" in todo_data and todo_data["dueDate"] is None:
            todo_data["dueDate"] = None
        if "dueTime" in todo_data and todo_data["dueTime"] is None:
            todo_data["dueTime"] = None
        data = self._request("PUT", f"/todos/{todo_id}", json=todo_data)
        return data.get("data") if isinstance(data, dict) else None

    @handle_write_error
    def complete_todo(self, todo_id):
        """切换待办的完成状态

        注意：官方接口没有参数，语义是「翻转」。调用前必须已知当前状态，
        且此接口不能自动重试（重试会把状态翻回去）。
        """
        self._request("PUT", f"/todos/{todo_id}/complete")
        return True

    @handle_write_error
    def delete_todo(self, todo_id):
        """删除待办（非幂等，不重试）"""
        self._request("DELETE", f"/todos/{todo_id}")
        return True
