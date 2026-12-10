"""定义部署账户报告，纯图表及展示合同复用通知中立内容层。"""

from qrs.notifications.reports import ReportContent, report_event


class AccountReport(ReportContent):
    """保存网页与通知共享的账户、运行和部署归属。"""

    deployment_id: str | None = None
    run_id: str | None
    account_key: str | None


def account_event(report: AccountReport, **kwargs):
    """账户领域声明归属后转换为中立消息，保留冻结报告证据。"""
    return report_event(report, deployment_id=report.deployment_id, **kwargs)
