"""MT5 便携终端的配置合同，由接入端与服务管理器共同使用。"""

from pathlib import Path

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class MT5ServerClock(BaseModel):
    """冻结券商服务器钟面与 UTC 的实测偏移和适用区间。"""

    model_config = ConfigDict(extra="forbid")
    offset_seconds: int = Field(ge=-50400, le=50400, strict=True)
    valid_from: AwareDatetime
    valid_until: AwareDatetime

    @model_validator(mode="after")
    def ordered_interval(self):
        """时钟证据只适用于非空的冻结区间。"""
        if self.valid_from >= self.valid_until:
            raise ValueError("无效的服务器时间证据区间")
        return self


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
    expected_server: str = Field(min_length=1)
    login: int = Field(gt=0, strict=True)
    wine_binary: str = "wine"
    xvfb_binary: str = "Xvfb"
    server_clock: MT5ServerClock | None = None
