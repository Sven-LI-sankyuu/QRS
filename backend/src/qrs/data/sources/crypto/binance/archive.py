"""显式读取 Binance 官方历史文件，核对官方 SHA-256 后解析原始精度。"""

from __future__ import annotations

import csv
import hashlib
import io
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pandas as pd
import requests

from qrs.data.assets.feeds import DataFeedDefinition
from qrs.io import sha256_file


def archive_rows(
    session: requests.Session,
    directory: Path,
    definition: DataFeedDefinition,
    symbol: str,
    left: pd.Timestamp,
    right: pd.Timestamp,
) -> tuple[list[Any], list[dict[str, Any]]]:
    """按日下载行情、按月下载费率，原件与官方校验文本一起保存。"""
    funding = definition.data_kind == "funding_rate"
    dates = pd.date_range(
        left.normalize(), (right - pd.Timedelta(1, "ns")).normalize(), freq="D"
    )
    periods = sorted(
        set(d.strftime("%Y-%m") if funding else d.strftime("%Y-%m-%d") for d in dates)
    )
    rows: list[Any] = []
    sources: list[dict[str, Any]] = []
    for period in periods:
        if funding:
            suffix = (
                f"futures/um/monthly/fundingRate/{symbol}/"
                f"{symbol}-fundingRate-{period}.zip"
            )
        else:
            market = "spot" if definition.topic == "spot" else "futures/um"
            kind = "markPriceKlines" if definition.topic == "usdt_mark" else "klines"
            frequency = definition.frequency
            suffix = (
                f"{market}/daily/{kind}/{symbol}/{frequency}/"
                f"{symbol}-{frequency}-{period}.zip"
            )
        url = "https://data.binance.vision/data/" + suffix
        checksum = session.get(url + ".CHECKSUM")
        checksum.raise_for_status()
        expected = checksum.text.split()
        if len(expected) != 2 or expected[1] != suffix.rsplit("/", 1)[-1]:
            raise ValueError("Binance 官方校验清单身份不符")
        response = session.get(url)
        response.raise_for_status()
        if hashlib.sha256(response.content).hexdigest() != expected[0]:
            raise ValueError("Binance 官方压缩文件 SHA-256 不符")
        path = directory / suffix.rsplit("/", 1)[-1]
        path.write_bytes(response.content)
        checkpath = path.with_suffix(".zip.CHECKSUM")
        checkpath.write_text(checksum.text)
        for saved in (path, checkpath):
            sources.append(
                dict(
                    raw_path=str(saved.relative_to(directory.parents[2])),
                    sha256=sha256_file(saved),
                    url=url,
                )
            )
        with ZipFile(io.BytesIO(response.content)) as archive:
            if archive.namelist() != [path.stem + ".csv"]:
                raise ValueError("Binance 压缩包成员与所需文件不符")
            content = archive.read(archive.namelist()[0]).decode()
        reader = csv.reader(io.StringIO(content))
        for raw_record in reader:
            record: list[Any] = list(raw_record)
            if record[0] in {"open_time", "calc_time"}:
                continue
            raw_at = int(record[0])
            unit = (
                "us" if definition.topic == "spot" and period >= "2025-01-01" else "ms"
            )
            at = pd.Timestamp(raw_at, unit=unit, tz="UTC")
            if not left <= at < right:
                continue
            if funding:
                rows.append(
                    dict(symbol=symbol, fundingTime=raw_at, fundingRate=record[2])
                )
            else:
                record[0], record[6], record[8] = raw_at, int(record[6]), int(record[8])
                if unit == "us":
                    if raw_at % 1000 or (record[6] + 1) % 1000:
                        raise ValueError("Binance 微秒行情边界无法精确转换为毫秒")
                    record[0] //= 1000
                    record[6] = (record[6] + 1) // 1000 - 1
                rows.append(record)
    return rows, sources
