"""构建并版本化标普 500 与纳斯达克 100 的当前成分并集。

Universe 工件独立于任何行情供应商，保留原始来源响应、内容哈希和指数成员标记。
当前构建器只声明获取时点快照，不把当前成员向过去回填成历史时点成员。
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pandas as pd
import requests

from qrs.config import Settings
from qrs.io import read_json, sha256_file, write_json

SP500_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
NASDAQ100_URL = (
    "https://raw.githubusercontent.com/Gary-Strauss/"
    "NASDAQ100_Constituents/master/data/nasdaq100_constituents.csv"
)
USER_AGENT = "Mozilla/5.0 QRS/0.1"


def _get(url: str) -> bytes:
    """下载 Universe 来源，只对网络错误和 5xx 做有限重试。"""
    from qrs.config import get_settings
    from qrs.data.transport.transport_policy import build_http_session

    session = build_http_session("universe", get_settings())
    session.headers.update({"User-Agent": USER_AGENT})
    last_error: Exception | None = None
    for _ in range(3):
        try:
            response = session.get(url, timeout=30)
        except requests.RequestException as exc:
            last_error = exc
            continue
        if response.status_code == 200:
            return response.content
        last_error = RuntimeError(f"Universe 来源 HTTP {response.status_code}: {url}")
        if response.status_code < 500:
            break
    raise RuntimeError(f"Universe 来源下载失败: {last_error}") from last_error


def _yahoo_symbol(symbol: str) -> str:
    """把指数常用点号类别股写法映射为 Yahoo ticker。"""
    return symbol.strip().upper().replace(".", "-")


def _parse_members(sp500_html: bytes, nasdaq_csv: bytes) -> pd.DataFrame:
    """严格解析两个当前成分表并生成带来源标记的并集。"""
    sp_tables = pd.read_html(io.StringIO(sp500_html.decode("utf-8")))
    candidates = [
        table for table in sp_tables if {"Symbol", "Security"} <= set(table.columns)
    ]
    if len(candidates) != 1:
        raise RuntimeError("无法唯一定位标普 500 成分表")
    sp = candidates[0][["Symbol", "Security"]].rename(
        columns={"Symbol": "original_symbol", "Security": "company"}
    )
    ndx = pd.read_csv(io.BytesIO(nasdaq_csv))
    if not {"Ticker", "Company"} <= set(ndx.columns):
        raise RuntimeError("纳斯达克 100 来源字段发生变化")
    ndx = ndx[["Ticker", "Company"]].rename(
        columns={"Ticker": "original_symbol", "Company": "company"}
    )
    if not 490 <= len(sp) <= 520:
        raise RuntimeError(f"标普 500 成分数异常: {len(sp)}")
    if not 95 <= len(ndx) <= 110:
        raise RuntimeError(f"纳斯达克 100 成分数异常: {len(ndx)}")

    membership: dict[str, dict[str, Any]] = {}
    for index_name, frame in (("sp500", sp), ("nasdaq100", ndx)):
        for row in frame.itertuples(index=False):
            symbol = _yahoo_symbol(str(row.original_symbol))
            item = membership.setdefault(
                symbol,
                {
                    "symbol": symbol,
                    "company": str(row.company),
                    "in_sp500": False,
                    "in_nasdaq100": False,
                },
            )
            item[f"in_{index_name}"] = True
    result = (
        pd.DataFrame(membership.values()).sort_values("symbol").reset_index(drop=True)
    )
    if result["symbol"].duplicated().any() or len(result) < 500:
        raise RuntimeError("指数并集出现重复或规模异常")
    return result


def _revision(members: pd.DataFrame, source_hashes: dict[str, str]) -> str:
    """由规范成员表和来源哈希计算 Universe revision。"""
    payload = {
        "members": members.to_dict(orient="records"),
        "source_hashes": source_hashes,
        "membership_mode": "current_snapshot",
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def build_us_current_index_union(
    settings: Settings, universe_id: str = "sp500-nasdaq100-current-union"
) -> tuple[Path, dict[str, Any]]:
    """下载两个当前成分来源并原子发布 Universe revision。"""
    root = settings.universes_root / universe_id / "revisions"
    root.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".build-", dir=root))
    try:
        source_dir = temporary / "sources"
        source_dir.mkdir()
        sp_content = _get(SP500_URL)
        ndx_content = _get(NASDAQ100_URL)
        sp_path = source_dir / "sp500.html"
        ndx_path = source_dir / "nasdaq100.csv"
        sp_path.write_bytes(sp_content)
        ndx_path.write_bytes(ndx_content)
        members = _parse_members(sp_content, ndx_content)
        source_hashes = {
            "sp500": sha256_file(sp_path),
            "nasdaq100": sha256_file(ndx_path),
        }
        revision = _revision(members, source_hashes)
        final = root / revision
        if final.exists():
            raise FileExistsError(f"相同 Universe revision 已存在: {final}")
        members.to_parquet(temporary / "members.parquet", index=False)
        (temporary / "symbols.txt").write_text(
            "".join(f"{symbol}\n" for symbol in members["symbol"]), encoding="utf-8"
        )
        manifest: dict[str, Any] = {
            "schema_version": "1.0",
            "universe_id": universe_id,
            "revision": revision,
            "created_at": datetime.now(UTC).isoformat(),
            "market": "us_equity",
            "membership_mode": "current_snapshot",
            "description": "获取时点的标普 500 与纳斯达克 100 成分股并集",
            "symbol_count": len(members),
            "sources": [
                {"index": "sp500", "url": SP500_URL, "sha256": source_hashes["sp500"]},
                {
                    "index": "nasdaq100",
                    "url": NASDAQ100_URL,
                    "sha256": source_hashes["nasdaq100"],
                },
            ],
            "files": {
                "members": "members.parquet",
                "symbols": "symbols.txt",
            },
            "research_warning": (
                "这是当前成分快照，只能定义下载候选集；历史回测若要求消除成分股"
                "前视偏差，还需要独立的 point-in-time membership Universe。"
            ),
        }
        write_json(temporary / "manifest.json", manifest)
        temporary.rename(final)
        return final, manifest
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def list_universes(settings: Settings) -> list[dict[str, Any]]:
    """扫描并返回所有已发布 Universe revisions。"""
    manifests: list[dict[str, Any]] = []
    for path in sorted(settings.universes_root.glob("*/revisions/*/manifest.json")):
        item = read_json(path)
        item["path"] = str(path.parent)
        manifests.append(item)
    return sorted(manifests, key=lambda item: str(item["created_at"]), reverse=True)


def verify_universe_revision(
    settings: Settings, revision: str, symbols: list[str]
) -> None:
    """验证日线合同保存的 Universe 血缘及其成员，允许静态股票子集。"""
    from qrs.data.assets.paths import verified_dataset_file

    paths = [
        path
        for path in settings.universes_root.glob("*/revisions/*/manifest.json")
        if path.parent.name == revision
    ]
    if len(paths) != 1:
        raise ValueError(f"找不到唯一的冻结 Universe revision: {revision}")
    manifest_path = paths[0]
    manifest = read_json(manifest_path)
    directory = manifest_path.parent
    members = pd.read_parquet(directory / "members.parquet")
    exported = (directory / "symbols.txt").read_text(encoding="utf-8").splitlines()
    hashes = {item["index"]: item["sha256"] for item in manifest["sources"]}
    if (
        manifest["universe_id"] != directory.parents[1].name
        or manifest["revision"] != revision
        or manifest["symbol_count"] != len(exported)
        or members["symbol"].tolist() != exported
        or _revision(members, hashes) != revision
        or not set(symbols).issubset(exported)
    ):
        raise ValueError(
            f"Universe revision 的身份、成员或实验标的未通过核对: {revision}"
        )
    verified_dataset_file(directory, "sources/sp500.html", hashes["sp500"])
    verified_dataset_file(directory, "sources/nasdaq100.csv", hashes["nasdaq100"])


def export_symbols(
    settings: Settings, universe_id: str, revision: str, destination: Path
) -> Path:
    """把冻结 Universe 的供应商 ticker 清单复制到显式目标文件。"""
    source = (
        settings.universes_root / universe_id / "revisions" / revision / "symbols.txt"
    )
    if not source.is_file():
        raise FileNotFoundError(f"Universe revision 不存在: {universe_id}/{revision}")
    if destination.exists():
        raise FileExistsError(f"目标清单已存在，拒绝覆盖: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return destination
