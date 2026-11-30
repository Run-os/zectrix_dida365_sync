"""三路合并的纯函数层

不依赖网络与状态文件，便于单测。所有快照都是同一套字段与口径：

    {"title": str, "content": str, "due": (date, time) | None,
     "priority": int, "completed": bool}

判断依据是「本端现状 vs 基线」：谁偏离基线谁就是改动方。
"""

from .mapper import Mapper

# 参与三路比对的字段（due 是 (dueDate, dueTime) 复合字段，必须成对写入）
FIELDS = ("title", "content", "due", "priority")


def _norm_text(value):
    if value is None:
        return ""
    return str(value).strip()


def _norm_due(date_value, time_value):
    date_text = _norm_text(date_value)
    if not date_text:
        return None
    return (date_text, _norm_text(time_value) or None)


def zectrix_snapshot(todo):
    """把 Zectrix 待办归一成快照"""
    return {
        "title": _norm_text(todo.get("title")),
        "content": Mapper.remove_dida_id(todo.get("description") or ""),
        "due": _norm_due(todo.get("dueDate"), todo.get("dueTime")),
        "priority": int(todo.get("priority") or 0),
        "completed": bool(todo.get("completed")),
    }


def dida_snapshot(task):
    """把 DIDA 任务归一成同一套快照口径"""
    mapped = Mapper.dida_to_zectrix(task)
    return {
        "title": _norm_text(mapped.get("title")),
        "content": Mapper.remove_dida_id(mapped.get("description") or ""),
        "due": _norm_due(mapped.get("dueDate"), mapped.get("dueTime")),
        "priority": int(mapped.get("priority") or 0),
        "completed": bool(mapped.get("completed")),
    }


def snapshot_diff(before, after):
    """返回发生变化的字段名集合"""
    return {field for field in FIELDS if before.get(field) != after.get(field)}


def merge_snapshots(baseline, dida, zectrix, prefer="dida"):
    """三路合并字段

    Returns:
        (to_zectrix, to_dida, conflicts)
        to_zectrix / to_dida 只包含需要写入的字段；conflicts 是两端都改过的字段名。
    """
    to_zectrix = {}
    to_dida = {}
    conflicts = []

    for field in FIELDS:
        base_value = baseline.get(field)
        dida_value = dida.get(field)
        zectrix_value = zectrix.get(field)

        if dida_value == zectrix_value:
            # 两端已一致，无论谁改的都不用动
            continue

        dida_changed = dida_value != base_value
        zectrix_changed = zectrix_value != base_value

        if dida_changed and zectrix_changed:
            # 两端都改了且结果不同：按偏好裁决，并记录冲突
            conflicts.append(field)
            if prefer == "zectrix":
                to_dida[field] = zectrix_value
            else:
                to_zectrix[field] = dida_value
        elif dida_changed:
            to_zectrix[field] = dida_value
        elif zectrix_changed:
            to_dida[field] = zectrix_value
        else:
            # 两端都没偏离基线却又不相等：基线本身异常，按偏好收敛
            if prefer == "zectrix":
                to_dida[field] = zectrix_value
            else:
                to_zectrix[field] = dida_value

    return to_zectrix, to_dida, conflicts


def merge_completed(baseline, dida, zectrix, prefer="dida"):
    """合并完成态

    与字段不同，完成态是单值语义，用「谁偏离基线」判断方向：
    DIDA 完成 -> Zectrix 完成；Zectrix 完成 -> DIDA 完成；
    两端都改则按偏好。两端都没改时保持 DIDA 现状。
    """
    base_value = bool(baseline.get("completed"))
    dida_value = bool(dida.get("completed"))
    zectrix_value = bool(zectrix.get("completed"))

    dida_changed = dida_value != base_value
    zectrix_changed = zectrix_value != base_value

    if dida_changed and not zectrix_changed:
        return dida_value
    if zectrix_changed and not dida_changed:
        return zectrix_value
    if dida_changed and zectrix_changed and dida_value != zectrix_value:
        return dida_value if prefer == "dida" else zectrix_value
    return dida_value


def apply_changes(snapshot, changes):
    """在快照上叠加改动，得到合并后的目标快照"""
    result = dict(snapshot)
    result.update(changes)
    return result
