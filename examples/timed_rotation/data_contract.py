"""登记匿名双资产分钟与当时可见的独立双边报价。"""

from qrs.data.research.mixed import MixedDataContract


def register():
    """每行一个可知事件，不包含预设订单或成交。"""
    return {
        "rotation_events": MixedDataContract(
            data_kind="cross_frequency_bars",
            schema_versions=frozenset({"rotation-events-1"}),
            files=frozenset({"events.parquet"}),
            first_bar_summary_key="first_event",
            last_bar_summary_key="last_event",
            session_table="events",
        )
    }
