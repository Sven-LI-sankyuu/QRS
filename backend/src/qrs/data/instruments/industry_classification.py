"""把 SEC-SIC 原始行业代码映射为组合风险使用的粗粒度行业。

映射只依赖四位 SIC 和冻结版本，供数据构建阶段确定性调用。它参考美国股票
常见的十一类风险行业组织方式，但属于项目内部分类，不声明为 GICS 或 NAICS。
原始 SIC 始终随派生行业一起保存，便于审计和未来替换映射版本。
"""

from __future__ import annotations

from typing import Final

SIC_RISK_SECTOR_MAPPING_VERSION: Final = "sec-sic-risk-sector-v1"

RISK_SECTORS: Final = frozenset(
    {
        "communication_services",
        "consumer_discretionary",
        "consumer_staples",
        "energy",
        "financials",
        "health_care",
        "industrials",
        "information_technology",
        "materials",
        "other",
        "real_estate",
        "unclassified",
        "utilities",
    }
)


def sic_to_risk_sector(sic: str) -> str:
    """返回四位 SEC-SIC 对应的单一风险行业，非法代码明确失败。"""
    if len(sic) != 4 or not sic.isdigit() or sic == "0000":
        raise ValueError(f"无效 SEC-SIC: {sic!r}")
    code = int(sic)

    if 1200 <= code <= 1399 or 2900 <= code <= 2999 or 4600 <= code <= 4699:
        return "energy"
    if code in {5171, 5172}:
        return "energy"
    if code == 6798 or 6500 <= code <= 6599:
        return "real_estate"
    if 6000 <= code <= 6799:
        return "financials"
    if 4900 <= code <= 4999:
        return "utilities"
    if 4800 <= code <= 4899 or 7800 <= code <= 7849 or code == 2711:
        return "communication_services"
    if 2830 <= code <= 2839 or 3840 <= code <= 3859 or 8000 <= code <= 8099:
        return "health_care"
    if 3570 <= code <= 3579 or 3600 <= code <= 3699 or 7370 <= code <= 7379:
        return "information_technology"
    if (
        1000 <= code <= 1199
        or 1400 <= code <= 1499
        or 2400 <= code <= 2699
        or 2800 <= code <= 2829
        or 2840 <= code <= 2899
        or 3200 <= code <= 3399
    ):
        return "materials"
    if 100 <= code <= 999 or 2000 <= code <= 2199 or 5400 <= code <= 5499:
        return "consumer_staples"
    if (
        2200 <= code <= 2399
        or code == 2500
        or 2510 <= code <= 2599
        or 2700 <= code <= 2799
        or 3000 <= code <= 3199
        or 3710 <= code <= 3716
        or 3750 <= code <= 3759
        or 5200 <= code <= 5399
        or 5500 <= code <= 5999
        or 7000 <= code <= 7299
        or 7600 <= code <= 7799
        or 7900 <= code <= 7999
        or 8200 <= code <= 8299
    ):
        return "consumer_discretionary"
    if (
        1500 <= code <= 1799
        or 3400 <= code <= 3569
        or 3580 <= code <= 3599
        or 3700 <= code <= 3799
        or 4000 <= code <= 4599
        or 4700 <= code <= 4799
        or 5000 <= code <= 5199
        or 7300 <= code <= 7599
        or 8700 <= code <= 8999
    ):
        return "industrials"
    return "other"
