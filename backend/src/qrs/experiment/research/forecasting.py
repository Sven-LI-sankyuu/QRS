"""三段清洗滚动预测与不可变模型工件；预处理只拟合训练子集，推断按列名对齐。"""

import hashlib
import importlib.metadata
import json
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.linear_model import Lasso, Ridge


@dataclass(frozen=True)
class PurgedSplit:
    """位置索引可直接用于 iloc；窗口边界与清洗后的样本同时保留。"""

    train_sub: np.ndarray
    val_sub: np.ndarray
    test: np.ndarray
    validation_at: pd.Timestamp
    test_at: pd.Timestamp


def iter_purged_splits(
    samples: pd.DataFrame,
    *,
    train_sessions: int,
    validation_sessions: int,
    test_sessions: int,
    embargo: int | timedelta = 0,
    step_sessions: int | None = None,
):
    """按 observation_at 切分，分别移除跨边界标签及尚未成熟标签。

    整数 embargo 使用观测交易日，timedelta 使用自然时间；标签区间按闭区间处理。
    多标的同一时刻留在同一分区，禁止按行数把同日截成训练与验证。
    """
    required = ["observation_at", "label_start", "label_end", "label_available_at"]
    frame = samples[required].copy()
    for key in required:
        if any(
            not pd.isna(value) and pd.Timestamp(value).tzinfo is None
            for value in frame[key]
        ):
            raise ValueError("观测和标签时间必须包含时区")
        frame[key] = pd.to_datetime(frame[key], utc=True, errors="raise")
    missing = (
        frame[["label_start", "label_end", "label_available_at"]].isna().sum(axis=1)
    )
    known = missing.eq(0)
    if (
        frame.observation_at.isna().any()
        or missing.between(1, 2).any()
        or not (frame.loc[known, "label_start"] <= frame.loc[known, "label_end"]).all()
        or not (
            frame.loc[known, "label_end"] <= frame.loc[known, "label_available_at"]
        ).all()
    ):
        raise ValueError("标签区间或成熟时间无效")
    if min(train_sessions, validation_sessions, test_sessions) <= 0:
        raise ValueError("窗口长度必须为正")
    if isinstance(embargo, int):
        if embargo < 0:
            raise ValueError("隔离带不能为负")
    elif not isinstance(embargo, timedelta) or embargo < timedelta(0):
        raise ValueError("隔离带使用交易日整数或自然日 timedelta")
    times = pd.DatetimeIndex(frame.observation_at.unique()).sort_values()
    step = test_sessions if step_sessions is None else step_sessions
    if step <= 0:
        raise ValueError("滚动步长必须为正")
    gap = embargo if isinstance(embargo, int) else 0
    width = train_sessions + validation_sessions + test_sessions + 2 * gap
    for start in range(0, len(times) - width + 1, step):
        train_times = times[start : start + train_sessions]
        val_begin = start + train_sessions + gap
        val_times = times[val_begin : val_begin + validation_sessions]
        test_begin = val_begin + validation_sessions + gap
        test_times = times[test_begin : test_begin + test_sessions]
        val_at, test_at = val_times[0], test_times[0]
        if isinstance(embargo, timedelta):
            train_cutoff, val_cutoff = val_at - embargo, test_at - embargo
        else:
            train_cutoff = times[start + train_sessions]
            val_cutoff = times[val_begin + validation_sessions]
        train = (
            frame.observation_at.isin(train_times)
            & (frame.label_end < train_cutoff)
            & (frame.label_available_at <= train_cutoff)
            & (frame.observation_at < train_cutoff)
        )
        val = (
            frame.observation_at.isin(val_times)
            & (frame.label_end < val_cutoff)
            & (frame.label_available_at <= val_cutoff)
            & (frame.observation_at < val_cutoff)
        )
        test = frame.observation_at.isin(test_times)
        if not train.any() or not val.any():
            raise ValueError("清洗后训练或验证样本为空")
        yield PurgedSplit(
            np.flatnonzero(train),
            np.flatnonzero(val),
            np.flatnonzero(test),
            val_at,
            test_at,
        )


