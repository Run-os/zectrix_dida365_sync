import json
import logging
import os
import unicodedata
from io import StringIO
from src.zectrix_sync.config import Config
from src.zectrix_sync.dida_api import DidaAPI
from src.zectrix_sync.zectrix_api import ZectrixAPI
from src.zectrix_sync.mapper import Mapper
from src.zectrix_sync.sync import SyncManager
from src.zectrix_sync.syncer_v2 import SyncV2
from src.zectrix_sync.logger import setup_logger

# 配置日志
setup_logger()
logger = logging.getLogger(__name__)


def test_config():
    """测试配置加载"""
    try:
        config = Config()
        logger.info("配置加载成功")
        logger.info(f"API_BASE: {config.api_base}")
        logger.info(f"DEVICE_ID: {config.device_id}")
        logger.info(f"SYNC_INTERVAL: {config.sync_interval}")
        logger.info(f"SYNC_DIRECTION: {config.sync_direction}")
        return True
    except Exception as e:
        logger.error(f"配置加载失败: {str(e)}")
        return False


def test_mapper():
    """测试数据映射"""
    try:
        # 测试DIDA365到Zectrix的映射
        dida_task = {
            "id": "test_id",
            "title": "测试任务",
            "content": "测试内容",
            "dueDate": "2026-04-11T12:00:00.000+0000",
            "isAllDay": False,
            "priority": 3,
            "status": 0
        }
        zectrix_todo = Mapper.dida_to_zectrix(dida_task)
        logger.info(f"DIDA365到Zectrix映射结果: {zectrix_todo}")

        # 测试Zectrix到DIDA365的映射
        zectrix_todo = {
            "title": "测试待办",
            "description": "测试描述 [DIDA365:test_id]",
            "dueDate": "2026-04-11",
            "dueTime": "12:00",
            "priority": 1,
            "completed": False
        }
        dida_task = Mapper.zectrix_to_dida(zectrix_todo)
        logger.info(f"Zectrix到DIDA365映射结果: {dida_task}")

        # 测试ID提取
        description = "测试描述 [DIDA365:test_id]"
        dida_id = Mapper.extract_dida_id(description)
        logger.info(f"提取DIDA365 ID: {dida_id}")

        # 测试移除ID
        clean_description = Mapper.remove_dida_id(description)
        logger.info(f"移除ID后的描述: {clean_description}")

        return True
    except Exception as e:
        logger.error(f"数据映射测试失败: {str(e)}")
        return False


def test_backfill_zectrix_link_after_creating_dida_task():
    """测试首次从Zectrix创建DIDA任务后，会把DIDA ID回写到Zectrix任务中"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def __init__(self):
                self.tasks = []
                self.created_count = 0

            def get_tasks(self, status=0):
                return list(self.tasks)

            def get_project_tasks(self, project_id):
                return {"tasks": list(self.tasks)}

            def create_task(self, task_data):
                self.created_count += 1
                task_id = f"dida_{self.created_count}"
                created_task = dict(task_data)
                created_task["id"] = task_id
                created_task.setdefault(
                    "projectId", FakeConfig.DIDA_PROJECT_ID)
                self.tasks.append(created_task)
                return created_task

            def update_task(self, task_id, task_data):
                return task_data

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = [{
                    "id": "z1",
                    "title": "测试3",
                    "description": "",
                    "dueDate": None,
                    "dueTime": None,
                    "priority": 0,
                    "completed": False,
                    "updateDate": 200
                }]
                self.created_count = 0
                self.updated_payloads = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def create_todo(self, todo_data):
                self.created_count += 1
                todo = dict(todo_data)
                todo["id"] = f"z_new_{self.created_count}"
                self.todos.append(todo)
                return todo

            def update_todo(self, todo_id, todo_data):
                self.updated_payloads.append((todo_id, dict(todo_data)))
                for todo in self.todos:
                    if todo.get("id") == todo_id:
                        todo.update(todo_data)
                        return todo
                return None

            def complete_todo(self, todo_id):
                return True

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()
        sync_manager.sync()

        assert dida_api.created_count == 1, f"DIDA任务被重复创建: {dida_api.created_count}"
        assert len(zectrix_api.updated_payloads) >= 1, "Zectrix任务没有回写DIDA ID"
        assert any(
            "[DIDA365:dida_1]" in payload.get("description", "")
            for _, payload in zectrix_api.updated_payloads
        ), "回写的Zectrix description 未包含DIDA ID标记"

        return True
    except Exception as e:
        logger.error(f"Zectrix关联回写测试失败: {str(e)}")
        return False


def test_no_reverse_sync_after_dida_to_zectrix():
    """测试DIDA365同步至Zectrix后，下次同步不应将Zectrix旧数据反向覆盖DIDA365"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        # 用户在DIDA365中修改了截止时间，modifiedTime = T2
        dida_modified_time = "2024-01-15T10:00:00.000Z"
        dida_modified_ts = 1705312800  # Unix timestamp for 2024-01-15T10:00:00Z

        # 模拟上次同步完成时间 T3 > T2（上次同步将DIDA数据写入Zectrix，导致Zectrix updateDate = T3）
        last_sync_ts = dida_modified_ts + 120  # T3

        class FakeDidaAPI:
            def __init__(self):
                self.tasks = [{
                    "id": "dida_1",
                    "title": "测试任务",
                    "content": "",
                    "dueDate": "2024-01-15T10:00:00.000Z",
                    "priority": 0,
                    "status": 0,
                    "modifiedTime": dida_modified_time,
                    "projectId": "project_1"
                }]
                self.update_calls = []

            def get_tasks(self, status=0):
                return list(self.tasks)

            def get_project_tasks(self, project_id):
                return {"tasks": list(self.tasks)}

            def update_task(self, task_id, task_data):
                self.update_calls.append((task_id, dict(task_data)))
                return task_data

            def create_task(self, task_data):
                return task_data

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = [{
                    "id": "z1",
                    "title": "测试任务",
                    "description": "[DIDA365:dida_1]",
                    "dueDate": "2024-01-15",
                    "dueTime": "18:00",
                    "priority": 0,
                    "completed": False,
                    # updateDate = T3（由上次同步写入，晚于DIDA的modifiedTime T2）
                    "updateDate": last_sync_ts
                }]
                self.update_calls = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def update_todo(self, todo_id, todo_data):
                self.update_calls.append((todo_id, dict(todo_data)))
                return todo_data

            def complete_todo(self, todo_id):
                return True

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        # 注入上次同步完成时间（模拟跨次运行状态）
        sync_manager.last_sync_completion_time = last_sync_ts

        sync_manager.sync()

        # 不应触发反向 Zectrix→DIDA 更新
        assert len(dida_api.update_calls) == 0, \
            f"不应触发反向DIDA更新，但实际触发了: {dida_api.update_calls}"

        # 场景2：用户在Zectrix侧手动修改（updateDate > last_sync_ts），且核心字段发生变化，此时应允许同步
        dida_api2 = FakeDidaAPI()
        zectrix_api2 = FakeZectrixAPI()
        zectrix_api2.todos[0]["updateDate"] = last_sync_ts + \
            300  # 用户改动发生在上次同步之后
        zectrix_api2.todos[0]["title"] = "测试任务-已修改"  # 核心字段变化，应该触发反向更新

        sync_manager2 = SyncManager(dida_api2, zectrix_api2, FakeConfig())
        sync_manager2.last_sync_completion_time = last_sync_ts

        sync_manager2.sync()

        # Zectrix侧有真实改动（核心字段变化），应触发 Zectrix→DIDA 更新
        assert len(dida_api2.update_calls) >= 1, \
            f"Zectrix侧有真实改动时，应触发DIDA更新，但实际未触发"

        return True
    except Exception as e:
        logger.error(f"反向同步防护测试失败: {str(e)}")
        return False


