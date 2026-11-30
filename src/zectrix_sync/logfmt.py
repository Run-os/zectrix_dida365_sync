import unicodedata

TASK_NAME_WIDTH = 40


def display_width(text):
    """按终端显示宽度计算文本长度：中文等宽字符=2，英文等窄字符=1"""
    total = 0
    for ch in str(text or ""):
        if unicodedata.combining(ch):
            continue
        total += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return total


def fit_display_width(text, target_width):
    """裁剪并补空格到指定显示宽度，保证状态列垂直对齐"""
    value = str(text or "")
    if target_width <= 0:
        return ""

    if display_width(value) > target_width:
        suffix = "..."
        suffix_width = display_width(suffix)
        kept = []
        used_width = 0
        for ch in value:
            ch_width = display_width(ch)
            if used_width + ch_width + suffix_width > target_width:
                break
            kept.append(ch)
            used_width += ch_width
        value = "".join(kept) + suffix

    pad_size = max(0, target_width - display_width(value))
    return value + (" " * pad_size)


def format_task_log(task_name, status_msg):
    fitted_name = fit_display_width(task_name, TASK_NAME_WIDTH)
    return f"任务：{fitted_name} 状态：{status_msg}"
