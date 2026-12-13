"""从真实决策的标量记录提取可选绘图点。两端共享定义，不导入策略或重算信号。"""

import json
import math

import pandas as pd

from qrs.strategy.decisions import DecisionRecord


def decision_overlays(records, source_id, interval, adjustment, version, revision=None):
    """逐次保存策略使用值及其原有时钟。重复回放幂等，同一身份冲突拒绝。"""
    unique = {}
    for raw in records:
        item = dict(raw)
        if "context_metrics_json" in item:
            item["context_metrics"] = json.loads(item.pop("context_metrics_json"))
            item["indicators"] = json.loads(item.pop("indicators_json", "[]"))
        record = DecisionRecord.model_validate(item)
        metrics = record.context_metrics
        if record.indicators:
            names = {i.key: i.metric for i in record.indicators}
        # 历史冻结决策没有声明，只识别当时已有的两种固定字段。
        elif record.reason_code == "donchian_breakout_target":
            names = {"entry": "入场通道", "exit": "退出通道"}
        elif record.reason_code == "dual_moving_average_target":
            names = {"fast": "快均线", "slow": "慢均线"}
        else:
            continue
        if not (
            record.instrument_id
            and record.bar_open_at
            and record.available_at
            and record.input_version == version
            and version
        ):
            continue
        for key, name in names.items():
            value = metrics.get(name)
            if value is None:
                continue
            if not isinstance(value, (float, int)) or not math.isfinite(value):
                raise ValueError("冻结指标不是有限数值")
            declared = next((i for i in record.indicators if i.key == key), None)
            window = metrics.get(name[0] + "线窗口")
            parameters = (
                declared.parameters
                if declared
                else ({"window": window} if window else {})
            )
            title = declared.name if declared else name
            label = " ".join(
                str(v) if k == "window" else f"{k}={v}"
                for k, v in sorted(parameters.items())
            )
            point = dict(
                source_id=source_id,
                revision=revision or source_id,
                release_id=record.release_id,
                instrument_id=record.instrument_id,
                key=key,
                interval=interval,
                price_adjustment=adjustment,
                input_version=version,
                name=(title + " " + label).strip(),
                definition=json.dumps(parameters, sort_keys=True, ensure_ascii=False),
                unit=declared.unit if declared else "price",
                pane=declared.pane if declared else "overlay",
                open_at=record.bar_open_at.isoformat(),
                close_at=record.bar_close_at.isoformat(),
                available_at=record.available_at.isoformat(),
                used_at=record.decision_at.isoformat(),
                value=float(value),
                decision_id=record.decision_id,
            )
            identity = (
                record.release_id,
                record.instrument_id,
                key,
                record.decision_id,
            )
            if unique.setdefault(identity, point) != point:
                raise ValueError("同一决策的冻结指标值冲突")
    return list(unique.values())


def freeze_indicators(frames, record):
    """仅在本次决策已提供可核对的绘图依据时生成可选工件。"""
    decisions = frames.get("decisions.parquet")
    if decisions is None or decisions.empty:
        return
    data = record.resolved_config.data
    if getattr(data, "source_id", None) != "data_feed":
        return
    points = decision_overlays(
        decisions.to_dict("records"),
        record.run_id,
        data.frequency,
        data.price_adjustment,
        f"{data.feed_id or data.dataset_id}@{data.revision}",
    )
    if points:
        frames["indicator_overlays.parquet"] = pd.DataFrame(points)
