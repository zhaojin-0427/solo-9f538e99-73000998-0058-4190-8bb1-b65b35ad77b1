"""领域逻辑：活字库存、锁版、印次、抽检、拆版归字。

约定
----
* 只排同一字号：库存按「字」记枚数，不区分字号（调用方保证来稿同字号）。
* 空白不占字：建页时用 str.isspace 逐字剔除，只统计实义字符。
* 锁版一次领齐，重字按出现次数领：need 为每字出现次数，整页同时满足才锁。
* 写操作全程 BEGIN IMMEDIATE：两页并发争字时，库级写锁串行化，
  后到者在同一事务内复查余量，绝不会超领。
* 拆版归字时机二选一（app.state.return_policy）：
  - print_complete（默认）：报印成即拆版归字；
  - inspection_pass       ：等抽检通过再拆版，抽检不合格则版仍在。
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from typing import Any

# 页状态
SET = "set"                      # 待排/在制（含已锁版待印）
PRINTED_OUT = "printed_out"      # 已印成，待抽检
INSPECTION_IN = "inspection_in"  # 抽检中（保留态，当前流程直接给结论，预留）
APPROVED = "approved"            # 抽检通过
REJECTED = "rejected"            # 退样

# 印次状态
R_PRINTING = "printing"
R_PRINTED = "printed"
R_INSPECTION = "inspection_in"
R_APPROVED = "approved"
R_REJECTED = "rejected"

RETURN_PRINT = "print_complete"
RETURN_INSPECT = "inspection_pass"


class DomainError(Exception):
    def __init__(self, status_code: int, code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.extra = extra or {}


def count_needs(body: str) -> Counter[str]:
    """正文拆字：空白不占字，其余逐字计数（重字按出现次数）。"""
    return Counter(ch for ch in body if not ch.isspace())


def compose_errata_body(anchor: str, intervals: list[tuple[int, int, str]]) -> str:
    """按“原实印正文坐标”合成待印稿。

    intervals 中每项为 (start, end, replacement)，坐标全部锚定同一次实印正文，
    彼此不得重叠（调用方已校验）。前笔增删文字不会平移后笔坐标：这里始终在
    原始锚文本上按起点排序后逐段拼接，替换段用各自的 replacement。
    """
    parts: list[str] = []
    pos = 0
    for start, end, replacement in sorted(intervals, key=lambda x: (x[0], x[1])):
        parts.append(anchor[pos:start])
        parts.append(replacement)
        pos = end
    parts.append(anchor[pos:])
    return "".join(parts)


def log_event(conn: sqlite3.Connection, kind: str, detail: dict[str, Any],
              page_id: str | None = None, run_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO events(kind, page_id, run_id, detail) VALUES (?,?,?,?)",
        (kind, page_id, run_id, json.dumps(detail, ensure_ascii=False)),
    )


# ---------- 基础资料 ----------

def upsert_sorts(conn: sqlite3.Connection, inventory: dict[str, int]) -> dict[str, int]:
    """登记/增补活字枚数。键不得为空白；只允许上调到不低于已锁存量。"""
    for ch, qty in inventory.items():
        if not ch or ch.isspace():
            raise DomainError(422, "blank_char", "空白不占字，不能作为活字登记")
        if qty < 0:
            raise DomainError(422, "negative_qty", f"字 {ch!r} 枚数不能为负")
    with conn:  # BEGIN IMMEDIATE 由 _tx 统一；这里事务保护 upsert
        conn.execute("BEGIN IMMEDIATE")
        for ch, qty in inventory.items():
            row = conn.execute("SELECT total, held FROM sorts WHERE char=?", (ch,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO sorts(char,total,held) VALUES(?,?,0)", (ch, qty))
            else:
                if qty < row["held"]:
                    raise DomainError(
                        409, "below_held",
                        f"字 {ch!r} 已锁 {row['held']} 枚，总量不能调到 {qty}",
                    )
                conn.execute("UPDATE sorts SET total=? WHERE char=?", (qty, ch))
        log_event(conn, "sorts_upsert", {"inventory": inventory})
    return inventory


def register_page(conn: sqlite3.Connection, page_id: str, body: str) -> dict[str, Any]:
    needs = count_needs(body)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM pages WHERE page_id=?", (page_id,)).fetchone():
            raise DomainError(409, "page_exists", f"页 {page_id} 已存在")
        conn.execute(
            "INSERT INTO pages(page_id, body, status) VALUES(?,?,?)",
            (page_id, body, SET),
        )
        conn.executemany(
            "INSERT INTO page_sorts(page_id,char,need) VALUES(?,?,?)",
            [(page_id, ch, n) for ch, n in sorted(needs.items())],
        )
        log_event(conn, "page_registered",
                  {"body_len": len(body), "needs": dict(needs)}, page_id)
    return {"page_id": page_id, "needs": dict(needs), "blank_excluded": len(body) - sum(needs.values())}


# ---------- 余量与可排判断 ----------

def _free_sorts(conn: sqlite3.Connection) -> dict[str, dict[str, int]]:
    rows = conn.execute("SELECT char,total,held FROM sorts").fetchall()
    return {r["char"]: {"total": r["total"], "held": r["held"], "free": r["total"] - r["held"]}
            for r in rows}


def _page_needs(conn: sqlite3.Connection, page_id: str) -> dict[str, int]:
    rows = conn.execute("SELECT char,need FROM page_sorts WHERE page_id=?", (page_id,)).fetchall()
    return {r["char"]: r["need"] for r in rows}


def _shortages(needs: dict[str, int], free: dict[str, dict[str, int]]) -> dict[str, int]:
    """返回缺字表：字 -> 还差几枚（未登记的字视为库存 0）。"""
    out: dict[str, int] = {}
    for ch, need in needs.items():
        avail = free.get(ch, {}).get("free", 0)
        if avail < need:
            out[ch] = need - avail
    return out


def list_lockable(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """现在可排的页：状态为 set、尚未锁版、且活字余量一次领得齐。"""
    free = _free_sorts(conn)
    pages = conn.execute(
        "SELECT page_id FROM pages WHERE status=? ORDER BY page_id", (SET,)
    ).fetchall()
    result = []
    for p in pages:
        pid = p["page_id"]
        if conn.execute("SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone():
            continue  # 已锁版，不算“可排”
        needs = _page_needs(conn, pid)
        short = _shortages(needs, free)
        result.append({
            "page_id": pid,
            "can_lock_now": not short,
            "needs": needs,
            "shortages": short,
        })
    return result


# ---------- 锁版 / 重印 ----------

def _draw_sorts(conn: sqlite3.Connection, page_id: str, needs: dict[str, int]) -> None:
    """在已持有 IMMEDIATE 写锁的事务内领字；任一字不足整页不锁。"""
    shortages = _shortages(needs, _free_sorts(conn))
    if shortages:
        raise DomainError(409, "insufficient_sorts",
                          f"页 {page_id} 活字不足，不能锁版",
                          {"shortages": shortages})
    conn.execute("INSERT INTO lockups(page_id) VALUES(?)", (page_id,))
    conn.executemany(
        "INSERT INTO lockup_sorts(page_id,char,qty) VALUES(?,?,?)",
        [(page_id, ch, n) for ch, n in sorted(needs.items())],
    )
    for ch, n in needs.items():
        conn.execute("UPDATE sorts SET held=held+? WHERE char=?", (n, ch))


def _open_run(conn: sqlite3.Connection, page_id: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(run_no),0)+1 AS next_no FROM runs WHERE page_id=?", (page_id,)
    ).fetchone()
    run_no = row["next_no"]
    cur = conn.execute(
        "INSERT INTO runs(page_id,run_no,status) VALUES(?,?,?)",
        (page_id, run_no, R_PRINTING),
    )
    run_id = int(cur.lastrowid)
    # 定格“开印时正文”：首印是登记原稿；重印时 pages.body 已是勘误合成的待印稿。
    body_row = conn.execute("SELECT body FROM pages WHERE page_id=?", (page_id,)).fetchone()
    conn.execute(
        "INSERT INTO run_texts(run_id, body) VALUES(?,?)",
        (run_id, body_row["body"] if body_row is not None else ""),
    )
    return run_id


def lock_page(conn: sqlite3.Connection, page_id: str) -> dict[str, Any]:
    """首次锁版：一次领齐活字并开第 1 印次。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        page = conn.execute("SELECT status FROM pages WHERE page_id=?", (page_id,)).fetchone()
        if page is None:
            raise DomainError(404, "page_not_found", f"页 {page_id} 不存在")
        if page["status"] != SET:
            raise DomainError(409, "page_not_set",
                              f"页 {page_id} 当前状态 {page['status']}，不能新锁版")
        if conn.execute("SELECT 1 FROM lockups WHERE page_id=?", (page_id,)).fetchone():
            raise DomainError(409, "already_locked", f"页 {page_id} 已锁版")
        needs = _page_needs(conn, page_id)
        _draw_sorts(conn, page_id, needs)
        run_id = _open_run(conn, page_id)
        log_event(conn, "locked", {"needs": needs, "run_id": run_id}, page_id, run_id)
    return _run_view(conn, run_id)


