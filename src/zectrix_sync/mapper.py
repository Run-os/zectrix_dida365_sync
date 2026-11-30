import re
from datetime import datetime

import pytz

# 设备与账号统一按北京时间解释墙钟时间
_LOCAL_TZ_NAME = "Asia/Shanghai"

# Zectrix repeatWeekday: 0=周日, 1=周一 ... 6=周六
_RRULE_WEEKDAY_TO_ZECTRIX = {
    "SU": 0,
    "MO": 1,
    "TU": 2,
    "WE": 3,
    "TH": 4,
    "FR": 5,
    "SA": 6,
}
_ZECTRIX_WEEKDAY_TO_RRULE = {
    value: key for key, value in _RRULE_WEEKDAY_TO_ZECTRIX.items()
}


def _to_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class Mapper:
    @staticmethod
    def _parse_dida_datetime(date_str):
        """解析DIDA日期字符串，兼容Z和+0000等时区格式"""
        if not date_str:
            return None

        normalized = str(date_str).strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"

        # 将 +0800 / -0500 规范为 +08:00 / -05:00
        tz_match = re.search(r"([+-]\d{2})(\d{2})$", normalized)
        if tz_match:
            normalized = normalized[:-5] + \
                tz_match.group(1) + ":" + tz_match.group(2)

        try:
            return datetime.fromisoformat(normalized)
        except ValueError:
            return None

    @staticmethod
    def _get_tz(name=None):
        """取时区对象，非法名称回退到北京时间"""
        try:
            return pytz.timezone(name or _LOCAL_TZ_NAME)
        except Exception:
            return pytz.timezone(_LOCAL_TZ_NAME)

    @staticmethod
    def _to_utc_iso(dt_local):
        """本地墙钟时间 -> DIDA 要求的 UTC ISO 字符串"""
        dt_utc = dt_local.astimezone(pytz.utc)
        return dt_utc.isoformat().replace("+00:00", "Z")

    # ------------------------------------------------------------------
    # DIDA365 -> Zectrix
    # ------------------------------------------------------------------
    @staticmethod
    def dida_to_zectrix(dida_task, include_repeat=False):
        """将DIDA365任务转换为Zectrix待办

        Args:
            include_repeat: 是否把 repeatFlag 转成 Zectrix 的重复字段。
                默认关闭：Zectrix 侧改用「删除旧周期 + 重新同步」的策略，
                若同时写入重复规则，设备端和 DIDA 会各生成一套周期任务。
        """
        dida_id = dida_task.get("id")

        title = dida_task.get("title", "")
        content = dida_task.get("content", "")

        # 转换截止日期和时间
        due_date = None
        due_time = None
        dida_due_date = dida_task.get("dueDate")
        dida_start_date = dida_task.get("startDate")
        # 当DIDA任务的startDate和dueDate都为空时，Zectrix的dueDate/dueTime 也为空
        if not dida_due_date and not dida_start_date:
            due_date = None
            due_time = None
        elif dida_due_date:
            dt = Mapper._parse_dida_datetime(dida_due_date)
            if dt:
                local_tz = Mapper._get_tz()
                dt_local = dt.astimezone(
                    local_tz) if dt.tzinfo else local_tz.localize(dt)

                due_date = dt_local.strftime("%Y-%m-%d")

                is_all_day = dida_task.get("isAllDay")
                if is_all_day is None:
                    # 老数据没有 isAllDay 字段时，用 00:00 作为兜底判断
                    is_all_day = dt_local.hour == 0 and dt_local.minute == 0
                # 全天任务只用 dueDate 表达；有具体时间的任务保留 00:00 也照常输出
                if not is_all_day:
                    due_time = dt_local.strftime("%H:%M")

        priority = Mapper.map_priority(dida_task.get("priority", 0))
        status = 1 if dida_task.get("status", 0) == 2 else 0
        completed = status == 1

        # 构建描述，包含DIDA365任务ID
        description = content
        if dida_id:
            if description:
                description += f" [DIDA365:{dida_id}]"
            else:
                description = f"[DIDA365:{dida_id}]"

        result = {
            "title": title,
            "description": description,
            "dueDate": due_date,
            "dueTime": due_time,
            "priority": priority,
            "status": status,
            "completed": completed,
        }

        if include_repeat:
            result.update(Mapper.dida_repeat_to_zectrix(
                dida_task.get("repeatFlag")))

        return result

    # ------------------------------------------------------------------
    # Zectrix -> DIDA365
    # ------------------------------------------------------------------
    @staticmethod
    def due_to_dida_fields(due_date, due_time):
        """(dueDate, dueTime) -> DIDA 的时间字段

        只有日期时视为全天任务，写成「北京时间 0 点」对应的 UTC 时刻；
        有具体时间则写成对应时刻。日期为空时返回空 dict，由调用方决定是否清空。
        """
        local_tz = Mapper._get_tz(_LOCAL_TZ_NAME)

        if due_date and due_time:
            dt = datetime.strptime(
                f"{due_date} {due_time}", "%Y-%m-%d %H:%M")
            value = Mapper._to_utc_iso(local_tz.localize(dt))
            is_all_day = False
        elif due_date:
            dt = datetime.strptime(str(due_date), "%Y-%m-%d")
            value = Mapper._to_utc_iso(local_tz.localize(dt))
            is_all_day = True
        else:
            return {}

        return {
            "dueDate": value,
            "startDate": value,
            "isAllDay": is_all_day,
            "timeZone": _LOCAL_TZ_NAME,
        }

    @staticmethod
    def zectrix_to_dida(zectrix_todo):
        """将Zectrix待办转换为DIDA365任务

        时间按北京时间墙钟解释后换算成 UTC；全天任务（只有日期）显式写
        isAllDay=True，并把 timeZone 固定为北京时间，保证 DIDA 侧显示的
        日期与设备一致。
        """
        description = zectrix_todo.get("description", "")
        dida_id = Mapper.extract_dida_id(description)
        content = Mapper.remove_dida_id(description)
        title = zectrix_todo.get("title", "")

        due_fields = Mapper.due_to_dida_fields(
            zectrix_todo.get("dueDate"), zectrix_todo.get("dueTime"))

        priority = Mapper.reverse_map_priority(zectrix_todo.get("priority", 0))

        result = {
            "id": dida_id,
            "title": title,
            "content": content,
            "priority": priority,
        }

        # 只有存在日期时才写时间字段；清空日期由同步层显式传 null 处理
        if due_fields:
            result.update(due_fields)

        return result

    # ------------------------------------------------------------------
    # 优先级
    # ------------------------------------------------------------------
    @staticmethod
    def map_priority(dida_priority):
        """映射DIDA365优先级到Zectrix优先级"""
        priority_map = {
            0: 0,  # 无 -> 普通
            1: 0,  # 低 -> 普通
            3: 1,  # 中 -> 重要
            5: 2   # 高 -> 紧急
        }
        return priority_map.get(dida_priority, 0)

    @staticmethod
    def reverse_map_priority(zectrix_priority):
        """映射Zectrix优先级到DIDA365优先级"""
        priority_map = {
            0: 0,  # 普通 -> 无
            1: 3,  # 重要 -> 中
            2: 5   # 紧急 -> 高
        }
        return priority_map.get(zectrix_priority, 0)

    # ------------------------------------------------------------------
    # 重复规则
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_rrule(repeat_flag):
        """把 RRULE 字符串解析成 dict，失败返回空 dict"""
        text = str(repeat_flag or "").strip()
        if not text:
            return {}
        text = re.sub(r"^RRULE:", "", text, flags=re.IGNORECASE)
        parts = {}
        for chunk in text.split(";"):
            if "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            parts[key.strip().upper()] = value.strip().upper()
        return parts

    @staticmethod
    def dida_repeat_to_zectrix(repeat_flag):
        """RRULE -> Zectrix 重复字段；无法表达时返回空 dict

        Zectrix 只支持 daily/weekly/monthly/yearly 四种固定周期，
        INTERVAL 不为 1 的规则（如每 350 天）无法表达，直接放弃映射。
        """
        parts = Mapper._parse_rrule(repeat_flag)
        freq = parts.get("FREQ")
        interval = parts.get("INTERVAL", "1")
        if not freq or interval not in ("1", ""):
            return {}

        if freq == "DAILY":
            return {"repeatType": "daily"}

        if freq == "WEEKLY":
            first_day = parts.get("BYDAY", "").split(",")[0].strip()
            weekday = _RRULE_WEEKDAY_TO_ZECTRIX.get(first_day)
            if weekday is None:
                return {}
            return {"repeatType": "weekly", "repeatWeekday": weekday}

        if freq == "MONTHLY":
            day = _to_int(parts.get("BYMONTHDAY"))
            if not day:
                return {}
            return {"repeatType": "monthly", "repeatDay": day}

        if freq == "YEARLY":
            month = _to_int(parts.get("BYMONTH"))
            day = _to_int(parts.get("BYMONTHDAY"))
            if not month or not day:
                return {}
            return {
                "repeatType": "yearly",
                "repeatMonth": month,
                "repeatDay": day,
            }

        return {}

    @staticmethod
    def zectrix_repeat_to_dida(zectrix_todo):
        """Zectrix 重复字段 -> RRULE 字符串；无有效规则返回 None"""
        repeat_type = str(zectrix_todo.get("repeatType") or "").strip().lower()
        if repeat_type in ("", "none"):
            return None

        if repeat_type == "daily":
            return "RRULE:FREQ=DAILY;INTERVAL=1"

        if repeat_type == "weekly":
            weekday = _ZECTRIX_WEEKDAY_TO_RRULE.get(
                _to_int(zectrix_todo.get("repeatWeekday")))
            if weekday is None:
                return None
            return f"RRULE:FREQ=WEEKLY;INTERVAL=1;BYDAY={weekday}"

        if repeat_type == "monthly":
            day = _to_int(zectrix_todo.get("repeatDay"))
            if not day:
                return None
            return f"RRULE:FREQ=MONTHLY;INTERVAL=1;BYMONTHDAY={day}"

        if repeat_type == "yearly":
            month = _to_int(zectrix_todo.get("repeatMonth"))
            day = _to_int(zectrix_todo.get("repeatDay"))
            if not month or not day:
                return None
            return (
                f"RRULE:FREQ=YEARLY;INTERVAL=1;BYMONTH={month};"
                f"BYMONTHDAY={day}"
            )

        return None

    # ------------------------------------------------------------------
    # 关联标记
    # ------------------------------------------------------------------
    @staticmethod
    def extract_dida_id(description):
        """从描述中提取DIDA365任务ID"""
        if not description:
            return None
        match = re.search(r"\[DIDA365:(.*?)\]", description)
        if match:
            return match.group(1)
        return None

    @staticmethod
    def remove_dida_id(description):
        """从描述中移除DIDA365任务ID"""
        if not description:
            return ""
        return re.sub(r"\s*\[DIDA365:.*?\]\s*", "", description).strip()
