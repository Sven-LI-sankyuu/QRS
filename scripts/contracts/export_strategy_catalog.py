"""从唯一策略注册源码生成轻量目录，基础查询无需导入可选执行引擎。"""

from pathlib import Path

from qrs.io import sha256_file, write_json
from qrs.strategy.definition import registry


def main() -> None:
    """由完整开发环境读取定义并保存来源摘要，源码与生成物不一致时读取拒绝。"""
    source = Path(registry.__file__)
    write_json(
        source.with_name("catalog.json"),
        {
            "registry_sha256": sha256_file(source),
            "factories": {
                key: factory.__name__ for key, factory in registry.STRATEGIES.items()
            },
            "parameter_schemas": {
                key: registry.get_strategy(key)[2].model_json_schema()
                for key in registry.STRATEGIES
            },
            "definitions": [
                registry.get_strategy(key)[0].model_dump(mode="json")
                for key in registry.STRATEGIES
            ],
        },
    )


if __name__ == "__main__":
    main()