def test_skip_update_when_fingerprint_unchanged():
    """测试四字段（dueDate/content/title/status）不变时，双向更新都应跳过"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def __init__(self):
                self.tasks = [
                    {
                        "id": "dida_1",
                        "projectId": "project_1",
                        "title": "任务A",
                        "content": "内容A",
                        "dueDate": "2024-01-15T10:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        # dida_1 比 zectrix 更“新”，会进入 DIDA -> Zectrix 更新分支
                        "modifiedTime": "2024-01-15T11:00:00.000Z"
                    },
                    {
                        "id": "dida_2",
                        "projectId": "project_1",
                        "title": "任务B",
                        "content": "内容B",
                        "dueDate": "2024-01-15T12:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        # dida_2 比 zectrix 更“旧”，会进入 Zectrix -> DIDA 更新分支
                        "modifiedTime": "2024-01-15T09:00:00.000Z"
                    }
                ]
                self.update_calls = []

            def get_tasks(self, status=0):
                return list(self.tasks)

            def get_project_tasks(self, project_id):
                return {"tasks": list(self.tasks)}

            def update_task(self, task_id, task_data):
                self.update_calls.append((task_id, dict(task_data)))
                return task_data

            def create_task(self, task_data):
                return task_data

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                dida_task_1 = {
                    "id": "dida_1",
                    "title": "任务A",
                    "content": "内容A",
                    "dueDate": "2024-01-15T10:00:00.000Z",
                    "isAllDay": False,
                    "priority": 0,
                    "status": 0
                }
                dida_task_2 = {
                    "id": "dida_2",
                    "title": "任务B",
                    "content": "内容B",
                    "dueDate": "2024-01-15T12:00:00.000Z",
                    "isAllDay": False,
                    "priority": 0,
                    "status": 0
                }

                mapped_1 = Mapper.dida_to_zectrix(dida_task_1)
                mapped_2 = Mapper.dida_to_zectrix(dida_task_2)

                self.todos = [
                    {
                        "id": "z1",
                        "title": mapped_1.get("title"),
                        "description": mapped_1.get("description"),
                        "dueDate": mapped_1.get("dueDate"),
                        "dueTime": mapped_1.get("dueTime"),
                        "priority": mapped_1.get("priority"),
                        "completed": mapped_1.get("status") == 1,
                        # 比 dida_1 的 modifiedTime 更旧
                        "updateDate": 1705310000
                    },
                    {
                        "id": "z2",
                        "title": mapped_2.get("title"),
                        "description": mapped_2.get("description"),
                        "dueDate": mapped_2.get("dueDate"),
                        "dueTime": mapped_2.get("dueTime"),
                        "priority": mapped_2.get("priority"),
                        "completed": mapped_2.get("status") == 1,
                        # 比 dida_2 的 modifiedTime 更晚
                        "updateDate": 1705320000
                    }
                ]
                self.update_calls = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def update_todo(self, todo_id, todo_data):
                self.update_calls.append((todo_id, dict(todo_data)))
                return todo_data

            def create_todo(self, todo_data):
                return todo_data

            def complete_todo(self, todo_id):
                return True

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()

        assert len(zectrix_api.update_calls) == 0, \
            f"四字段未变化时不应更新 Zectrix，但实际调用: {zectrix_api.update_calls}"
        assert len(dida_api.update_calls) == 0, \
            f"四字段未变化时不应更新 DIDA365，但实际调用: {dida_api.update_calls}"

        return True
    except Exception as e:
        logger.error(f"字段指纹跳过更新测试失败: {str(e)}")
        return False


def test_sync_loads_unfinished_dida_tasks_via_status_filter():
    """测试同步时读取 DIDA365 任务应走 status=0 的过滤接口，而不是项目列表接口"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def __init__(self):
                self.calls = []

            def get_tasks(self, status=None):
                self.calls.append(status)
                if status != 0:
                    # 已完成任务列表为空即可，重点是第一轮必须走 status=0 的过滤接口
                    return []
                return [
                    {
                        "id": "dida_1",
                        "projectId": "project_1",
                        "title": "任务A",
                        "content": "内容A",
                        "dueDate": "2024-01-15T10:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        "modifiedTime": "2024-01-15T11:00:00.000Z"
                    }
                ]

            def get_project_tasks(self, project_id):
                raise AssertionError("不应再调用 get_project_tasks 拉取项目任务")

            def create_task(self, task_data):
                return task_data

            def update_task(self, task_id, task_data):
                return task_data

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = []

            def get_todos(self, status=None):
                return []

            def create_todo(self, todo_data):
                return todo_data

            def update_todo(self, todo_id, todo_data):
                return todo_data

            def complete_todo(self, todo_id):
                return True

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()

        assert dida_api.calls == [0, 2], f"DIDA 过滤接口调用异常: {dida_api.calls}"
        return True
    except Exception as e:
        logger.error(f"DIDA未完成任务过滤接口测试失败: {str(e)}")
        return False


