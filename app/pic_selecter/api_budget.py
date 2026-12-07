"""本机后端共享的请求额度。只存账户摘要，不存密钥或照片信息。"""
import os
import json
import uuid
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import time


def path():
    from .scheduler_v2 import history_path
    return Path(os.environ.get("SHIGUANG_SCHEDULER_BUDGET", str(history_path().with_name("api_budget.sqlite3"))))


@contextmanager
def _connect():
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(target, timeout=.2)
    db.execute("CREATE TABLE IF NOT EXISTS leases (id TEXT PRIMARY KEY, account TEXT, model TEXT, context TEXT, "
               "pid INTEGER, created REAL, expires REAL, active INTEGER, tokens REAL, requests INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS lease_account ON leases(account,created)")
    if "connection" not in {r[1] for r in db.execute("PRAGMA table_info(leases)")}:
        try:
            db.execute("ALTER TABLE leases ADD COLUMN connection TEXT DEFAULT ''")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    db.execute("CREATE TABLE IF NOT EXISTS attempts (id TEXT PRIMARY KEY, lease TEXT, account TEXT, "
               "created REAL, tokens REAL, known INTEGER, sent INTEGER, attempt_id TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS attempt_account ON attempts(account,created)")
    db.execute("CREATE TABLE IF NOT EXISTS flights (key TEXT PRIMARY KEY, lease TEXT, deadline REAL, "
               "state TEXT, result TEXT, updated REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS health (key TEXT PRIMARY KEY, data TEXT)")
    os.chmod(target, 0o600)
    try:
        with db:
            yield db
    finally:
        db.close()


def _usage(db, account, now):
    # 旧版租约仍计入窗口，升级不会暂时清空已消耗额度。
    return db.execute("SELECT created,tokens,1 FROM attempts WHERE account=? AND created>? UNION ALL "
        "SELECT created,tokens,requests FROM leases WHERE account=? AND created>? "
        "AND NOT EXISTS(SELECT 1 FROM attempts WHERE attempts.lease=leases.id)",
        (account, now-60, account, now-60)).fetchall()


def _quota_reason(rows, estimate, rpm, tpm, now):
    if tpm and estimate > tpm:
        return "oversized"
    if rpm and (sum(r[2] for r in rows) >= rpm or rows and now-max(r[0] for r in rows) < 60/rpm):
        return "rate"
    if tpm and sum(r[1] for r in rows)+estimate > tpm:
        return "tokens"


def _flight(db, key, now):
    row = db.execute("SELECT state,result,deadline FROM flights WHERE key=?", (key,)).fetchone()
    if row and row[0] == "done":
        return "done", json.loads(row[1])
    if row and row[0] == "active" and row[2] > now:
        return "active", row[2]
    return "new", None


def flight(key):
    with _connect() as db:
        return _flight(db, key, time.time())


def reserve(ticket, limits, rpm=0, tpm=0, now=None, *, global_limit=0):
    now = time.time() if now is None else now
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE leases SET active=0 WHERE active=1 AND expires<=?", (now,))
        # 后端崩溃后及时释放名额；已发送请求的分钟用量仍保留。
        for (pid,) in db.execute("SELECT DISTINCT pid FROM leases WHERE active=1 AND pid!=?", (os.getpid(),)):
            if os.name == "nt":
                continue  # Windows不支持POSIX信号0；崩溃名额由租约到期释放。
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                db.execute("UPDATE leases SET active=0 WHERE pid=?", (pid,))
            except PermissionError:
                pass
        db.execute("DELETE FROM leases WHERE active=0 AND created<=?", (now-60,))
        db.execute("DELETE FROM attempts WHERE created<=? AND lease NOT IN (SELECT id FROM leases WHERE active=1)", (now-60,))
        db.execute("DELETE FROM flights WHERE updated<?", (now-7*86400,))
        if any(_flight(db, key, now)[0] != "new" for key in ticket.get("flight_keys", ())):
            return "flight"
        if global_limit and db.execute("SELECT COUNT(*) FROM leases WHERE active=1").fetchone()[0] >= global_limit:
            return "concurrency"
        rows = db.execute("SELECT model,context,active,tokens,requests,created FROM leases WHERE account=?",
                          (ticket["account"],)).fetchall()
        counts = (sum(r[2] for r in rows), sum(r[2] for r in rows if r[0] == ticket["model"]),
                  sum(r[2] for r in rows if r[0] == ticket["model"] and r[1] == ticket["context"]))
        if any(count >= limit for count, limit in zip(counts, limits[:2]+limits[-1:])):
            return "concurrency"
        connection = ticket.get("connection", "")
        if connection and db.execute("SELECT COUNT(*) FROM leases WHERE connection=? AND active=1", (connection,)).fetchone()[0] >= (ticket.get("connection_limit") or ticket.get("max_concurrency") or global_limit or 32):
            return "concurrency"
        estimate = ticket["estimated_tokens"]
        reason = _quota_reason(_usage(db, ticket["account"], now), estimate, rpm, tpm, now)
        if reason:
            return reason
        for key in ticket.get("probe_scopes", ()):
            row = db.execute("SELECT data FROM health WHERE key=?", (key,)).fetchone()
            state = json.loads(row[0]) if row else {}
            if state.get("probe_lease") and db.execute("SELECT 1 FROM leases WHERE id=? AND active=1", (state["probe_lease"],)).fetchone():
                return "cooldown"
        deadline = now+ticket.get("request_timeout", 180)+15
        db.execute("INSERT INTO leases VALUES(?,?,?,?,?,?,?,?,?,?,?)", (ticket["id"], ticket["account"],
            ticket["model"], ticket["context"], os.getpid(), now, deadline, 1, estimate, 1, connection))
        db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)", (ticket["id"], ticket["id"], ticket["account"], now, estimate, 0, 0, None))
        for key in ticket.get("flight_keys", ()):
            db.execute("INSERT OR REPLACE INTO flights VALUES(?,?,?,?,?,?)", (key, ticket["id"], deadline, "active", None, now))
        for key in ticket.get("probe_scopes", ()):
            row = db.execute("SELECT data FROM health WHERE key=?", (key,)).fetchone()
            if row:
                state = json.loads(row[0]); state["probe_lease"] = ticket["id"]
                db.execute("UPDATE health SET data=? WHERE key=?", (json.dumps(state), key))
    return None


