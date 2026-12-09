"""已发布数据版本的审计状态，兼容保留的旧报告。"""

from enum import StrEnum


class AuditStatus(StrEnum):
    """说明这一版数据是否完成并通过审计。"""

    PENDING = "pending"
    PASSED = "passed"
    FAILED = "failed"


def audit_status(value: str | None) -> AuditStatus:
    """把缺少报告和旧失败值映射到当前合同，拒绝无法解释的状态。"""
    if value is None:
        return AuditStatus.PENDING
    if value == "needs_review":
        return AuditStatus.FAILED
    return AuditStatus(value)