def test_complete_linkage_from_dida_to_zectrix():
    """测试规则2：当DIDA任务已完成时，联动完成对应Zectrix任务"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def get_tasks(self, status=0):
                if status == 0:
                    return []
                if status == 2:
                    return [{
                        "id": "dida_done_1",
                        "projectId": "project_1",
                        "title": "已完成任务",
                        "content": "",
                        "status": 2,
                        "kind": "TEXT",
                        "modifiedTime": "2024-01-15T10:00:00.000Z"
                    }]
                return []

            def complete_task(self, project_id, task_id):
                return {"success": True}

            def update_task(self, task_id, task_data):
                return task_data

            def create_task(self, task_data):
                return task_data

        class FakeZectrixAPI:
            def __init__(self):
                self.complete_calls = []
                self.todos = [{
                    "id": "z_done_1",
                    "title": "已完成任务",
                    "description": "[DIDA365:dida_done_1]",
                    "dueDate": None,
                    "dueTime": None,
                    "priority": 0,
                    "completed": False,
                    "updateDate": 200
                }]

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def complete_todo(self, todo_id):
                self.complete_calls.append(todo_id)
                return True

            def delete_todo(self, todo_id):
                return True

            def update_todo(self, todo_id, todo_data):
                return todo_data

            def create_todo(self, todo_data):
                return todo_data

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()

        assert zectrix_api.complete_calls == ["z_done_1"], \
            f"DIDA完成态联动到Zectrix失败: {zectrix_api.complete_calls}"
        return True
    except Exception as e:
        logger.error(f"DIDA->Zectrix完成态联动测试失败: {str(e)}")
        return False


def test_delete_zectrix_when_repeating_task_completed():
    """测试规则3：Zectrix已完成且任务为重复任务时，仅删除Zectrix任务"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def __init__(self):
                self.complete_calls = []
                self.update_calls = []
                self.create_calls = []

            def get_tasks(self, status=0):
                if status == 0:
                    return [{
                        "id": "dida_repeat_1",
                        "projectId": "project_1",
                        "title": "重复任务",
                        "content": "",
                        "status": 0,
                        "kind": "TEXT",
                        "repeatFlag": "RRULE:FREQ=DAILY",
                        "modifiedTime": "2024-01-15T10:00:00.000Z"
                    }]
                if status == 2:
                    return []
                return []

            def complete_task(self, project_id, task_id):
                self.complete_calls.append((project_id, task_id))
                return {"success": True}

            def update_task(self, task_id, task_data):
                self.update_calls.append((task_id, dict(task_data)))
                return task_data

            def create_task(self, task_data):
                self.create_calls.append(dict(task_data))
                return task_data

        class FakeZectrixAPI:
            def __init__(self):
                self.delete_calls = []
                self.complete_calls = []
                self.todos = [{
                    "id": "z_repeat_1",
                    "title": "重复任务",
                    "description": "[DIDA365:dida_repeat_1]",
                    "dueDate": None,
                    "dueTime": None,
                    "priority": 0,
                    "completed": True,
                    "updateDate": 300
                }]

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def delete_todo(self, todo_id):
                self.delete_calls.append(todo_id)
                return True

            def complete_todo(self, todo_id):
                self.complete_calls.append(todo_id)
                return True

            def update_todo(self, todo_id, todo_data):
                return todo_data

            def create_todo(self, todo_data):
                return todo_data

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()

        assert zectrix_api.delete_calls == ["z_repeat_1"], \
            f"重复任务旧周期未删除: {zectrix_api.delete_calls}"
        assert dida_api.complete_calls == [], \
            f"重复任务不应回写完成到DIDA: {dida_api.complete_calls}"
        assert dida_api.update_calls == [], \
            f"重复任务不应回写更新到DIDA: {dida_api.update_calls}"
        assert dida_api.create_calls == [], \
            f"重复任务不应在该分支创建DIDA任务: {dida_api.create_calls}"
        return True
    except Exception as e:
        logger.error(f"重复任务完成后删除Zectrix测试失败: {str(e)}")
        return False


def test_skip_note_kind_tasks():
    """测试同步时会跳过 kind=NOTE，只同步 TEXT 和 CHECKLIST"""
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True

        class FakeDidaAPI:
            def __init__(self):
                self.tasks = [
                    {
                        "id": "dida_text",
                        "projectId": "project_1",
                        "title": "文本任务",
                        "content": "文本内容",
                        "dueDate": "2024-01-15T10:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        "kind": "TEXT",
                        "modifiedTime": "2024-01-15T11:00:00.000Z"
                    },
                    {
                        "id": "dida_note",
                        "projectId": "project_1",
                        "title": "便签",
                        "content": "便签内容",
                        "dueDate": "2024-01-16T10:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        "kind": "NOTE",
                        "modifiedTime": "2024-01-16T11:00:00.000Z"
                    },
                    {
                        "id": "dida_checklist",
                        "projectId": "project_1",
                        "title": "清单",
                        "content": "清单内容",
                        "dueDate": "2024-01-17T10:00:00.000Z",
                        "isAllDay": False,
                        "status": 0,
                        "priority": 0,
                        "kind": "CHECKLIST",
                        "modifiedTime": "2024-01-17T11:00:00.000Z"
                    }
                ]
                self.created_count = 0

            def get_tasks(self, status=0):
                return list(self.tasks)

            def create_task(self, task_data):
                self.created_count += 1
                return task_data

            def update_task(self, task_id, task_data):
                return task_data

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = [
                    {
                        "id": "z_note",
                        "title": "便签同步标记",
                        "description": "便签内容 [DIDA365:dida_note]",
                        "dueDate": "2024-01-16",
                        "dueTime": "10:00",
                        "priority": 0,
                        "completed": False,
                        "updateDate": 200
                    }
                ]
                self.created_payloads = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def create_todo(self, todo_data):
                self.created_payloads.append(dict(todo_data))
                return {"id": f"todo_{len(self.created_payloads)}"}

            def update_todo(self, todo_id, todo_data):
                return todo_data

            def complete_todo(self, todo_id):
                return True

        dida_api = FakeDidaAPI()
        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(dida_api, zectrix_api, FakeConfig())

        sync_manager.sync()

        assert len(zectrix_api.created_payloads) == 2, \
            f"应只同步 TEXT 和 CHECKLIST，但实际创建了: {len(zectrix_api.created_payloads)} 个"
        created_titles = {payload.get("title")
                          for payload in zectrix_api.created_payloads}
        assert created_titles == {"文本任务", "清单"}, \
            f"同步结果不正确，实际创建标题: {created_titles}"

        return True
    except Exception as e:
        logger.error(f"NOTE 类型过滤测试失败: {str(e)}")
        return False


def _visual_width(text):
    total = 0
    for ch in str(text or ""):
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def test_task_log_visual_alignment():
    """测试中英文混合任务名下，状态字段起始列在终端视觉上对齐"""
    try:
        msg_a = SyncManager._format_task_log(
            "养老保险-老妈", "核心字段未变化，跳过 Zectrix ➡️ DIDA365"
        )
        msg_b = SyncManager._format_task_log(
            "freeAI-task-001", "核心字段未变化，跳过 Zectrix ➡️ DIDA365"
        )

        marker = " 状态："
        left_a = msg_a.split(marker, 1)[0]
        left_b = msg_b.split(marker, 1)[0]

        assert marker in msg_a and marker in msg_b, "日志格式缺少状态字段分隔标记"
        assert _visual_width(left_a) == _visual_width(left_b), \
            f"状态列未对齐: {msg_a} | {msg_b}"

        return True
    except Exception as e:
        logger.error(f"任务日志视觉对齐测试失败: {str(e)}")
        return False


