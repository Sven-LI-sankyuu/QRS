"""在账户账本中按来源追加证据，按业务窗口核对可知范围和签收代次。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from qrs.io import file_identity, sha256_file

_capture = ContextVar("execution_budget", default=None)
RULE = "execution-window-v1"


class EvidenceChanged(ValueError):
    """原证据不能继续支持本次操作。"""


@lru_cache(maxsize=512)
def _digest(path, identity):
    """同一进程只对新原件读一遍全文，文件属性只用于缓存失效。"""
    value = sha256_file(path)
    if file_identity(path) != identity:
        raise EvidenceChanged("读取期间原件发生变化")
    return value


def stamp(path):
    """只在本次读取中识别文件替换，持久证据使用原件内容摘要。"""
    if path.is_symlink() or not path.is_file():
        raise EvidenceChanged("原件缺失或为软链接")
    return file_identity(path)


def instant(at):
    """所有索引使用等宽协调世界时。"""
    if at.tzinfo is None:
        raise ValueError("证据范围需要时区")
    return at.astimezone(UTC).isoformat(timespec="microseconds")


def initialize(db):
    """经济行与独立来源分开。每次失败或签收都有范围，最新状态按来源取。"""
    db.executescript("""
    CREATE TABLE IF NOT EXISTS execution_sources(
      identity TEXT, source TEXT, document TEXT, body TEXT, native TEXT, known TEXT,
      moment TEXT, PRIMARY KEY(identity,source,document));
    CREATE INDEX IF NOT EXISTS execution_moments ON execution_sources(moment);
    CREATE TABLE IF NOT EXISTS execution_checks(
      sequence INTEGER PRIMARY KEY, document TEXT, lo TEXT, hi TEXT,
      state TEXT, reason TEXT, checked TEXT, rule TEXT, path TEXT, stamp
          TEXT, account TEXT);
    CREATE INDEX IF NOT EXISTS execution_document ON
        execution_checks(document,lo,sequence);
    CREATE INDEX IF NOT EXISTS execution_scope ON execution_checks(hi,lo);
    """)


def exists(db):
    """无多源证明的账户保持原有模型。"""
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='execution_checks'"
        ).fetchone()
    )


def record(db, document, start, end, state, reason, now, account, *, path=None):
    """原始内容按摘要寻址。重复检查不改变相同输入的首次记录。"""
    key = (document, instant(start), instant(end))
    data = (state, reason, RULE, str(path) if path else None, account)
    prior = db.execute(
        "SELECT state,reason,rule,path,account FROM execution_checks WHERE "
        "document=? AND lo=? AND hi=? ORDER BY sequence DESC LIMIT 1",
        key,
    ).fetchone()
    if not prior or tuple(prior) != data:
        db.execute(
            "INSERT INTO execution_checks(document,lo,hi,state,reason,checked,"
            "rule,path,account) VALUES(?,?,?,?,?,?,?,?,?)",
            (*key, state, reason, instant(now), *data[2:]),
        )


def checks(db, start, end):
    """只查看相交范围内每份原件的当前结论。"""
    return db.execute(
        """SELECT sequence,state,reason,rule,path,stamp,lo,hi,account,document
    FROM execution_checks e WHERE hi>? AND lo<? AND sequence=(
    SELECT MAX(sequence) FROM execution_checks WHERE document=e.document
        AND lo=e.lo AND hi=e.hi)
    ORDER BY lo,sequence""",
        (instant(start), instant(end)),
    ).fetchall()


def version(db, start, end, *, account=None, window=True):
    """在调用方事务内固定相关来源与窗口。对所有可能落入窗口的时刻作判断。"""
    if not exists(db) or end <= start:
        return None
    refs = checks(db, start, end)
    for _, state, reason, rule, path, _, _, _, owner, document in refs:
        if state != "verified" or rule != RULE or account and owner != account:
            raise EvidenceChanged("逐笔来源待核或冲突 " + reason)
        if path:
            source = Path(path)
            if _digest(source, stamp(source)) != document:
                raise EvidenceChanged("已签收原件发生变化")
    lo, hi = instant(start), instant(end)
    if window:
        # 两端的已知值都可能在窗口外，仍需检查夹在两者之间的窗口。
        for bound in (lo, hi):
            if db.execute(
                """SELECT 1 FROM execution_sources a JOIN execution_sources b
                ON a.identity=b.identity WHERE a.moment<? AND b.moment>=? LIMIT 1""",
                (bound, bound),
            ).fetchone():
                raise EvidenceChanged("成交时间跨查询边界，归属不确定")
    rows = db.execute(
        "SELECT rowid FROM execution_sources WHERE moment>=? AND moment<? ORDER BY "
        "rowid",
        (lo, hi),
    ).fetchall()
    return hashlib.sha256(repr((RULE, lo, hi, refs, rows)).encode()).hexdigest()


def add_source(db, row, now, document="", native=None):
    """独立保留每一来源的首见事实。补充原件不能改写旧行或首次可知时间。"""
    data = json.dumps(native or {}, sort_keys=True, default=str)
    db.execute(
        "INSERT OR IGNORE INTO execution_sources VALUES(?,?,?,?,?,?,?)",
        (
            row.entry_id,
            row.source,
            document,
            row.model_dump_json(),
            data,
            instant(now),
            instant(row.occurred_at),
        ),
    )


def quarantine(db, row, now, error, native=None):
    """保留失败回报并阻止该时间段继续依赖旧证明。"""
    key = hashlib.sha256((row.model_dump_json() + str(native)).encode()).hexdigest()
    add_source(db, row, now, key, native)
    for (moment,) in db.execute(
        "SELECT DISTINCT moment FROM execution_sources WHERE identity=?",
        (row.entry_id,),
    ):
        at = datetime.fromisoformat(moment)
        record(
            db, key, at, at + timedelta(seconds=1), "conflict", str(error), now, None
        )


def watermark(db):
    """补证只刷新观察代，不新增经济行或成交事件。"""
    if not exists(db):
        return [0, 0]
    return list(
        db.execute(
            "SELECT (SELECT COALESCE(MAX(sequence),0) FROM execution_checks),(SELECT "
            "COALESCE(MAX(rowid),0) FROM execution_sources)"
        ).fetchone()
    )


def budget_read(broker, database, start, end):
    """从读取交易日流水的同一快照取得证据版本，防止先读旧额度后绑定新版本。"""
    target = {}
    token = _capture.set(target)
    try:
        rows = broker.fetch_statement_entries(start, end)
    finally:
        _capture.reset(token)
    if target:
        if (
            target["interval"] != (start, end)
            or Path(database).resolve() != target["database"]
        ):
            raise EvidenceChanged("预算证据账户或期间不匹配")
        return rows, (start, end, target["version"])
    return rows, None


def bind(database, start, end, digest):
    """只有预算调用链需要跨提交边界保留来源版本。"""
    target = _capture.get()
    if target is not None:
        target.update(
            database=Path(database).resolve(), interval=(start, end), version=digest
        )


def cross_check(database, proof, permit):
    """用短写事务排序反证提交和控制确认，返回客户端前释放数据库锁。"""
    if proof is None:
        permit()
        return
    start, end, expected = proof
    with closing(sqlite3.connect(database, timeout=1)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if version(db, start, end) != expected:
            raise EvidenceChanged("预算证据在发送前变化")
        permit()


def handoff_version(db, start, end):
    """绑定交接涉及的原票、撤单、流水、控制和核验代次。"""
    digest = hashlib.sha256()
    for query in (
        "SELECT * FROM broker_submissions ORDER BY client_id",
        "SELECT * FROM broker_cancellations ORDER BY rowid",
        "SELECT * FROM broker_statement_entries ORDER BY id",
        "SELECT * FROM active_sender WHERE id=1",
        "SELECT MAX(sequence) FROM deployment_kill_switch_events",
    ):
        for row in db.execute(query):
            digest.update(repr(tuple(row)).encode())
    digest.update(str(version(db, start, end)).encode())
    return digest.hexdigest()
