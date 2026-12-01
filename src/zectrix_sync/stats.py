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
    deleted_dida: int = 0
    skipped: int = 0
    orphan: int = 0
    conflicts: int = 0
    failed: int = 0
    # 不在同步范围内（超出时间窗 / 无日期）被主动跳过的设备侧待办
    out_of_scope: int = 0
    # DRY-RUN 下被拦下的写操作数（此时两端数据实际未变）
    planned: int = 0

    @property
    def changed(self):
        """真正改变了两端数据的任务数（不含跳过/待确认/冲突）"""
        return (self.created_zectrix + self.created_dida
                + self.updated_zectrix + self.updated_dida
                + self.completed_linked + self.deleted_zectrix
                + self.deleted_dida)

    def as_text(self):
        """完整明细，含 0 值项，便于排查时逐项核对"""
        parts = [
            f"新建 Zectrix {self.created_zectrix}",
            f"新建 DIDA365 {self.created_dida}",
            f"更新 Zectrix {self.updated_zectrix}",
            f"更新 DIDA365 {self.updated_dida}",
            f"完成联动 {self.completed_linked}",
            f"删除 Zectrix {self.deleted_zectrix}",
            f"删除 DIDA365 {self.deleted_dida}",
            f"跳过 {self.skipped}",
            f"范围外 {self.out_of_scope}",
            f"待确认 {self.orphan}",
            f"冲突 {self.conflicts}",
            f"失败 {self.failed}",
        ]
        return " · ".join(parts)

    def as_summary(self):
        """一行结论：无变更时不必铺开 10 个 0，有异常才展开明细"""
        if self.planned:
            return (f"拟变更 {self.planned} 项（DRY-RUN 未写入），"
                    f"跳过 {self.skipped} 项")
        if not (self.changed or self.orphan or self.conflicts or self.failed):
            text = f"无变更，跳过 {self.skipped} 项"
            if self.out_of_scope:
                text += f"，范围外 {self.out_of_scope} 项"
            return text
        return self.as_text()