def test_complete_linkage_log_includes_title():
    """Zectrix 勾选完成后回写 DIDA，日志要带任务标题"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"dida_1": "project_1"},
            "links": {"dida_1": {"zectrix_id": "z1", "baseline": {
                "title": "联动测试任务", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "dida_1", "projectId": "project_1",
              "title": "联动测试任务", "content": "", "status": 0,
              "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "联动测试任务",
              "description": "[DIDA365:dida_1]", "completed": True,
              "priority": 0}],
        )

        log_stream = StringIO()
        sync_logger = logging.getLogger("src.zectrix_sync.syncer_v2")
        sync_logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(log_stream)
        sync_logger.addHandler(handler)
        try:
            sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
            assert sync_manager.sync() is True, "本轮同步应成功"
        finally:
            sync_logger.removeHandler(handler)

        log_text = log_stream.getvalue()
        assert "标记 DIDA365 完成" in log_text, f"未触发完成联动日志: {log_text}"
        assert "联动测试任务" in log_text, f"完成联动日志未包含任务标题: {log_text}"
        assert dida_api.completed == ["dida_1"], \
            f"未真正调用完成接口: {dida_api.completed}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def _use_temp_state_file():
    """把状态文件重定向到临时路径，避免测试污染 data/sync_state.json"""
    import os
    import tempfile
    import src.zectrix_sync.sync as sync_module

    original = sync_module._SYNC_STATE_FILE
    handle, path = tempfile.mkstemp(suffix="_sync_state.json")
    os.close(handle)
    os.unlink(path)
    sync_module._SYNC_STATE_FILE = path
    return original, path


def _restore_state_file(original, path):
    import os
    import src.zectrix_sync.sync as sync_module
    sync_module._SYNC_STATE_FILE = original
    if os.path.exists(path):
        os.unlink(path)


def test_orphan_task_is_not_completed_nor_recreated():
    """DIDA 侧找不到对应任务时：不误标完成，也不重复新建 DIDA 任务"""
    original, tmp_path = _use_temp_state_file()
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True
            auto_complete_missing = False

        class FakeDidaAPI:
            def get_tasks(self, status=0, project_ids=None):
                return []

            def complete_task(self, project_id, task_id):
                return {"success": True}

            def create_task(self, task_data):
                raise AssertionError("有 DIDA 标记时不应新建任务")

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = [{
                    "id": 1,
                    "title": "孤儿任务",
                    "description": "[DIDA365:missing_1]",
                    "completed": False,
                    "updateDate": 200
                }]
                self.complete_calls = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def complete_todo(self, todo_id):
                self.complete_calls.append(todo_id)
                return True

            def update_todo(self, todo_id, todo_data):
                return todo_data

        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(FakeDidaAPI(), zectrix_api, FakeConfig())
        assert sync_manager.sync() is True, "本轮不应被判为失败"

        assert zectrix_api.complete_calls == [], \
            f"孤儿任务被误标完成: {zectrix_api.complete_calls}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_orphan_task_completed_when_explicitly_enabled():
    """显式开启 AUTO_COMPLETE_MISSING 后，才允许把找不到的任务标完成"""
    original, tmp_path = _use_temp_state_file()
    try:
        class FakeConfig:
            DIDA_PROJECT_ID = "project_1"
            sync_completed = True
            auto_complete_missing = True
            max_auto_complete = 3

        class FakeDidaAPI:
            def get_tasks(self, status=0, project_ids=None):
                return []

            def complete_task(self, project_id, task_id):
                return {"success": True}

        class FakeZectrixAPI:
            def __init__(self):
                self.todos = [{
                    "id": 1,
                    "title": "孤儿任务",
                    "description": "[DIDA365:missing_1]",
                    "completed": False,
                    "updateDate": 200
                }]
                self.complete_calls = []

            def get_todos(self, status=None):
                return [dict(todo) for todo in self.todos]

            def complete_todo(self, todo_id):
                self.complete_calls.append(todo_id)
                return True

            def update_todo(self, todo_id, todo_data):
                return todo_data

        zectrix_api = FakeZectrixAPI()
        sync_manager = SyncManager(FakeDidaAPI(), zectrix_api, FakeConfig())
        sync_manager.sync()

        assert zectrix_api.complete_calls == [1], \
            f"开启开关后应联动完成一次，实际: {zectrix_api.complete_calls}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_mapper_all_day_uses_local_midnight():
    """全天任务：本地 0 点要转成前一天 16:00Z，并显式写 isAllDay"""
    try:
        payload = Mapper.zectrix_to_dida({
            "title": "全天任务",
            "description": "",
            "dueDate": "2026-03-05",
            "dueTime": None,
            "priority": 0,
            "completed": False
        })
        assert payload.get("dueDate") == "2026-03-04T16:00:00Z", \
            f"全天任务日期换算错误: {payload.get('dueDate')}"
        assert payload.get("startDate") == payload.get("dueDate")
        assert payload.get("isAllDay") is True, "全天任务未写 isAllDay"
        assert payload.get("timeZone") == "Asia/Shanghai"

        # 回程应还原成同一天、且没有具体时间
        back = Mapper.dida_to_zectrix({
            "id": "d1",
            "title": "全天任务",
            "dueDate": payload["dueDate"],
            "startDate": payload["startDate"],
            "isAllDay": True,
            "status": 0,
            "priority": 0,
        })
        assert back.get("dueDate") == "2026-03-05", \
            f"全天任务回程日期错误: {back.get('dueDate')}"
        assert back.get("dueTime") is None, \
            f"全天任务不应有 dueTime: {back.get('dueTime')}"
        return True
    except Exception as e:
        logger.error(f"全天任务时区映射测试失败: {str(e)}")
        return False


def test_mapper_timed_task_and_midnight():
    """带时间任务：00:00 也属于合法时间，不能被当成全天丢掉"""
    try:
        payload = Mapper.zectrix_to_dida({
            "title": "定时任务",
            "description": "",
            "dueDate": "2026-03-05",
            "dueTime": "08:30",
            "priority": 0,
            "completed": False
        })
        assert payload.get("dueDate") == "2026-03-05T00:30:00Z", \
            f"带时间任务换算错误: {payload.get('dueDate')}"
        assert payload.get("isAllDay") is False

        # DIDA 返回的 16:00Z 在北京时间就是次日 00:00，必须保留 dueTime
        back = Mapper.dida_to_zectrix({
            "id": "d2",
            "title": "零点任务",
            "dueDate": "2026-03-04T16:00:00+0000",
            "isAllDay": False,
            "status": 0,
            "priority": 0,
        })
        assert back.get("dueDate") == "2026-03-05"
        assert back.get("dueTime") == "00:00", \
            f"00:00 被丢弃: {back.get('dueTime')}"
        return True
    except Exception as e:
        logger.error(f"带时间任务映射测试失败: {str(e)}")
        return False


def test_repeat_rule_mapping():
    """RRULE 与 Zectrix 重复字段的双向映射"""
    try:
        cases = [
            ("RRULE:FREQ=DAILY;INTERVAL=1", {"repeatType": "daily"}),
            ("RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO",
             {"repeatType": "weekly", "repeatWeekday": 1}),
            ("RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=SU",
             {"repeatType": "weekly", "repeatWeekday": 0}),
            ("RRULE:FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY=15",
             {"repeatType": "monthly", "repeatDay": 15}),
            ("RRULE:FREQ=YEARLY;INTERVAL=1;BYMONTH=3;BYMONTHDAY=8",
             {"repeatType": "yearly", "repeatMonth": 3, "repeatDay": 8}),
        ]
        for rule, expected in cases:
            actual = Mapper.dida_repeat_to_zectrix(rule)
            assert actual == expected, f"{rule} 解析错误: {actual}"

        # Zectrix 表达不了的规则必须放弃，不能降级成 daily
        assert Mapper.dida_repeat_to_zectrix(
            "RRULE:FREQ=DAILY;INTERVAL=350") == {}, "INTERVAL>1 不该被映射"
        assert Mapper.dida_repeat_to_zectrix("") == {}

        assert Mapper.zectrix_repeat_to_dida(
            {"repeatType": "daily"}) == "RRULE:FREQ=DAILY;INTERVAL=1"
        assert Mapper.zectrix_repeat_to_dida(
            {"repeatType": "weekly", "repeatWeekday": 1}
        ) == "RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY=MO"
        assert Mapper.zectrix_repeat_to_dida(
            {"repeatType": "none"}) is None
        return True
    except Exception as e:
        logger.error(f"重复规则映射测试失败: {str(e)}")
        return False


def _write_state(path, payload):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)


def _make_v2_fakes(dida_tasks, zectrix_todos):
    class FakeDidaAPI:
        def __init__(self):
            self.tasks = list(dida_tasks)
            self.updated = []
            self.completed = []
            self.created = []
            self.deleted = []
            # auto / true / false / unknown —— 控制 task_exists 的返回
            self.exists_answer = "auto"

        def get_tasks(self, status=0, project_ids=None,
                      start_date=None, end_date=None):
            return [t for t in self.tasks if t.get("status", 0) == status]

        def update_task(self, task_id, task_data):
            self.updated.append((task_id, dict(task_data)))
            return dict(task_data)

        def complete_task(self, project_id, task_id):
            self.completed.append(task_id)
            return {"success": True}

        def delete_task(self, project_id, task_id):
            self.deleted.append(task_id)
            self.tasks = [t for t in self.tasks if t.get("id") != task_id]
            return {"success": True}

        def task_exists(self, project_id, task_id, due_date=None):
            if self.exists_answer == "true":
                return True
            if self.exists_answer == "false":
                return False
            if self.exists_answer == "unknown":
                return None
            return any(t.get("id") == task_id for t in self.tasks)

        def create_task(self, task_data):
            self.created.append(dict(task_data))
            task = dict(task_data)
            task["id"] = "new_dida_1"
            task.setdefault("status", 0)
            self.tasks.append(task)
            return task

    class FakeZectrixAPI:
        def __init__(self):
            self.todos = [dict(t) for t in zectrix_todos]
            self.updated_payloads = []
            self.completed = []
            self.created = []
            self.deleted = []

        def get_todos(self, status=None):
            return [dict(t) for t in self.todos]

        def update_todo(self, todo_id, todo_data):
            self.updated_payloads.append((todo_id, dict(todo_data)))
            return dict(todo_data)

        def complete_todo(self, todo_id):
            self.completed.append(todo_id)
            return True

        def create_todo(self, todo_data):
            self.created.append(dict(todo_data))
            todo = dict(todo_data)
            todo["id"] = "new_z_1"
            self.todos.append(todo)
            return todo

        def delete_todo(self, todo_id):
            self.deleted.append(todo_id)
            return True

    return FakeDidaAPI(), FakeZectrixAPI()


class V2Config:
    DIDA_PROJECT_ID = "project_1"
    sync_completed = True
    sync_engine = "v2"
    dry_run = False
    conflict_prefer = "dida"
    map_repeat_to_zectrix = False
    auto_complete_missing = False
    # 测试默认不启用时间窗，行为与「全量拉取」一致；窗口另有专门用例
    sync_window_back_days = 0
    sync_window_forward_days = 0
    sync_window_max_queries = 30
    # 无日期任务默认不同步（另有专门用例覆盖打开的情况）
    sync_undated = False
    sync_deletions = False


class DeletionConfig(V2Config):
    sync_deletions = True


def test_merge_snapshots_three_way():
    """三路合并纯函数：单向、冲突、完成态"""
    from src.zectrix_sync.merge import merge_completed, merge_snapshots

    base = {"title": "旧", "content": "", "due": None,
            "priority": 0, "completed": False}

    dida_new = dict(base, title="DIDA新")
    to_zectrix, to_dida, conflicts = merge_snapshots(
        base, dida_new, dict(base))
    assert to_zectrix == {"title": "DIDA新"}, to_zectrix
    assert to_dida == {} and conflicts == []

    zectrix_new = dict(base, title="Zectrix新")
    to_zectrix, to_dida, conflicts = merge_snapshots(
        base, dict(base), zectrix_new)
    assert to_dida == {"title": "Zectrix新"}, to_dida
    assert to_zectrix == {}

    to_zectrix, to_dida, conflicts = merge_snapshots(
        base, dida_new, zectrix_new, prefer="dida")
    assert conflicts == ["title"]
    assert to_zectrix == {"title": "DIDA新"} and to_dida == {}

    assert merge_completed(
        base, dict(base, completed=True), dict(base)) is True
    assert merge_completed(
        base, dict(base), dict(base, completed=True)) is True
    return True


def test_v2_pull_only_touches_zectrix():
    """只有 DIDA 改动时，只写 Zectrix，不回写 DIDA"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "last_sync_completion_time": 100,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "旧标题", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "新标题",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "旧标题", "description": "[DIDA365:d1]",
              "completed": False, "priority": 0,
              "dueDate": None, "dueTime": None}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True

        assert any(p.get("title") == "新标题"
                   for _, p in zectrix_api.updated_payloads), "未回写 Zectrix"
        assert dida_api.updated == [], f"不该回写 DIDA: {dida_api.updated}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_v2_dry_run_writes_nothing():
    """DRY_RUN 下不调用任何写接口，也不落盘状态"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "旧标题", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        class DryRunConfig(V2Config):
            dry_run = True

        with open(tmp_path, encoding="utf-8") as f:
            state_before = f.read()

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "新标题",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "旧标题", "description": "[DIDA365:d1]",
              "completed": False, "priority": 0,
              "dueDate": None, "dueTime": None}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, DryRunConfig())
        assert sync_manager.sync() is True
        assert zectrix_api.updated_payloads == []
        assert dida_api.updated == []
        with open(tmp_path, encoding="utf-8") as f:
            assert f.read() == state_before, "DRY_RUN 不应改写状态文件"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_v2_conflict_prefers_dida():
    """两端都改同一字段时，按 CONFLICT_PREFER 裁决并计数"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "旧标题", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "DIDA版",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "Zectrix版", "description": "[DIDA365:d1]",
              "completed": False, "priority": 0,
              "dueDate": None, "dueTime": None}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True

        titles = [p.get("title") for _, p in zectrix_api.updated_payloads]
        assert "DIDA版" in titles, f"冲突未按 dida 裁决: {titles}"

        # DIDA 侧只会收到「冲突备注写进正文」，标题不应被 Zectrix 版覆盖
        dida_titles = [p.get("title") for _, p in dida_api.updated]
        assert "Zectrix版" not in dida_titles, f"冲突裁决方向反了: {dida_titles}"
        assert any("同步冲突" in (p.get("content") or "")
                   for _, p in dida_api.updated), "DIDA 正文应留下冲突备注"

        assert sync_manager.stats.conflicts == 1, \
            f"冲突计数错误: {sync_manager.stats.conflicts}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_v2_bootstrap_aligns_to_dida():
    """首次没有基线时，以 DIDA 为准对齐并建立基线"""
    original, tmp_path = _use_temp_state_file()
    try:
        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "DIDA标题",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "Zectrix标题", "description": "[DIDA365:d1]",
              "completed": False, "priority": 0,
              "dueDate": None, "dueTime": None}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True

        titles = [p.get("title") for _, p in zectrix_api.updated_payloads]
        assert titles == ["DIDA标题"], f"未按 DIDA 对齐: {titles}"

        with open(tmp_path, encoding="utf-8") as f:
            saved = json.load(f)
        assert "d1" in (saved.get("links") or {}), "基线未写入状态文件"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_v2_baseline_due_survives_json_round_trip():
    """基线里的 due 从 JSON 读回是数组，不能被误判成"两端都改了"

    这个用例专门覆盖「只有 DIDA 改了日期」：若基线 due 没还原成元组，
    Zectrix 会被误判成也改过，进而产生假冲突并跳过应有的拉取。
    """
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "有日期的任务", "content": "",
                "due": ["2026-03-20", "09:00"],
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1",
              "title": "有日期的任务", "content": "", "status": 0,
              "priority": 0, "kind": "TEXT",
              "dueDate": "2026-03-21T01:00:00+0000", "isAllDay": False}],
            [{"id": "z1", "title": "有日期的任务",
              "description": "[DIDA365:d1]", "completed": False,
              "priority": 0, "dueDate": "2026-03-20", "dueTime": "09:00"}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True

        assert sync_manager.stats.conflicts == 0, \
            f"基线日期未正确还原，产生假冲突: {sync_manager.stats.conflicts}"
        assert any(p.get("dueDate") == "2026-03-21"
                   for _, p in zectrix_api.updated_payloads), \
            f"未把 DIDA 的新日期推到 Zectrix: {zectrix_api.updated_payloads}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_no_duplicate_when_marker_write_fails():
    """新建 DIDA 任务后回写标记失败，下一轮不能再建一条

    回归点：links 必须在下发回写之前记好，且失败也要落盘，
    否则 DIDA 侧会每轮叠加一条重复任务。
    """
    original, tmp_path = _use_temp_state_file()
    try:
        dida_api, zectrix_api = _make_v2_fakes(
            [],
            [{"id": "z1", "title": "无标记待办", "description": "",
              "completed": False, "priority": 0}],
        )
        # 模拟回写 description 一直失败（超时 / 5xx）
        zectrix_api.update_todo = lambda todo_id, payload: None

        first = SyncManager(dida_api, zectrix_api, V2Config())
        assert first.sync() is False, "回写失败时本轮应判为不成功"
        assert len(dida_api.created) == 1, f"首轮应只建 1 条: {dida_api.created}"
        assert os.path.exists(tmp_path), "失败时也必须落盘，否则下轮会重复创建"

        second = SyncManager(dida_api, zectrix_api, V2Config())
        second.sync()
        assert len(dida_api.created) == 1, \
            f"第二轮重复创建了: {[t.get('title') for t in dida_api.created]}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_corrupt_state_aborts_and_keeps_backup():
    """状态文件损坏时：备份留档、本轮中止，不拿空基线覆盖设备侧"""
    original, tmp_path = _use_temp_state_file()
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            f.write("{ 这不是合法 JSON")

        dida_api, zectrix_api = _make_v2_fakes([], [])
        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())

        assert sync_manager.state.load_error, "应记录状态文件读取错误"
        assert sync_manager.sync() is False, "损坏时应中止本轮，不能继续写"
        assert zectrix_api.updated_payloads == [] and dida_api.updated == [], \
            "中止后不应有任何写入"

        directory = os.path.dirname(tmp_path)
        prefix = os.path.basename(tmp_path) + ".corrupt-"
        backups = [n for n in os.listdir(directory) if n.startswith(prefix)]
        assert backups, "坏文件应被改名备份，便于事后取证"
        for name in backups:
            os.unlink(os.path.join(directory, name))
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_conflict_keeps_loser_in_content():
    """冲突裁决后，落败值要写进两端正文，不能只留在会被清理的日志里"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "旧标题", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "DIDA版",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [{"id": "z1", "title": "Zectrix版", "description": "[DIDA365:d1]",
              "completed": False, "priority": 0,
              "dueDate": None, "dueTime": None}],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True
        assert sync_manager.stats.conflicts == 1

        zectrix_desc = "".join(
            p.get("description") or "" for _, p in zectrix_api.updated_payloads)
        dida_content = "".join(
            p.get("content") or "" for _, p in dida_api.updated)

        assert "同步冲突" in zectrix_desc, f"Zectrix 正文没留下冲突备注: {zectrix_desc}"
        assert "Zectrix版" in zectrix_desc, "落败的 Zectrix 标题没被记录"
        assert "同步冲突" in dida_content, f"DIDA 正文没留下冲突备注: {dida_content}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_deletion_off_by_default():
    """默认不传播删除：设备侧删了，DIDA 任务不该被动"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "会被重建成待办", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1",
              "title": "会被重建成待办", "content": "", "status": 0,
              "priority": 0, "kind": "TEXT"}],
            [],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, V2Config())
        assert sync_manager.sync() is True
        assert dida_api.deleted == [], "关闭时不该删 DIDA 任务"
        assert len(zectrix_api.created) == 1, "关闭时应保持旧行为：重新建成待办"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_deletion_zectrix_to_dida():
    """开启删除传播：设备侧删了且 DIDA 没改过 -> 删 DIDA"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "要删的任务", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "要删的任务",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, DeletionConfig())
        assert sync_manager.sync() is True
        assert dida_api.deleted == ["d1"], f"未删除 DIDA 任务: {dida_api.deleted}"
        assert sync_manager.stats.deleted_dida == 1
        assert not sync_manager.state.get_link("d1"), "删除后应丢弃关联"

        with open(tmp_path, encoding="utf-8") as f:
            assert "d1" not in (json.load(f).get("links") or {})
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_deletion_keeps_changed_side():
    """一端删除、另一端改过：改动方胜，不删"""
    original, tmp_path = _use_temp_state_file()
    try:
        _write_state(tmp_path, {
            "version": 3,
            "seen_dida_ids": {"d1": "project_1"},
            "links": {"d1": {"zectrix_id": "z1", "baseline": {
                "title": "旧标题", "content": "", "due": None,
                "priority": 0, "completed": False}}},
        })

        dida_api, zectrix_api = _make_v2_fakes(
            [{"id": "d1", "projectId": "project_1", "title": "DIDA改过",
              "content": "", "status": 0, "priority": 0, "kind": "TEXT"}],
            [],
        )

        sync_manager = SyncManager(dida_api, zectrix_api, DeletionConfig())
        assert sync_manager.sync() is True
        assert dida_api.deleted == [], "DIDA 侧改过就不该删"
        titles = [p.get("title") for p in zectrix_api.created]
        assert titles == ["DIDA改过"], f"应以改动方为准重建: {titles}"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_deletion_dida_to_zectrix_requires_confirmation():
    """DIDA 侧找不到任务时，必须按 id 确认已成 404 才删设备侧"""
    original, tmp_path = _use_temp_state_file()
    try:
        def build(exists_answer):
            _write_state(tmp_path, {
                "version": 3,
                "seen_dida_ids": {"d1": "project_1"},
                "links": {"d1": {"zectrix_id": "z1", "baseline": {
                    "title": "滴答删掉了", "content": "", "due": None,
                    "priority": 0, "completed": False}}},
            })
            dida_api, zectrix_api = _make_v2_fakes(
                [],
                [{"id": "z1", "title": "滴答删掉了",
                  "description": "[DIDA365:d1]", "completed": False,
                  "priority": 0, "dueDate": None, "dueTime": None}],
            )
            dida_api.exists_answer = exists_answer
            return dida_api, zectrix_api

        # 1) 确认已删除 -> 删设备侧待办
        dida_api, zectrix_api = build("false")
        assert SyncManager(dida_api, zectrix_api, DeletionConfig()).sync() is True
        assert zectrix_api.deleted == ["z1"], \
            f"应删除设备侧待办: {zectrix_api.deleted}"

        # 2) 查询失败（无法判断）-> 保持原状
        dida_api, zectrix_api = build("unknown")
        assert SyncManager(dida_api, zectrix_api, DeletionConfig()).sync() is True
        assert zectrix_api.deleted == [], "无法确认时不能删"

        # 3) 任务还在（只是被 200 条上限挤出）-> 保持原状
        dida_api, zectrix_api = build("true")
        assert SyncManager(dida_api, zectrix_api, DeletionConfig()).sync() is True
        assert zectrix_api.deleted == [], "任务还在时不能删"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_window_bounds_and_slices():
    """默认配置下窗口是「往前 366 天 ~ 往后 365 天」，按月切分边界正确"""
    from datetime import datetime, timedelta, timezone
    from src.zectrix_sync.syncer_v2 import compute_window

    tz = timezone(timedelta(hours=8))
    now = datetime(2026, 12, 1, 12, 0, tzinfo=tz)
    start, end = compute_window(366, 365, now=now)
    assert start.strftime("%Y-%m-%d %H:%M:%S") == "2025-11-30 00:00:00", start
    assert end.strftime("%Y-%m-%d %H:%M:%S") == "2027-12-01 23:59:59", end

    # 两个方向都关掉 → 不限窗口
    assert compute_window(0, 0, now=now) is None

    # 只开后向窗口也合法（往前看，不设未来上限）
    start, end = compute_window(30, 0, now=now)
    assert start.strftime("%Y-%m-%d") == "2026-11-01", start
    assert end.strftime("%Y-%m-%d") == "2026-12-01", end
    return True


def test_window_pushed_to_query():
    """窗口条件下发给 filter；无日期任务默认不拉，开关打开才补查"""
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    calls = []

    class FakeDida:
        def get_tasks(self, status=0, project_ids=None,
                      start_date=None, end_date=None):
            calls.append((status, start_date, end_date))
            if start_date:
                # 日期窗口只会返回「有 dueDate 且在范围内」的任务
                return [{"id": "in_1", "projectId": "p", "title": "窗口内",
                         "status": status, "kind": "TEXT", "priority": 0}]
            return [
                {"id": "in_1", "projectId": "p", "title": "窗口内",
                 "status": status, "kind": "TEXT", "priority": 0},
                {"id": "undated_1", "projectId": "p", "title": "无日期任务",
                 "status": status, "kind": "TEXT", "priority": 0},
            ]

    class WindowConfig(V2Config):
        sync_window_back_days = 366
        sync_window_forward_days = 365

    service = SyncV2(FakeDida(), None, WindowConfig(), None)
    service.bounds = (datetime(2025, 11, 30, tzinfo=tz),
                      datetime(2027, 12, 1, 23, 59, 59, tzinfo=tz))

    # 默认：只发窗口查询，无日期任务不进来
    tasks = service._fetch_dida(0)
    assert {t.get("id") for t in tasks} == {"in_1"}, tasks
    assert len(calls) == 1, f"无日期默认不同步，不该再发补查: {calls}"
    assert calls[0][1:] == ("2025-11-30T00:00:00+0800",
                            "2027-12-01T23:59:59+0800"), calls[0]

    # 打开 SYNC_UNDATED 后补一次无窗口查询，把无日期任务捡回来
    calls.clear()

    class UndatedConfig(WindowConfig):
        sync_undated = True

    service = SyncV2(FakeDida(), None, UndatedConfig(), None)
    service.bounds = (datetime(2025, 11, 30, tzinfo=tz),
                      datetime(2027, 12, 1, 23, 59, 59, tzinfo=tz))
    tasks = service._fetch_dida(0)
    assert {t.get("id") for t in tasks} == {"in_1", "undated_1"}, tasks
    assert len(calls) == 2 and calls[1][1] is None, calls

    # 关掉窗口时退回一次全量查询（无日期自然也包含在内）
    calls.clear()

    class NoWindowConfig(V2Config):
        sync_window_back_days = 0
        sync_window_forward_days = 0

    service = SyncV2(FakeDida(), None, NoWindowConfig(), None)
    service._fetch_dida(0)
    assert len(calls) == 1 and calls[0][1] is None, calls
    return True


def test_out_of_scope_todo_not_pushed():
    """日期超窗 / 无日期的设备侧待办都不推到滴答，也不计入待确认"""
    original, tmp_path = _use_temp_state_file()
    try:
        from datetime import datetime, timedelta, timezone

        tz = timezone(timedelta(hours=8))

        class WindowConfig(V2Config):
            sync_window_back_days = 366
            sync_window_forward_days = 365

        dida_api, zectrix_api = _make_v2_fakes([], [
            {"id": 1, "title": "两年前的老任务", "description": "",
             "completed": False, "priority": 0, "dueDate": "2020-01-01"},
            {"id": 2, "title": "无日期任务", "description": "",
             "completed": False, "priority": 0},
            {"id": 3, "title": "近期任务", "description": "",
             "completed": False, "priority": 0, "dueDate": "2026-06-01"},
        ])
        zectrix_api.created.clear()

        from src.zectrix_sync.state import SyncState

        service = SyncV2(dida_api, zectrix_api, WindowConfig(),
                         SyncState(tmp_path))
        service.bounds = (datetime(2025, 11, 30, tzinfo=tz),
                          datetime(2027, 12, 1, 23, 59, 59, tzinfo=tz))
        stats = service.run()

        titles = [p.get("title") for p in dida_api.created]
        assert titles == ["近期任务"], f"范围外的任务被推到了滴答: {titles}"
        assert stats.out_of_scope == 2, f"范围外计数错误: {stats.out_of_scope}"
        assert stats.orphan == 0, "范围外不该算成待确认"
        return True
    finally:
        _restore_state_file(original, tmp_path)


def test_window_segments_when_query_capped():
    """窗口查询触顶 200 条时二分补拉；未触顶则不多发请求"""
    from datetime import datetime, timedelta, timezone

    tz = timezone(timedelta(hours=8))
    start = datetime(2025, 11, 30, tzinfo=tz)
    end = datetime(2027, 12, 1, 23, 59, 59, tzinfo=tz)
    calls = []

    class CappedFake:
        """跨度 >= 300 天的区间都触顶，模拟「两年内塞满 200+ 条」"""

        def get_tasks(self, status=0, project_ids=None,
                      start_date=None, end_date=None):
            calls.append(start_date)
            if start_date is None:
                return [{"id": "undated_1", "title": "无日期", "status": status}]
            s = datetime.strptime(start_date, "%Y-%m-%dT%H:%M:%S%z")
            e = datetime.strptime(end_date, "%Y-%m-%dT%H:%M:%S%z")
            if (e - s).days >= 300:
                return [{"id": f"full{i}", "title": "满",
                         "status": status} for i in range(200)]
            return [{"id": f"leaf{s:%Y%m%d}", "title": "叶", "status": status},
                    {"id": f"leaf2_{s:%Y%m%d}", "title": "叶", "status": status}]

    class WindowConfig(V2Config):
        sync_window_back_days = 366
        sync_window_forward_days = 365
        sync_window_max_queries = 40

    service = SyncV2(CappedFake(), None, WindowConfig(), None)
    service.bounds = (start, end)
    tasks = service._fetch_dida(0)

    # 整窗(1) → 2 个半年(2) → 4 个季度(4)，季度不触顶后停止
    # （无日期任务默认不同步，所以不再有末尾那次无窗口补查）
    assert len(calls) == 1 + 2 + 4, f"二分补拉次数不符预期: {len(calls)}"
    assert len(tasks) == 200 + 4 * 2, f"分段结果未合并: {len(tasks)}"
    assert calls[-1] is not None, "不该再发无窗口补查"

    # 未触顶时不发补拉请求
    calls.clear()

    class SmallFake:
        def get_tasks(self, status=0, project_ids=None,
                      start_date=None, end_date=None):
            calls.append(start_date)
            if start_date is None:
                return []
            return [{"id": "only", "title": "只有一条", "status": status}]

    service = SyncV2(SmallFake(), None, WindowConfig(), None)
    service.bounds = (start, end)
    assert len(service._fetch_dida(0)) == 1
    assert len(calls) == 1, f"未触顶不该补拉: {calls}"
    return True


def test_task_exists_uses_filter_not_get():
    """确认删除必须用 filter 精确查：GET 对已删任务仍返回 200"""
    from src.zectrix_sync.dida_api import DidaAPI

    api = DidaAPI.__new__(DidaAPI)   # 绕过构造函数，避免真实网络
    calls = []

    def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs.get("json")))
        return [{"id": "t1", "dueDate": "2026-12-15T16:00:00.000+0000"}]

    api._request = fake_request
    assert api.task_exists("p1", "t1", "2026-12-16") is True
    method, path, payload = calls[0]
    assert (method, path) == ("POST", "/task/filter"), (method, path)
    assert payload["projectIds"] == ["p1"], payload
    assert payload["status"] == [0, 2], "完成态任务也要能查到"
    assert payload["startDate"].startswith("2026-12-14"), payload
    assert payload["endDate"].startswith("2026-12-18"), payload

    # 已删任务不会出现在 filter 结果里 → False
    api._request = lambda *a, **k: []
    assert api.task_exists("p1", "t1", "2026-12-16") is False

    # 没有日期：无法界定窗口，必须回 None 且不发请求（调用方保持原状）
    calls.clear()
    api._request = fake_request
    assert api.task_exists("p1", "t1") is None
    assert api.task_exists("p1", "t1", "") is None
    assert calls == [], f"无日期不该发请求: {calls}"

    # 窗口内触顶 200 条：无法确认，返回 None
    api._request = lambda *a, **k: [{"id": f"x{i}"} for i in range(200)]
    assert api.task_exists("p1", "t1", "2026-12-16") is None

    # 查询异常：返回 None，绝不能当成「已删除」
    def boom(*a, **k):
        raise RuntimeError("network down")

    api._request = boom
    assert api.task_exists("p1", "t1", "2026-12-16") is None
    return True


def main():
    """运行所有测试"""
    logger.info("开始测试...")

    # 测试配置
    config_test = test_config()

    # 测试数据映射
    mapper_test = test_mapper()

    # 测试新建任务后的关联回写
    link_backfill_test = test_backfill_zectrix_link_after_creating_dida_task()

    # 测试跨次运行的反向同步防护
    reverse_sync_test = test_no_reverse_sync_after_dida_to_zectrix()

    # 测试四字段指纹不变时跳过更新
    fingerprint_skip_test = test_skip_update_when_fingerprint_unchanged()

    # 测试同步时通过 status=0 获取 DIDA 未完成任务
    unfinished_filter_test = test_sync_loads_unfinished_dida_tasks_via_status_filter()

    # 测试规则2：DIDA 已完成联动完成 Zectrix
    dida_complete_linkage_test = test_complete_linkage_from_dida_to_zectrix()

    # 测试规则3：重复任务在 Zectrix 已完成时仅删除 Zectrix
    repeating_delete_test = test_delete_zectrix_when_repeating_task_completed()

    # 测试只同步 TEXT 和 CHECKLIST
    note_kind_filter_test = test_skip_note_kind_tasks()

    # 测试任务日志中英混排视觉对齐
    task_log_alignment_test = test_task_log_visual_alignment()

    # 测试完成态联动日志包含任务标题
    complete_linkage_log_title_test = test_complete_linkage_log_includes_title()

    # 测试 DIDA 侧找不到任务时默认不误标完成、也不重复新建
    orphan_task_test = test_orphan_task_is_not_completed_nor_recreated()

    # 测试显式开启开关后才允许自动完成孤儿任务
    orphan_autocomplete_test = test_orphan_task_completed_when_explicitly_enabled()

    # 测试全天任务时区换算与 isAllDay 回写
    all_day_test = test_mapper_all_day_uses_local_midnight()

    # 测试带时间任务与 00:00 的保留
    timed_task_test = test_mapper_timed_task_and_midnight()

    # 测试重复规则双向映射
    repeat_rule_test = test_repeat_rule_mapping()

    # v2 三路合并：纯函数、单向、dry-run、冲突、首次建基线
    merge_test = test_merge_snapshots_three_way()
    v2_pull_test = test_v2_pull_only_touches_zectrix()
    v2_dry_run_test = test_v2_dry_run_writes_nothing()
    v2_conflict_test = test_v2_conflict_prefers_dida()
    v2_bootstrap_test = test_v2_bootstrap_aligns_to_dida()
    v2_due_baseline_test = test_v2_baseline_due_survives_json_round_trip()

    # 回写标记失败时不能重复创建任务
    no_dup_test = test_no_duplicate_when_marker_write_fails()

    # 状态文件损坏时中止并备份
    corrupt_state_test = test_corrupt_state_aborts_and_keeps_backup()

    # 冲突落败值要落进正文
    conflict_note_test = test_conflict_keeps_loser_in_content()

    # 删除传播：默认关、设备删→滴答删、改方胜、滴答删需 404 确认
    deletion_off_test = test_deletion_off_by_default()
    deletion_z2d_test = test_deletion_zectrix_to_dida()
    deletion_keep_test = test_deletion_keeps_changed_side()
    deletion_d2z_test = test_deletion_dida_to_zectrix_requires_confirmation()

    # 已完成列表触顶时按月份窗口补拉
    # 同步时间窗：条件下发到查询、无日期补查、窗口外跳过、触顶分段
    window_bounds_test = test_window_bounds_and_slices()
    window_query_test = test_window_pushed_to_query()
    window_skip_test = test_out_of_scope_todo_not_pushed()
    window_segment_test = test_window_segments_when_query_capped()

    # 删除确认必须走 filter（GET 对已删任务仍返回 200）
    task_exists_test = test_task_exists_uses_filter_not_get()

    if mapper_test and link_backfill_test and reverse_sync_test and fingerprint_skip_test and unfinished_filter_test and dida_complete_linkage_test and repeating_delete_test and note_kind_filter_test and task_log_alignment_test and complete_linkage_log_title_test and orphan_task_test and orphan_autocomplete_test and all_day_test and timed_task_test and repeat_rule_test and merge_test and v2_pull_test and v2_dry_run_test and v2_conflict_test and v2_bootstrap_test and v2_due_baseline_test and no_dup_test and corrupt_state_test and conflict_note_test and deletion_off_test and deletion_z2d_test and deletion_keep_test and deletion_d2z_test and window_bounds_test and window_query_test and window_skip_test and window_segment_test and task_exists_test:
        logger.info("所有测试通过！")
    else:
        logger.error("测试失败！")


if __name__ == "__main__":
    main()
