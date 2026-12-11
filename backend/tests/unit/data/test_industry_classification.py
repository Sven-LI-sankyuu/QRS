"""验证 SEC-SIC 到组合风险行业的版本化确定性映射。"""

import pytest

from qrs.data.instruments.industry_classification import (
    RISK_SECTORS,
    SIC_RISK_SECTOR_MAPPING_VERSION,
    sic_to_risk_sector,
)


@pytest.mark.parametrize(
    ("sic", "expected"),
    [
        ("1311", "energy"),
        ("2834", "health_care"),
        ("3571", "information_technology"),
        ("3674", "information_technology"),
        ("4911", "utilities"),
        ("6021", "financials"),
        ("6798", "real_estate"),
        ("2086", "consumer_staples"),
        ("5812", "consumer_discretionary"),
        ("4833", "communication_services"),
        ("1000", "materials"),
        ("4213", "industrials"),
    ],
)
def test_sic_risk_sector_examples(sic: str, expected: str) -> None:
    """典型上市公司 SIC 应进入预定的单值风险行业。"""
    assert sic_to_risk_sector(sic) == expected
    assert expected in RISK_SECTORS
    assert SIC_RISK_SECTOR_MAPPING_VERSION == "sec-sic-risk-sector-v1"


@pytest.mark.parametrize("sic", ["", "123", "12345", "ABCD", "0000"])
def test_sic_risk_sector_rejects_invalid_codes(sic: str) -> None:
    """缺失或非法代码不能被静默归入其他行业。"""
    with pytest.raises(ValueError, match="无效 SEC-SIC"):
        sic_to_risk_sector(sic)
