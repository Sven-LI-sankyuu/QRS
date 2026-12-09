"""MT5 便携终端的配置合同，由接入端与服务管理器共同使用。"""

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class MT5HeadlessConfig(BaseModel):
    """每个部署自备独立便携目录、Wine 前缀、虚拟显示和 Windows Python。"""

    model_config = ConfigDict(extra="forbid")
    terminal_exe: Path
    windows_python: Path
    wine_prefix: Path
    runtime_ini: Path
    env_file: Path
    display: int = Field(ge=1)
    bridge_port: int = Field(ge=1024, le=65535)
    magic: int = Field(gt=0, strict=True)
    login: int = Field(gt=0, strict=True)
    wine_binary: str = "wine"
    xvfb_binary: str = "Xvfb"
