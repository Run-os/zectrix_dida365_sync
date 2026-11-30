from dataclasses import dataclass


@dataclass
class SyncStats:
    """单轮同步的计数，用于汇总日志与退出码判定"""
    created_zectrix: int = 0
    created_dida: int = 0
    updated_zectrix: int = 0
    updated_dida: int = 0
    completed_linked: int = 0
    deleted_zectrix: int = 0
    skipped: int = 0
    orphan: int = 0
    conflicts: int = 0
    failed: int = 0

    def as_text(self):
        parts = [
            f"新建Zectrix {self.created_zectrix}",
            f"新建DIDA {self.created_dida}",
            f"更新Zectrix {self.updated_zectrix}",
            f"更新DIDA {self.updated_dida}",
            f"完成联动 {self.completed_linked}",
            f"删除Zectrix {self.deleted_zectrix}",
            f"跳过 {self.skipped}",
            f"待确认 {self.orphan}",
            f"冲突 {self.conflicts}",
            f"失败 {self.failed}",
        ]
        return " / ".join(parts)
