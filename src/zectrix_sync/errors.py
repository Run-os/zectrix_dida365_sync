class SyncAborted(Exception):
    """本轮同步无法安全继续，此时不允许推进同步屏障"""
    pass


class AuthError(Exception):
    """认证/授权失败：不应重试，需要中止本轮同步"""
    pass