def extra_attempt(ticket, rpm=0, tpm=0):
    """参数兼容回退也是一次物理请求；超额则交回调度器稍后再发。"""
    now = time.time()
    with _connect() as db:
        db.execute("BEGIN IMMEDIATE")
        estimate = ticket["estimated_tokens"]
        if _quota_reason(_usage(db, ticket["account"], now), estimate, rpm, tpm, now):
            return False
        ident = uuid.uuid4().hex
        db.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?,?,?)", (ident, ticket["id"], ticket["account"], now, estimate, 0, 0, None))
        ticket["budget_attempt"] = ident
        db.execute("UPDATE leases SET requests=requests+1,tokens=tokens+? WHERE id=?", (estimate, ticket["id"]))
    return True


def start_attempt(ticket, attempt_id):
    now = time.time()
    with _connect() as db:
        db.execute("UPDATE attempts SET sent=1,attempt_id=?,created=? WHERE id=?", (attempt_id, now, ticket.get("budget_attempt", ticket["id"])))
        deadline = now+ticket.get("request_timeout", 180)+15
        db.execute("UPDATE leases SET expires=? WHERE id=?", (deadline, ticket["id"]))
        db.execute("UPDATE flights SET deadline=? WHERE lease=? AND state='active'", (deadline, ticket["id"]))


def record_usage(ticket, attempt_id, tokens):
    with _connect() as db:
        db.execute("UPDATE attempts SET tokens=?,known=? WHERE lease=? AND attempt_id=?",
                   (tokens if tokens is not None else ticket["estimated_tokens"], int(tokens is not None), ticket["id"], attempt_id))
    ticket["budget_recorded"] = True


def release(ticket):
    if not ticket.get("reserved"):
        return
    with _connect() as db:
        # 未知usage保留估算；失败请求可能已由服务端计费。
        tokens = ticket.get("used_tokens", 0) + ticket["estimated_tokens"] * ticket.get("unknown_attempts", 0)
        if not ticket.get("physical_attempts"):
            tokens = ticket["estimated_tokens"]
        db.execute("UPDATE leases SET active=0,tokens=? WHERE id=?", (tokens, ticket["id"]))
        if not ticket.get("budget_recorded"):
            db.execute("UPDATE attempts SET tokens=? WHERE id=?", (tokens, ticket["id"]))


def finish_flights(ticket, outcomes=None):
    with _connect() as db:
        for index, key in enumerate(ticket.get("flight_keys", ())):
            value = outcomes[index] if outcomes is not None else None
            try:
                if outcomes is None or isinstance(value, dict) and (value.get("invalid") or value.get("changed")):
                    raise ValueError("没有可复用的有效结果")
                encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError):
                db.execute("DELETE FROM flights WHERE key=? AND lease=?", (key, ticket["id"]))
            else:
                db.execute("UPDATE flights SET state='done',result=?,updated=? WHERE key=? AND lease=?",
                           (encoded, time.time(), key, ticket["id"]))


def acknowledge(keys):
    with _connect() as db:
        db.executemany("DELETE FROM flights WHERE key=? AND state='done'", ((key,) for key in keys))


def health_read(keys):
    with _connect() as db:
        return {key:json.loads(row[0]) for key in keys
                if (row := db.execute("SELECT data FROM health WHERE key=?", (key,)).fetchone())}


def health_write(key, value):
    with _connect() as db:
        if value is None:
            db.execute("DELETE FROM health WHERE key=?", (key,))
        else:
            db.execute("INSERT OR REPLACE INTO health VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))


def quota(name):
    try:
        return max(0, int(os.environ.get(name, "0")))
    except (ValueError, TypeError):
        return 0