def request_reprint(conn: sqlite3.Connection, page_id: str) -> dict[str, Any]:
    """退样后请求重印：有版用原版；拆过则重新领字，缺字则等。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        page = conn.execute("SELECT * FROM pages WHERE page_id=?", (page_id,)).fetchone()
        if page is None:
            raise DomainError(404, "page_not_found", f"页 {page_id} 不存在")
        if page["status"] != REJECTED:
            raise DomainError(409, "not_rejected",
                              f"页 {page_id} 状态 {page['status']}，仅退样页可请印重印")
        has_lockup = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)
        ).fetchone() is not None

        if has_lockup:
            run_id = _open_run(conn, page_id)
            conn.execute("UPDATE pages SET status=?, reject_reason=NULL WHERE page_id=?",
                         (SET, page_id))
            log_event(conn, "reprint_reuse_form",
                      {"reason": "原版未拆，直接重印", "run_id": run_id}, page_id, run_id)
            return {"started": True, "mode": "reuse_existing_form", **_run_view(conn, run_id)}

        needs = _page_needs(conn, page_id)
        shortages = _shortages(needs, _free_sorts(conn))
        if shortages:
            log_event(conn, "reprint_waiting",
                      {"reason": "版已拆，重新领字但缺字", "shortages": shortages}, page_id)
            raise DomainError(409, "waiting_for_sorts",
                              f"页 {page_id} 版已拆，重新领字缺字，等待补字",
                              {"shortages": shortages, "started": False})
        _draw_sorts(conn, page_id, needs)
        run_id = _open_run(conn, page_id)
        conn.execute("UPDATE pages SET status=?, reject_reason=NULL WHERE page_id=?",
                     (SET, page_id))
        log_event(conn, "reprint_redraw",
                  {"reason": "版已拆，重新领字锁版", "needs": needs, "run_id": run_id},
                  page_id, run_id)
        return {"started": True, "mode": "redraw_sorts", **_run_view(conn, run_id)}


# ---------- 印成 / 抽检 ----------

def _get_run(conn: sqlite3.Connection, page_id: str, run_no: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM runs WHERE page_id=? AND run_no=?", (page_id, run_no)
    ).fetchone()
    if row is None:
        raise DomainError(404, "run_not_found",
                          f"页 {page_id} 第 {run_no} 印次不存在")
    return row


def _distribute_sorts(conn: sqlite3.Connection, page_id: str) -> dict[str, int]:
    """拆版归字：按锁版记录逐字退回 held，删版。"""
    rows = conn.execute("SELECT char,qty FROM lockup_sorts WHERE page_id=?", (page_id,)).fetchall()
    returned = {r["char"]: r["qty"] for r in rows}
    for r in rows:
        conn.execute("UPDATE sorts SET held=held-? WHERE char=?", (r["qty"], r["char"]))
    conn.execute("DELETE FROM lockup_sorts WHERE page_id=?", (page_id,))
    conn.execute("DELETE FROM lockups WHERE page_id=?", (page_id,))
    return returned


def report_printed(conn: sqlite3.Connection, page_id: str, run_no: int,
                   return_policy: str) -> dict[str, Any]:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        run = _get_run(conn, page_id, run_no)
        if run["status"] != R_PRINTING:
            # 旧回报：不动当前版、不再次归字
            raise DomainError(409, "run_not_open",
                              f"印次 {run_no} 状态为 {run['status']}，拒收印成回报",
                              {"current_status": run["status"]})
        conn.execute(
            "UPDATE runs SET status=?, printed_at=datetime('now') WHERE run_id=?",
            (R_PRINTED, run["run_id"]),
        )
        conn.execute("UPDATE pages SET status=? WHERE page_id=?", (PRINTED_OUT, page_id))
        detail: dict[str, Any] = {"run_no": run_no}
        if return_policy == RETURN_PRINT:
            returned = _distribute_sorts(conn, page_id)
            detail["distributed"] = returned
            detail["policy"] = RETURN_PRINT
        else:
            detail["distributed"] = None
            detail["policy"] = RETURN_INSPECT
        log_event(conn, "printed", detail, page_id, run["run_id"])
    return _run_view(conn, run["run_id"])


def report_inspection(conn: sqlite3.Connection, page_id: str, run_no: int,
                      ok: bool, reason: str | None, return_policy: str) -> dict[str, Any]:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        run = _get_run(conn, page_id, run_no)
        if run["status"] != R_PRINTED:
            raise DomainError(409, "run_not_awaiting_inspection",
                              f"印次 {run_no} 状态为 {run['status']}，不能抽检",
                              {"current_status": run["status"]})
        if ok:
            conn.execute(
                "UPDATE runs SET status=?,result='ok',inspected_at=datetime('now') WHERE run_id=?",
                (R_APPROVED, run["run_id"]),
            )
            conn.execute("UPDATE pages SET status=? WHERE page_id=?", (APPROVED, page_id))
            detail: dict[str, Any] = {"run_no": run_no, "result": "ok"}
            if return_policy == RETURN_INSPECT:
                detail["distributed"] = _distribute_sorts(conn, page_id)
                detail["policy"] = RETURN_INSPECT
            else:
                detail["distributed"] = None
                detail["policy"] = RETURN_PRINT
            log_event(conn, "inspection_approved", detail, page_id, run["run_id"])
        else:
            conn.execute(
                "UPDATE runs SET status=?,result='rejected',reject_reason=?,"
                "inspected_at=datetime('now') WHERE run_id=?",
                (R_REJECTED, reason, run["run_id"]),
            )
            conn.execute("UPDATE pages SET status=?,reject_reason=? WHERE page_id=?",
                         (REJECTED, reason, page_id))
            # 退样不拆版：版在就用原版重印；若此前印成时已拆，则重印时重新领字
            log_event(conn, "inspection_rejected",
                      {"run_no": run_no, "reason": reason,
                       "form_intact": conn.execute(
                           "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)).fetchone() is not None},
                      page_id, run["run_id"])
    return _run_view(conn, run["run_id"])


# ---------- 勘误确认（退样校样 → 合成待印稿） ----------

def _run_body(conn: sqlite3.Connection, run: sqlite3.Row, page: sqlite3.Row) -> str:
    """某印次实印正文：优先开印快照；旧库未回填时退化为 pages.body（基线从不改稿）。"""
    snap = conn.execute(
        "SELECT body FROM run_texts WHERE run_id=?", (run["run_id"],)
    ).fetchone()
    if snap is not None:
        return snap["body"]
    return page["body"]


def _eligible_errata_proof(
    conn: sqlite3.Connection,
) -> tuple[sqlite3.Row, sqlite3.Row, int] | None:
    """定位“最近一次已退样且尚未开新印次的校样”。

    退样先后以 inspection_rejected 流水的自增 id 为准（比秒级时间戳可靠）；
    再跳过退样后已请印重印（页状态回到 set、已有更新印次）的校样，
    取仍处于 rejected 的最新一笔。返回 (pages 行, 被退印次 runs 行, 退样事件 id)。
    """
    rejects = conn.execute(
        "SELECT id, page_id, run_id FROM events "
        "WHERE kind='inspection_rejected' ORDER BY id DESC"
    ).fetchall()
    for ev in rejects:
        page = conn.execute(
            "SELECT * FROM pages WHERE page_id=?", (ev["page_id"],)
        ).fetchone()
        if page is None or page["status"] != REJECTED:
            continue
        run = conn.execute(
            "SELECT * FROM runs WHERE run_id=?", (ev["run_id"],)
        ).fetchone()
        if run is None or run["status"] != R_REJECTED:
            continue
        latest_no = conn.execute(
            "SELECT MAX(run_no) AS m FROM runs WHERE page_id=?", (page["page_id"],)
        ).fetchone()["m"]
        if latest_no != run["run_no"]:
            continue  # 退样后已开新印次
        return page, run, int(ev["id"])
    return None


def _errata_view(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    try:
        d["adjustment"] = json.loads(d.get("adjustment") or "{}")
    except (TypeError, json.JSONDecodeError):
        pass
    return d


def current_errata_proof(conn: sqlite3.Connection) -> dict[str, Any]:
    """当前可受理勘误的校样（最近一次退样且未开新印次）；没有则 eligible=None。"""
    el = _eligible_errata_proof(conn)
    if el is None:
        return {"eligible": None}
    page, run, _ = el
    count = conn.execute(
        "SELECT COUNT(*) AS c FROM errata WHERE page_id=? AND run_no=?",
        (page["page_id"], run["run_no"]),
    ).fetchone()["c"]
    return {
        "eligible": {
            "page_id": page["page_id"],
            "run_no": run["run_no"],
            "run_id": run["run_id"],
            "reject_reason": run["reject_reason"],
            "rejected_at": run["inspected_at"],
            "anchor_body": _run_body(conn, run, page),
            "errata_count": int(count),
        }
    }


def list_errata(conn: sqlite3.Connection, page_id: str | None = None) -> list[dict[str, Any]]:
    if page_id:
        rows = conn.execute(
            "SELECT * FROM errata WHERE page_id=? ORDER BY id", (page_id,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM errata ORDER BY id").fetchall()
    return [_errata_view(r) for r in rows]


def confirm_errata(
    conn: sqlite3.Connection,
    page_id: str,
    run_no: int,
    start: int,
    end: int,
    replacement: str,
) -> dict[str, Any]:
    """确认一笔勘误。

    全部校验与差额测算在同一个 BEGIN IMMEDIATE 事务内完成；任何一步拒收
    （资格不符/越界/区间重叠/留版缺字）都抛 DomainError，事务回滚，
    正文、需字、版、库存、勘误记录均保持原样。
    """
    with conn:
        conn.execute("BEGIN IMMEDIATE")

        page = conn.execute("SELECT * FROM pages WHERE page_id=?", (page_id,)).fetchone()
        if page is None:
            raise DomainError(404, "page_not_found", f"页 {page_id} 不存在")
        run = conn.execute(
            "SELECT * FROM runs WHERE page_id=? AND run_no=?", (page_id, run_no)
        ).fetchone()
        if run is None:
            raise DomainError(404, "run_not_found",
                              f"页 {page_id} 第 {run_no} 印次不存在")

        eligible = _eligible_errata_proof(conn)
        if eligible is None:
            raise DomainError(
                409, "errata_proof_not_eligible",
                "当前没有“已退样且尚未开新印次”的校样，不能确认勘误",
                {"requested": {"page_id": page_id, "run_no": run_no}},
            )
        epage, erun, _ = eligible
        if epage["page_id"] != page_id or erun["run_no"] != run_no:
            raise DomainError(
                409, "errata_only_latest_returned",
                f"勘误只受理最近一次已退样且尚未开新印次的校样："
                f"当前为页 {epage['page_id']} 第 {erun['run_no']} 印次；"
                f"请求的是页 {page_id} 第 {run_no} 印次",
                {
                    "eligible": {"page_id": epage["page_id"], "run_no": erun["run_no"]},
                    "requested": {"page_id": page_id, "run_no": run_no},
                },
            )

        anchor = _run_body(conn, erun, epage)
        anchor_len = len(anchor)  # Python 下标即 Unicode 码位
        if end > anchor_len:
            raise DomainError(
                409, "errata_range_out_of_bounds",
                f"区间 [{start},{end}) 超出第 {run_no} 印次实印正文长度 {anchor_len}"
                "（Unicode 码位，含空白）",
                {"length": anchor_len, "start": start, "end": end},
            )

        old_rows = conn.execute(
            "SELECT * FROM errata WHERE page_id=? AND run_no=? ORDER BY seq, id",
            (page_id, run_no),
        ).fetchall()

        # 重叠判定：半开区间相交条件 start < old_end AND old_start < end
        conflicts: list[dict[str, Any]] = []
        for old in old_rows:
            if start < old["end_idx"] and old["start_idx"] < end:
                conflicts.append({
                    "errata_id": old["id"],
                    "seq": old["seq"],
                    "start": old["start_idx"],
                    "end": old["end_idx"],
                    "replacement": old["replacement"],
                    "overlap_start": max(start, old["start_idx"]),
                    "overlap_end": min(end, old["end_idx"]),
                })
        if conflicts:
            raise DomainError(
                409, "errata_interval_overlap",
                "勘误区间与已确认区间重叠，整笔拒收（各笔均须按原实印坐标互不重叠）",
                {"requested": {"start": start, "end": end}, "conflicts": conflicts},
            )

        # 始终以锚定实印正文 + 全部区间（含本笔）重新合成，不做平移后的字符串改写
        intervals = [(r["start_idx"], r["end_idx"], r["replacement"]) for r in old_rows]
        intervals.append((start, end, replacement))
        synthesized = compose_errata_body(anchor, intervals)
        new_needs = count_needs(synthesized)

        lockup = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (page_id,)
        ).fetchone()
        drawn: dict[str, int] = {}
        returned: dict[str, int] = {}
        delta: dict[str, int] = {}
        form_mode = "split_form"

        if lockup is not None:
            # 留版页：按“改后需字 vs 现版用字（lockup_sorts）”的差额当场领还
            form_mode = "retain_form"
            plate = {
                r["char"]: r["qty"]
                for r in conn.execute(
                    "SELECT char,qty FROM lockup_sorts WHERE page_id=?", (page_id,)
                ).fetchall()
            }
            for ch in set(plate) | set(new_needs):
                diff = int(new_needs.get(ch, 0)) - int(plate.get(ch, 0))
                if diff > 0:
                    drawn[ch] = diff
                    delta[ch] = diff
                elif diff < 0:
                    returned[ch] = -diff
                    delta[ch] = diff

            free = _free_sorts(conn)
            shortages = {
                ch: need_more - free.get(ch, {}).get("free", 0)
                for ch, need_more in drawn.items()
                if free.get(ch, {}).get("free", 0) < need_more
            }
            if shortages:
                # 任何写操作尚未发生；抛错即整体回滚，库与勘误记录全不改
                raise DomainError(
                    409, "errata_shortage",
                    f"页 {page_id} 留版改稿需补领活字但库存不足，整笔勘误退回",
                    {"shortages": shortages, "page_id": page_id, "run_no": run_no,
                     "drawn_required": drawn},
                )

            for ch, diff in delta.items():
                conn.execute(
                    "UPDATE sorts SET held=held+? WHERE char=?", (diff, ch)
                )
            conn.execute("DELETE FROM lockup_sorts WHERE page_id=?", (page_id,))
            conn.executemany(
                "INSERT INTO lockup_sorts(page_id,char,qty) VALUES(?,?,?)",
                [(page_id, ch, n) for ch, n in sorted(new_needs.items())],
            )

        adjustment = {"drawn": drawn, "returned": returned, "delta": delta}

        # 正文与需字无论留版/拆版都更新为最新合成稿
        conn.execute("UPDATE pages SET body=? WHERE page_id=?", (synthesized, page_id))
        conn.execute("DELETE FROM page_sorts WHERE page_id=?", (page_id,))
        conn.executemany(
            "INSERT INTO page_sorts(page_id,char,need) VALUES(?,?,?)",
            [(page_id, ch, n) for ch, n in sorted(new_needs.items())],
        )

        seq = int(conn.execute(
            "SELECT COALESCE(MAX(seq),0)+1 AS s FROM errata WHERE page_id=? AND run_no=?",
            (page_id, run_no),
        ).fetchone()["s"])
        cur = conn.execute(
            "INSERT INTO errata(page_id,run_no,run_id,seq,start_idx,end_idx,"
            "replacement,original_slice,synthesized_body,adjustment) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (page_id, run_no, erun["run_id"], seq, start, end, replacement,
             anchor[start:end], synthesized,
             json.dumps(adjustment, ensure_ascii=False)),
        )
        errata_id = int(cur.lastrowid)
        log_event(
            conn, "errata_confirmed",
            {
                "page_id": page_id, "run_no": run_no, "seq": seq,
                "interval": [start, end], "replacement": replacement,
                "original_slice": anchor[start:end],
                "synthesized_body": synthesized,
                "form_mode": form_mode, "adjustment": adjustment,
            },
            page_id, erun["run_id"],
        )

    return {
        "ok": True,
        "errata_id": errata_id,
        "seq": seq,
        "page_id": page_id,
        "run_no": run_no,
        "interval": {"start": start, "end": end},
        "replacement": replacement,
        "original_slice": anchor[start:end],
        "anchor_body": anchor,
        "synthesized_body": synthesized,
        "body": synthesized,
        "needs": dict(new_needs),
        "form_mode": form_mode,
        "drawn": drawn,
        "returned": returned,
        "sorts_adjustment": adjustment,
        "note": (
            "留版页已按差额当场领还活字"
            if form_mode == "retain_form"
            else "版已拆：本次只更新正文与需字，重印时按新稿重新领字"
        ),
    }


# ---------- 查询 ----------

def _run_view(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    r = conn.execute("SELECT run_id,page_id,run_no,status,result,reject_reason,"
                     "created_at,printed_at,inspected_at FROM runs WHERE run_id=?",
                     (run_id,)).fetchone()
    return dict(r)


def reprint_readiness(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """待重印页能否开印。"""
    free = _free_sorts(conn)
    out = []
    for p in conn.execute("SELECT * FROM pages WHERE status=? ORDER BY page_id", (REJECTED,)):
        pid = p["page_id"]
        has_lockup = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone() is not None
        item: dict[str, Any] = {
            "page_id": pid,
            "reject_reason": p["reject_reason"],
            "form_intact": has_lockup,
        }
        if has_lockup:
            item.update(can_start=True, mode="reuse_existing_form", shortages={})
        else:
            short = _shortages(_page_needs(conn, pid), free)
            item.update(can_start=not short, mode="redraw_sorts", shortages=short)
        out.append(item)
    return out


def get_status(conn: sqlite3.Connection) -> dict[str, Any]:
    inventory = _free_sorts(conn)
    pages = []
    for p in conn.execute("SELECT * FROM pages ORDER BY page_id"):
        pid = p["page_id"]
        locked = conn.execute(
            "SELECT 1 FROM lockups WHERE page_id=?", (pid,)).fetchone() is not None
        errata_count = conn.execute(
            "SELECT COUNT(*) AS c FROM errata WHERE page_id=?", (pid,)).fetchone()["c"]
        pages.append({
            "page_id": pid,
            "status": p["status"],
            "reject_reason": p["reject_reason"],
            "locked": locked,
            "body": p["body"],
            "errata_count": int(errata_count),
            "needs": _page_needs(conn, pid),
        })
    runs = [dict(r) for r in conn.execute(
        "SELECT run_id,page_id,run_no,status,result,reject_reason FROM runs ORDER BY run_id")]
    return {
        "inventory": inventory,
        "pages": pages,
        "lockable_pages": list_lockable(conn),
        "reprint_readiness": reprint_readiness(conn),
        "runs": runs,
        "current_errata_proof": current_errata_proof(conn)["eligible"],
    }


def list_runs(conn: sqlite3.Connection, page_id: str | None = None) -> list[dict[str, Any]]:
    """印次清单；body 为该印次开印时定格的正文（旧库印次由迁移回填）。"""
    if page_id:
        rows = conn.execute(
            "SELECT r.*, rt.body AS body FROM runs r "
            "LEFT JOIN run_texts rt ON rt.run_id=r.run_id "
            "WHERE r.page_id=? ORDER BY r.run_no", (page_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT r.*, rt.body AS body FROM runs r "
            "LEFT JOIN run_texts rt ON rt.run_id=r.run_id ORDER BY r.run_id").fetchall()
    return [dict(r) for r in rows]


def list_events(conn: sqlite3.Connection, limit: int = 100) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT id,at,kind,page_id,run_id,detail FROM events ORDER BY id DESC LIMIT ?",
        (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["detail"] = json.loads(d["detail"])
        except (TypeError, json.JSONDecodeError):
            pass
        out.append(d)
    return out


def reset_all(conn: sqlite3.Connection) -> None:
    """演示用清场：删尽库内数据（文件保留）。"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        # 先删带外键依赖的新表，再删 runs/pages 等父表
        for t in ("events", "errata", "run_texts", "runs",
                  "lockup_sorts", "lockups", "page_sorts", "pages", "sorts"):
            conn.execute(f"DELETE FROM {t}")
        log_event(conn, "reset", {})
