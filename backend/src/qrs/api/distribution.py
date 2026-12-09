"""公开产品身份与发行许可信息，不读取用户账户、本机配置或安装路径。"""

from importlib.metadata import version

from pydantic import BaseModel


class DistributionInfo(BaseModel):
    """安装版本来自分发元数据，许可与联系入口使用公开地址。"""

    name: str
    version: str
    repository: str
    code_license: str
    documentation_license: str
    contact: str


def distribution_info() -> DistributionInfo:
    """查询实际安装包身份，不伪造缺失元数据。"""
    return DistributionInfo(
        name="QRS · Quant Research System",
        version=version("qrs-sven"),
        repository="https://github.com/Sven-LI-sankyuu/QRS",
        code_license="AGPL-3.0-only",
        documentation_license="自有文档 AGPL-3.0-only；第三方内容保留原许可",
        contact="https://github.com/Sven-LI-sankyuu",
    )
