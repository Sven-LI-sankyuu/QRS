"""市场和基准维护共同的阶段合同。"""

from enum import StrEnum


class MaintenancePhase(StrEnum):
    """一次明确配置的数据维护过程当前所处的阶段。"""

    READY = "ready"
    REFRESHING = "refreshing"
    WAITING_FOR_DATA = "waiting_for_data"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"
