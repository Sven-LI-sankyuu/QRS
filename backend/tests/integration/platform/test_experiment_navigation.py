"""核对实验因子引用去重、撤下行为及公开详情的可见范围。"""

from copy import deepcopy

import pytest
from support.paths import BACKEND_ROOT

from qrs.api.public_view import validate_public_view
from qrs.api.queries import QueryService
from qrs.config import Settings
from qrs.experiment.definition.index import Registry
from qrs.factor.definition.registry import FACTORS


@pytest.fixture
def query(tmp_path):
    """创建不依赖个人研究的实际数据库与查询服务。"""
    settings = Settings(BACKEND_ROOT, tmp_path / "storage")
    settings.ensure_directories()
    return QueryService(settings, Registry(settings))


def test_current_factor_references_are_unique_and_complete(query):
    """同因子多参数只产生一个目标，缺少任一当前定义时回到目录。"""
    with query.registry._connect() as db:
        db.execute(
            "INSERT INTO experiments (experiment_id,strategy_id,name,created_at,path) "
            "VALUES (?,?,?,?,?)",
            ("research", None, "公开合成研究", "2026-01-01", "unused"),
        )
        db.executemany(
            "INSERT INTO factor_instances VALUES (?,?,?,?,?)",
            [
                ("research", key, identity, "{}", "{}")
                for key, identity in [("a", "price_momentum"), ("b", "price_momentum")]
            ],
        )
    references = query._factor_references("research")
    assert [row["factor_id"] for row in references] == ["price_momentum"]
    assert references[0]["name"] == FACTORS["price_momentum"].definition.name
    with query.registry._connect() as db:
        db.execute(
            "INSERT INTO factor_instances VALUES (?,?,?,?,?)",
            ("research", "c", "historical-private-factor", "{}", "{}"),
        )
    assert query._factor_references("research") == []


def _public_objects(query):
    """构造只有明确审阅字段的因子与独立实验投影。"""
    factor = query.factor("price_momentum")
    factor.update(source_metadata={}, module_path="")
    summary = {
        key: value
        for key, value in factor.items()
        if key
        not in {
            "definition_version",
            "formula",
            "update_rule",
            "field_units",
            "time_rule",
            "module_path",
            "parameter_schema",
            "research",
            "experiments",
        }
    }
    experiment = dict(
        experiment_id="research",
        name="合成研究",
        hypothesis="公开样本",
        strategy_id=None,
        strategy_name="因子研究",
        strategy_functional_kind=None,
        mode="research",
        status="registered",
        created_at="2026-01-01T00:00:00Z",
        source_id="synthetic",
        dataset_id="synthetic",
        dataset_revision=None,
        start="2026-01-01",
        end_exclusive="2026-02-01",
        symbol_count=2,
        variant_count=1,
        completed_variant_count=0,
        failed_variant_count=0,
        selection_status="unavailable",
    )
    detail = dict(
        **experiment,
        code_revision="public-source",
        data={},
        strategy_parameters={},
        parameter_space={},
        portfolio=None,
        cost=None,
        execution=None,
        performance=None,
        engine={
            "engine_id": "research",
            "name": "合成研究",
            "capabilities": {
                "curve_basis": "unavailable",
                "rehydratable": False,
                "cost_attribution": "unavailable",
                "available_metrics_only": True,
            },
            "configuration": [],
            "extra_metrics": [],
            "notes": [],
        },
        variants=[],
        factors=[{"factor_id": "price_momentum", "name": "未经审阅的旧名称"}],
    )
    return {
        "factors": {"price_momentum": {"summary": summary, "detail": factor}},
        "experiments": {"research": {"summary": experiment, "detail": detail}},
    }


def test_public_references_require_reviewed_details(query):
    """只给摘要的因子与私有因子均不泄露导航身份，名称取公开审阅版本。"""
    objects = _public_objects(query)
    published = validate_public_view(deepcopy(objects))
    detail = published["experiments"]["research"]["detail"]
    assert detail["factors"] == [
        {
            "factor_id": "price_momentum",
            "name": objects["factors"]["price_momentum"]["summary"]["name"],
        }
    ]
    assert detail["strategy_detail_available"] is False
    del objects["factors"]["price_momentum"]["detail"]
    assert (
        validate_public_view(deepcopy(objects))["experiments"]["research"]["detail"][
            "factors"
        ]
        == []
    )
    objects["experiments"]["research"]["detail"]["factors"].append(
        {"factor_id": "private-id", "name": "private-name"}
    )
    assert (
        validate_public_view(deepcopy(objects))["experiments"]["research"]["detail"][
            "factors"
        ]
        == []
    )
    del objects["experiments"]["research"]["detail"]["factors"]
    assert (
        validate_public_view(objects)["experiments"]["research"]["detail"]["factors"]
        == []
    )
