"""定义部署显式执行权限。"""

from pydantic import BaseModel, ConfigDict


class ExecutionPolicy(BaseModel):
    """发布显式声明下单授权和交易终端的人工启用要求。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    allow_order_submission: bool = False
    require_human_arm: bool = True
