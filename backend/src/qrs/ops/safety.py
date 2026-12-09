"""在进程边界撤销下单授权；运行账本继续由原有单写者处理暂停及停单事件。"""

import argparse

from qrs.config import get_settings
from qrs.deployment.definition.deployment_registry import Deployments


def disarm(deployment_ids: list[str]) -> None:
    """撤销既有授权文件；具有下单能力的发布通过原有生命周期控制暂停。"""
    settings = get_settings()
    instances = Deployments(settings)
    for identity in deployment_ids:
        if instances.control(identity)["state"] == "active":
            instances.transition(identity, "paused", "维护或故障，等待人工核对账户")
        print(f"{identity}: disarmed", flush=True)


def main() -> None:
    """仅提供明确部署的停单命令，不直接写事件账本或连接券商。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment", action="append", required=True)
    args = parser.parse_args()
    disarm(args.deployment)


if __name__ == "__main__":
    main()