class LinearForecaster:
    """冻结中位填补、训练分位裁剪、标准化及线性参数的预测器。"""

    kind = "ridge"

    def __init__(self, alpha=1.0, *, seed=0):
        """冻结正则强度与随机种子。"""
        if not np.isfinite(alpha) or alpha < 0:
            raise ValueError("alpha 必须为非负有限数")
        self.alpha, self.seed = alpha, seed
        self.fitted = None

    def _preprocess(self, features, *, fit=False):
        """训练内拟合；推断严格核对字段集合并恢复冻结顺序。"""
        if features.columns.has_duplicates or not all(
            isinstance(c, str) for c in features.columns
        ):
            raise ValueError("特征列必须为唯一字符串")
        if fit:
            self.columns = list(features.columns)
        if set(features.columns) != set(self.columns):
            raise ValueError("feature_columns 不匹配：缺列或多列")
        values = features[self.columns].to_numpy(dtype=float)
        if np.isinf(values).any():
            raise ValueError("特征包含无穷值")
        if fit:
            if np.isnan(values).all(axis=0).any():
                raise ValueError("训练特征整列缺失")
            self.median = np.nanmedian(values, axis=0)
        values = np.where(np.isnan(values), self.median, values)
        if fit:
            self.lower, self.upper = np.quantile(values, [0.01, 0.99], axis=0)
        values = np.clip(values, self.lower, self.upper)
        if fit:
            self.mean = values.mean(axis=0)
            self.scale = values.std(axis=0)
            self.scale[self.scale == 0] = 1
        return (values - self.mean) / self.scale

    def fit(
        self,
        features,
        labels,
        *,
        input_version,
        label_contract,
        trained_until,
        model_available_at,
    ):
        """仅消费明确的训练输入，并冻结实际完成时刻。"""
        trained_until, model_available_at = (
            pd.Timestamp(trained_until),
            pd.Timestamp(model_available_at),
        )
        if (
            trained_until.tzinfo is None
            or model_available_at.tzinfo is None
            or trained_until > model_available_at
        ):
            raise ValueError("训练结束和模型可用时间无效")
        y = np.asarray(labels, dtype=float)
        if (
            y.ndim != 1
            or len(y) != len(features)
            or not np.isfinite(y).all()
            or not len(y)
        ):
            raise ValueError("训练标签无效")
        x = self._preprocess(features, fit=True)
        if self.kind == "lightgbm":
            import lightgbm as lgb

            estimator = lgb.LGBMRegressor(
                n_estimators=30,
                num_leaves=7,
                verbosity=-1,
                n_jobs=1,
                random_state=self.seed,
                reg_lambda=self.alpha,
            )
        else:
            estimator = (Ridge if self.kind == "ridge" else Lasso)(
                alpha=self.alpha, random_state=self.seed
            )
        estimator.fit(x, y)
        self.fitted = estimator
        self.metadata = dict(
            input_version=input_version,
            label_contract=label_contract,
            trained_until=trained_until.isoformat(),
            model_available_at=model_available_at.isoformat(),
        )
        return self

    def predict(self, features, *, decision_at):
        """推断禁止提前激活迟到模型。"""
        if self.fitted is None:
            raise ValueError("模型尚未训练")
        moment = pd.Timestamp(decision_at)
        if moment.tzinfo is None or moment < pd.Timestamp(
            self.metadata["model_available_at"]
        ):
            raise ValueError("model_not_available")
        x = self._preprocess(features)
        if isinstance(self.fitted, dict):
            return x @ np.asarray(self.fitted["coef"]) + self.fitted["intercept"]
        if self.kind == "lightgbm":
            booster = (
                self.fitted.booster_
                if hasattr(self.fitted, "booster_")
                else self.fitted
            )
            return booster.predict(x, num_threads=1)
        return self.fitted.predict(x)

    def freeze(self, run_directory: Path) -> str:
        """在所属 Run 内按 SHA-256 内容寻址发布，已有工件逐字核验。"""
        if self.fitted is None:
            raise ValueError("模型尚未训练")
        params = (
            self.fitted
            if isinstance(self.fitted, dict)
            else (
                {
                    "booster": (
                        self.fitted.booster_
                        if hasattr(self.fitted, "booster_")
                        else self.fitted
                    ).model_to_string()
                }
                if self.kind == "lightgbm"
                else {
                    "coef": self.fitted.coef_.tolist(),
                    "intercept": float(self.fitted.intercept_),
                }
            )
        )
        dependencies = {
            name: importlib.metadata.version(name) for name in ("numpy", "scikit-learn")
        }
        if self.kind == "lightgbm":
            dependencies["lightgbm"] = importlib.metadata.version("lightgbm")
        body = dict(
            schema="qrs-model-1",
            kind=self.kind,
            alpha=self.alpha,
            seed=self.seed,
            feature_columns=self.columns,
            preprocess={
                key: getattr(self, key).tolist()
                for key in ("median", "lower", "upper", "mean", "scale")
            },
            parameters=params,
            dependencies=dependencies,
            **self.metadata,
        )
        raw = json.dumps(
            body, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode()
        digest = hashlib.sha256(raw).hexdigest()
        directory = Path(run_directory) / "model_artifacts"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{digest}.json"
        import os
        import tempfile

        descriptor, filename = tempfile.mkstemp(dir=directory, prefix=".model-")
        temporary = Path(filename)
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(temporary, path)
            except FileExistsError:
                if path.read_bytes() != raw:
                    raise ValueError("模型工件摘要冲突") from None
        finally:
            temporary.unlink(missing_ok=True)
        return digest

    @classmethod
    def load(cls, path: Path, *, expected_digest: str):
        """跨进程重建纯参数模型，拒绝篡改与不兼容 schema。"""
        raw = Path(path).read_bytes()
        body = json.loads(raw)
        if (
            hashlib.sha256(raw).hexdigest() != expected_digest
            or body["schema"] != "qrs-model-1"
        ):
            raise ValueError("模型工件摘要或版本不符")
        model = {
            "ridge": RidgeForecaster,
            "lasso": LassoForecaster,
            "lightgbm": LightGBMForecaster,
        }[body["kind"]](body["alpha"], seed=body["seed"])
        model.columns = body["feature_columns"]
        for key, values in body["preprocess"].items():
            setattr(model, key, np.asarray(values))
        structural = {
            "schema",
            "kind",
            "alpha",
            "seed",
            "feature_columns",
            "preprocess",
            "parameters",
            "dependencies",
        }
        model.metadata = {
            key: value for key, value in body.items() if key not in structural
        }
        model.fitted = body["parameters"]
        if model.kind == "lightgbm":
            import lightgbm as lgb

            model.fitted = lgb.Booster(model_str=body["parameters"]["booster"])
        return model


class RidgeForecaster(LinearForecaster):
    """带 L2 正则的滚动线性预测器。"""


class LassoForecaster(LinearForecaster):
    """带 L1 正则的稀疏线性预测器。"""

    kind = "lasso"


class LightGBMForecaster(LinearForecaster):
    """可选树模型，缺少扩展依赖时立即给出安装指引。"""

    kind = "lightgbm"

    def __init__(self, alpha=1.0, *, seed=0):
        """入口核验可选依赖，不替换模型。"""
        from qrs.optional_dependencies import require_optional

        require_optional("ml", "lightgbm")
        super().__init__(alpha, seed=seed)


def fit_selected_forecaster(
    features, labels, split, *, alphas, forecaster=RidgeForecaster, **metadata
):
    """仅 train_sub 拟合每个候选的预处理与参数，用 val_sub 选参，返回原训练模型。"""
    candidates = []
    for alpha in alphas:
        model = forecaster(alpha).fit(
            features.iloc[split.train_sub],
            np.asarray(labels)[split.train_sub],
            **metadata,
        )
        predictions = model.predict(
            features.iloc[split.val_sub], decision_at=split.validation_at
        )
        error = float(np.mean((predictions - np.asarray(labels)[split.val_sub]) ** 2))
        candidates.append((error, alpha, model))
    if not candidates:
        raise ValueError("候选参数不能为空")
    selected = min(candidates, key=lambda row: (row[0], row[1]))[2]
    # 验证窗的全部标签用于选参后，发布时刻至少为测试窗起点。
    selected.metadata["model_available_at"] = max(
        pd.Timestamp(selected.metadata["model_available_at"]), split.test_at
    ).isoformat()
    return selected


@dataclass(frozen=True)
class RollingForecastResult:
    """模型仍属于 Run，历史预测使用标准 Factor 长表。"""

    factors: pd.DataFrame
    model_digests: tuple[str, ...]


def rolling_forecast(
    features,
    samples,
    labels,
    *,
    run_directory,
    input_version,
    label_contract,
    train_sessions,
    validation_sessions,
    test_sessions,
    embargo=0,
    alphas=(0.1, 1.0, 10.0),
    forecaster=RidgeForecaster,
    fit_duration=timedelta(0),
):
    """逐窗清洗、训练内选参、冻结模型，再只对模型已可用的测试样本推断。

    fit_duration 为冻结的历史重训耗时假设；标签成熟时刻逐样本读取。
    每个样本要求 instrument_id 和 feature_available_at，拒绝未来特征。
    """
    from qrs.data.assets.factor_frame import (
        FACTOR_SCHEMA_VERSION,
        validate_factor_frame,
    )

    if not features.index.equals(samples.index) or not features.index.is_unique:
        raise ValueError("特征与样本索引必须唯一且完全一致")
    if fit_duration < timedelta(0):
        raise ValueError("拟合耗时不能为负")
    observed = pd.to_datetime(samples.observation_at, utc=True)
    feature_at = pd.to_datetime(samples.feature_available_at, utc=True)
    if feature_at.isna().any() or (feature_at > observed).any():
        raise ValueError("特征尚不可知")
    records, digests, assigned = [], [], set()
    for split in iter_purged_splits(
        samples,
        train_sessions=train_sessions,
        validation_sessions=validation_sessions,
        test_sessions=test_sessions,
        embargo=embargo,
    ):
        finite_labels = np.isfinite(np.asarray(labels, dtype=float))
        split = replace(
            split,
            train_sub=split.train_sub[finite_labels[split.train_sub]],
            val_sub=split.val_sub[finite_labels[split.val_sub]],
        )
        if not len(split.train_sub) or not len(split.val_sub):
            raise ValueError("清洗后没有可用的训练或验证标签")
        matured = pd.to_datetime(
            samples.iloc[split.train_sub].label_available_at, utc=True
        ).max()
        model = fit_selected_forecaster(
            features,
            labels,
            split,
            alphas=alphas,
            forecaster=forecaster,
            input_version=input_version,
            label_contract=label_contract,
            trained_until=matured,
            model_available_at=split.validation_at,
        )
        ready = split.test_at + fit_duration
        model.metadata["model_available_at"] = ready.isoformat()
        model.metadata["train_observations"] = len(split.train_sub)
        model.metadata["validation_observations"] = len(split.val_sub)
        digest = model.freeze(run_directory)
        digests.append(digest)
        indexes = np.asarray(split.test, dtype=int)
        if not assigned.isdisjoint(indexes) or len(set(indexes)) != len(indexes):
            raise ValueError("滚动测试窗口重复覆盖同一样本")
        assigned.update(indexes)
        moments = observed.iloc[indexes]
        valid = moments >= ready
        estimates = np.full(len(indexes), np.nan)
        independent = type(model) in {
            RidgeForecaster,
            LassoForecaster,
            LightGBMForecaster,
        }
        if independent:
            for moment, group in moments.groupby(moments, sort=False).indices.items():
                if moment < ready:
                    continue
                predicted = np.asarray(
                    model.predict(features.iloc[indexes[group]], decision_at=moment)
                )
                if predicted.shape != (len(group),):
                    raise ValueError("预测数量与可用样本不符")
                estimates[group] = predicted
        else:
            for i in np.flatnonzero(valid):
                estimates[i] = model.predict(
                    features.iloc[[indexes[i]]], decision_at=moments.iloc[i]
                )[0]
        records.append(
            pd.DataFrame(
                dict(
                    schema_version=FACTOR_SCHEMA_VERSION,
                    date=moments.dt.strftime("%Y-%m-%d"),
                    observed_at=moments,
                    available_at=moments.clip(lower=ready),
                    decision_at=moments,
                    instrument_id=samples.iloc[indexes].instrument_id,
                    factor_id="model_prediction",
                    factor_key="model_prediction",
                    output_key="model_prediction",
                    stage="raw",
                    value=estimates,
                    status=np.where(valid, "valid", "not_yet_available"),
                    model_artifact_sha256=digest,
                    model_available_at=ready,
                )
            )
        )
    if not records:
        raise ValueError("输入不足以形成完整三段滚动窗口")
    frame = pd.concat(records, ignore_index=True).sort_values(
        ["decision_at", "instrument_id"]
    )
    validate_factor_frame(frame)
    root = Path(run_directory)
    target = root / "factor_predictions.parquet"
    if target.exists():
        raise FileExistsError("预测工件已存在，禁止覆盖")
    frame.to_parquet(target, index=False)
    return RollingForecastResult(frame, tuple(digests))
