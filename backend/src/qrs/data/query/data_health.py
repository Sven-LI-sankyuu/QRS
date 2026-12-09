"""将 CLI 数据诊断投影为可公开的有界摘要，排除本机路径和凭据值。"""

from qrs.data.pipelines.doctor import data_doctor


def data_health(settings) -> dict:
    """只做离线诊断，等待态与代理档案均来自既有后端事实。"""
    result = data_doctor(settings, online=False)
    return {
        "status": result["status"],
        "scheduler": result["scheduler"],
        "credentials": result["credentials"],
        "dependency_graph": result["dependency_graph"],
        "waiting_dependencies": [
            {
                key: row[key]
                for key in (
                    "pipeline_id",
                    "target_date",
                    "state",
                    "missing",
                    "first_wait_at",
                    "deadline_at",
                )
                if key in row
            }
            for row in result["waiting_dependencies"]
        ],
        "network_proxies": {
            "status": result["network_proxies"]["status"],
            "enabled": result["network_proxies"]["enabled"],
            "profiles": [
                {key: row[key] for key in ("name", "mode", "connected", "providers")}
                for row in result["network_proxies"]["profiles"]
            ],
        },
        "issues": [
            {key: row[key] for key in ("code", "feed_id", "count") if key in row}
            for row in result["issues"]
        ],
    }
