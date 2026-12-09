"""导出回测指标、基准比较与 Run 诊断计算能力。"""

from .performance import (
    PerformanceResult,
    analyze_performance,
    annualized_return_percent,
    annualized_sharpe_ratio,
)
from .run_diagnostics import RunDiagnosticResult, analyze_run_diagnostics

__all__ = [
    "PerformanceResult",
    "RunDiagnosticResult",
    "analyze_performance",
    "analyze_run_diagnostics",
    "annualized_return_percent",
    "annualized_sharpe_ratio",
]
