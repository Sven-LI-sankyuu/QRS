"""读取本机 MT5 策略登记，并按既有策略合同校验原生参数。"""

from copy import deepcopy
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, Field, create_model

from qrs.config import get_settings
from qrs.contracts import RunMode, StrictModel
from qrs.io import read_json
from qrs.strategy.definition.contracts import StrategyDefinition


class Mt5Parameter(StrictModel):
    """保存一个原生输入到平台参数的映射。"""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    kind: Literal["int", "float", "bool", "str"]
    description: str = Field(min_length=1)


class Mt5Registration(StrictModel):
    """本机策略目录中的可导入定义。"""

    definition: StrategyDefinition
    program: str = Field(min_length=1, pattern=r"^[^/\\:]+$")
    parameters: dict[str, Mt5Parameter] = Field(default_factory=dict)
    label_parameter: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)

    def parameter_schema(self) -> dict:
        """按完整登记内容复用参数描述，不装载执行工厂或枚举插件。"""
        return deepcopy(_parameter_schema(self.model_dump_json()))

    def registration(self) -> tuple[StrategyDefinition, type, type[BaseModel]]:
        """生成 Pydantic 模型，未知值留空且未知键被拒绝。"""
        kinds = {"int": int, "float": float, "bool": bool, "str": str}
        fields: dict[str, Any] = {
            field.name: (
                kinds[field.kind] | None,
                Field(None, description=field.description),
            )
            for field in self.parameters.values()
        }
        model = create_model(
            f"{self.definition.strategy_id}_parameters", __base__=StrictModel, **fields
        )
        return self.definition, Mt5ImportedStrategy, model


@lru_cache(maxsize=16)
def _parameter_schema(declaration: str) -> dict:
    """正式参数模型保持唯一生成合同，同一登记只生成一次 Schema。"""
    return (
        Mt5Registration.model_validate_json(declaration)
        .registration()[2]
        .model_json_schema()
    )


def freeze_native_model(settings, manifest, stage):
    """冻结对应原生模型、源码和参数定义，源文件与编译证据一并进入发布摘要。"""
    import shutil

    from qrs.io import sha256_file

    digest = manifest.native_model_sha256
    folder = settings.storage_root / "native_models" / digest
    record = Mt5Registration.model_validate(read_json(folder / "registration.json"))
    registered = mt5_registrations(settings).get(manifest.strategy_id)
    if record != registered or record.definition.strategy_id != manifest.strategy_id:
        raise ValueError("原生模型与已登记的策略定义不符")
    executable = folder / (record.program + ".ex5")
    source = folder / (record.program + ".mq5")
    if sha256_file(executable) != digest or not source.is_file():
        raise ValueError("原生模型摘要或源码缺失")
    target = stage / "native_model"
    target.mkdir()
    from qrs.strategy.definition.mt5_build import producer_build_id, verify_build

    files = verify_build(folder, digest)
    for name in [*files, "build/manifest.json"]:
        dest = target / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / name, dest)
    producer_build_id(target, digest)


class Mt5ImportedStrategy:
    """保证导入定义无法进入平台本机执行。"""

    def __init__(self) -> None:
        """本策略的 Run 必须来自 MT5 测试器。"""
        raise ValueError("MT5 策略通过已完成的测试器结果登记")


def mt5_registrations(settings=None, *, path=None) -> dict[str, Mt5Registration]:
    """只从忽略提交的本机存储目录读取配置。"""
    path = path or (settings or get_settings()).storage_root / "mt5_strategies.json"
    if not path.is_file():
        return {}
    result: dict[str, Mt5Registration] = {}
    for value in read_json(path)["strategies"]:
        item = Mt5Registration.model_validate(value)
        definition = item.definition
        if (
            definition.strategy_id in result
            or "mt5" not in definition.backtest_engines
            or definition.compatibility.modes != [RunMode.BACKTEST]
        ):
            raise ValueError(f"无效或重复的本机 MT5 策略: {definition.strategy_id}")
        names = {field.name for field in item.parameters.values()}
        if len(names) != len(item.parameters) or (
            item.label_parameter is not None and item.label_parameter not in names
        ):
            raise ValueError(f"本机 MT5 参数映射无效: {definition.strategy_id}")
        result[definition.strategy_id] = item
    return result
