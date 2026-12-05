"""勘误确认（POST /errata）专项测试。

覆盖题面要求的三个必测场景：
1. 前笔变长后，后笔仍按原实印坐标定位合成；
2. 与已确认区间重叠 -> 冲突拒收；
3. 留版页改稿缺字 -> 缺字表 + 整笔退回（正文/需字/版/库存/勘误记录全不改）。
另覆盖：空替换删除、越界、资格闸门、重启续办、旧 SQLite 库印次回填迁移、并发冲突。
"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier


# 一个带空白的实印正文：下标 0 原 / 1 空格 / 2 文 / 3 甲 / 4 乙（长度 5，码位计）
ANCHOR = "原 文甲乙"


def _setup_returned_split(client, body: str = ANCHOR, sorts: dict | None = None,
                          page_id: str = "p1", reason: str = "错字") -> None:
    """默认 print_complete 策略：锁版→印成（拆版归字）→抽检退样，页处于拆版退样态。"""
    client.post("/sorts", json={"sorts": sorts or {"原": 3, "文": 3, "甲": 3, "乙": 3}})
    r = client.post("/pages", json={"page_id": page_id, "body": body})
    assert r.status_code == 200, r.text
    assert client.post(f"/pages/{page_id}/lock").status_code == 200
    assert client.post(f"/pages/{page_id}/printed", json={"run_no": 1}).status_code == 200
    r = client.post(f"/pages/{page_id}/inspection",
                    json={"run_no": 1, "ok": False, "reason": reason})
    assert r.status_code == 200, r.text


def _inventory(client) -> dict:
    return client.get("/status").json()["inventory"]


# ---------- 场景一：前笔变长，后笔仍按原坐标合成 ----------

def test_later_errata_uses_original_coordinates_after_earlier_growth(client):
    _setup_returned_split(client)

    cur = client.get("/errata/current").json()["eligible"]
    assert cur["page_id"] == "p1" and cur["run_no"] == 1
    assert cur["anchor_body"] == ANCHOR and cur["errata_count"] == 0

    # 第 1 笔：原坐标 [3,4) 是「甲」，替换成「甲甲」——正文变长
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 3, "end": 4, "replacement": "甲甲"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["synthesized_body"] == "原 文甲甲乙"          # 原 文 + 甲甲 + 乙
    assert d["needs"] == {"原": 1, "文": 1, "甲": 2, "乙": 1}
    assert d["form_mode"] == "split_form"
    assert d["drawn"] == {} and d["returned"] == {}        # 拆版页不动库存/版
    # 印成时已归字，勘误只改稿，held 仍全 0
    inv = _inventory(client)
    assert inv["甲"]["held"] == 0 and inv["乙"]["held"] == 0

    # 第 2 笔：前笔已把字符串拉长，但本笔仍用【原实印坐标】[4,5) 命中原「乙」
    # （若按改后文本平移，下标 5 才是乙；这里坚持原坐标 4）
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 4, "end": 5, "replacement": "乙乙乙"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["synthesized_body"] == "原 文甲甲乙乙乙"
    assert d["needs"] == {"原": 1, "文": 1, "甲": 2, "乙": 3}

    # 第 3 笔：区间落在空白字符 [1,2)，替换为空 = 删掉那个空格；空白不占字
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 1, "end": 2, "replacement": ""})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["synthesized_body"] == "原文甲甲乙乙乙"
    assert " " not in d["synthesized_body"]
    assert d["needs"] == {"原": 1, "文": 1, "甲": 2, "乙": 3}  # 删空白不影响需字

    records = client.get("/errata", params={"page_id": "p1"}).json()
    assert [x["seq"] for x in records] == [1, 2, 3]
    assert [x["start_idx"] for x in records] == [3, 4, 1]

    # /runs 仍定格第 1 印次开印正文（原始锚文本），不被勘误改写
    runs = {r["run_no"]: r for r in client.get("/runs", params={"page_id": "p1"}).json()}
    assert runs[1]["body"] == ANCHOR

    # 重印按新稿重新领字，开第 2 印次并快照合成稿
    r = client.post("/pages/p1/reprint")
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "redraw_sorts" and r.json()["run_no"] == 2
    runs = {r["run_no"]: r for r in client.get("/runs", params={"page_id": "p1"}).json()}
    assert runs[2]["body"] == "原文甲甲乙乙乙"
    inv = _inventory(client)
    assert inv["甲"]["held"] == 2 and inv["乙"]["held"] == 3
    st = client.get("/status").json()
    p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
    assert p1["body"] == "原文甲甲乙乙乙" and p1["errata_count"] == 3


# ---------- 场景二：区间冲突 ----------

def test_overlapping_interval_rejected_with_conflict_detail(client):
    _setup_returned_split(client)
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 3, "end": 4, "replacement": "甲甲"})
    assert r.status_code == 200

    # 与第 1 笔 [3,4) 大面积重叠
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 3, "end": 5, "replacement": "XYZ"})
    assert r.status_code == 409
    err = r.json()
    assert err["code"] == "errata_interval_overlap"
    c = err["detail"]["conflicts"][0]
    assert c["seq"] == 1 and c["start"] == 3 and c["end"] == 4
    assert c["overlap_start"] == 3 and c["overlap_end"] == 4

    # 完全同区间也算重叠
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 3, "end": 4, "replacement": "甲"})
    assert r.status_code == 409 and r.json()["code"] == "errata_interval_overlap"

    # 冲突笔不落记录、不改稿
    records = client.get("/errata", params={"page_id": "p1"}).json()
    assert len(records) == 1 and records[0]["seq"] == 1
    p1 = next(p for p in client.get("/status").json()["pages"] if p["page_id"] == "p1")
    assert p1["body"] == "原 文甲甲乙"
    assert p1["needs"] == {"原": 1, "文": 1, "甲": 2, "乙": 1}

    # 相邻（左闭右开，[4,5) 紧接 [3,4)）不冲突，可确认
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 4, "end": 5, "replacement": "乙"})
    assert r.status_code == 200, r.text


def test_interval_out_of_range_and_bad_shape(client):
    _setup_returned_split(client)
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 0, "end": 99, "replacement": "x"})
    assert r.status_code == 409 and r.json()["code"] == "errata_range_out_of_bounds"
    assert r.json()["detail"]["length"] == len(ANCHOR)

    # end <= start（空区间）/ 负起点 -> 入参 422
    assert client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 4, "end": 4, "replacement": ""
    }).status_code == 422
    assert client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": -1, "end": 2, "replacement": ""
    }).status_code == 422


@contextmanager
def _retained_client(make_client, sorts: dict, body: str = "甲甲乙", page_id: str = "p1"):
    """inspection_pass 策略：退样时版仍在（lockup + held 不释放），yield 已退样 client。"""
    with make_client("inspection_pass") as c:
        c.post("/sorts", json={"sorts": sorts})
        assert c.post("/pages", json={"page_id": page_id, "body": body}).status_code == 200
        assert c.post(f"/pages/{page_id}/lock").status_code == 200
        assert c.post(f"/pages/{page_id}/printed", json={"run_no": 1}).status_code == 200
        r = c.post(f"/pages/{page_id}/inspection",
                   json={"run_no": 1, "ok": False, "reason": "错字"})
        assert r.status_code == 200, r.text
        st = c.get("/status").json()
        p = next(p for p in st["pages"] if p["page_id"] == page_id)
        assert p["locked"] is True
        yield c


def test_retained_form_reconciles_draw_and_return_by_delta(make_client):
    with _retained_client(make_client, {"甲": 5, "乙": 2}, "甲甲乙") as c:
        inv = _inventory(c)
        assert inv["甲"]["held"] == 2 and inv["乙"]["held"] == 1

        # 第 1 笔：[2,3) 乙 -> 乙乙：需乙 1→2，现版用字乙=1，实际领乙 1 枚
        r = c.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 2, "end": 3, "replacement": "乙乙"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["form_mode"] == "retain_form"
        assert d["drawn"] == {"乙": 1} and d["returned"] == {}
        assert d["sorts_adjustment"]["delta"] == {"乙": 1}
        inv = _inventory(c)
        assert inv["乙"]["held"] == 2 and inv["乙"]["free"] == 0
        assert inv["甲"]["held"] == 2  # 甲未动

        # 第 2 笔：[0,1) 甲 -> 空（删一个甲）：需甲 2→1，现版甲=2，实际还甲 1 枚
        r = c.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 0, "end": 1, "replacement": ""})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["synthesized_body"] == "甲乙乙"
        assert d["returned"] == {"甲": 1} and d["drawn"] == {}
        assert d["sorts_adjustment"]["delta"] == {"甲": -1}
        inv = _inventory(c)
        assert inv["甲"]["held"] == 1 and inv["甲"]["total"] == 5
        assert inv["乙"]["held"] == 2

        # 版已按差额调到新需字；重印复用原版、不再领字，新印次快照为新稿
        r = c.post("/pages/p1/reprint")
        assert r.status_code == 200 and r.json()["mode"] == "reuse_existing_form"
        inv = _inventory(c)
        assert inv["甲"]["held"] == 1 and inv["乙"]["held"] == 2
        runs = {r["run_no"]: r for r in c.get("/runs", params={"page_id": "p1"}).json()}
        assert runs[2]["body"] == "甲乙乙"


def test_retained_form_shortage_rolls_back_everything(make_client, db_path):
    with _retained_client(make_client, {"甲": 1}, "甲") as c:
        def raw():
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

        # 改前库内实况：版上甲 1 枚、库存 held=1/total=1/free=0
        conn = raw()
        assert conn.execute("SELECT qty FROM lockup_sorts WHERE page_id='p1'").fetchone()["qty"] == 1
        assert conn.execute("SELECT need FROM page_sorts WHERE page_id='p1' AND char='甲'").fetchone()["need"] == 1
        conn.close()

        # [0,1) 甲 -> 甲甲：改后需甲 2，现版 1，要再领 1 枚；余量 0 -> 缺字整笔退回
        r = c.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 0, "end": 1, "replacement": "甲甲"})
        assert r.status_code == 409
        err = r.json()
        assert err["code"] == "errata_shortage"
        assert err["detail"]["shortages"] == {"甲": 1}
        assert err["detail"]["drawn_required"] == {"甲": 1}

        # 接口层：勘误记录、正文、需字、库存、版状态全未变
        assert c.get("/errata", params={"page_id": "p1"}).json() == []
        st = c.get("/status").json()
        p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
        assert p1["body"] == "甲" and p1["needs"] == {"甲": 1} and p1["errata_count"] == 0
        assert st["inventory"]["甲"] == {"total": 1, "held": 1, "free": 0}
        runs = {r["run_no"]: r for r in c.get("/runs", params={"page_id": "p1"}).json()}
        assert runs[1]["body"] == "甲"

        # 库内直查：勘误表空、page_sorts/lockup_sorts/sorts 均为改前值、无确认事件
        conn = raw()
        assert conn.execute("SELECT COUNT(*) c FROM errata").fetchone()["c"] == 0
        assert conn.execute("SELECT need FROM page_sorts WHERE page_id='p1' AND char='甲'").fetchone()["need"] == 1
        assert conn.execute("SELECT qty FROM lockup_sorts WHERE page_id='p1' AND char='甲'").fetchone()["qty"] == 1
        row = conn.execute("SELECT total,held FROM sorts WHERE char='甲'").fetchone()
        assert (row["total"], row["held"]) == (1, 1)
        assert conn.execute("SELECT COUNT(*) c FROM events WHERE kind='errata_confirmed'").fetchone()["c"] == 0
        conn.close()

        # 连带“还字 + 领新字”的差额也整体回滚：把甲替换成未登记的乙，
        # 甲应还 1（版上那枚），乙缺 1；失败后甲的 held 仍是 1、版上仍是甲 1
        r = c.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 0, "end": 1, "replacement": "乙"})
        assert r.status_code == 409 and r.json()["code"] == "errata_shortage"
        assert r.json()["detail"]["shortages"] == {"乙": 1}
        st = c.get("/status").json()
        assert st["inventory"]["甲"] == {"total": 1, "held": 1, "free": 0}
        p1 = next(p for p in st["pages"] if p["page_id"] == "p1")
        assert p1["body"] == "甲" and p1["needs"] == {"甲": 1}
        conn = raw()
        assert conn.execute("SELECT COUNT(*) c FROM errata").fetchone()["c"] == 0
        assert conn.execute("SELECT qty FROM lockup_sorts WHERE page_id='p1'").fetchone()["qty"] == 1
        conn.close()


# ---------- 资格闸门：只受理最近一次退样且未开新印次的校样 ----------

def test_only_latest_returned_proof_accepts_errata(client):
    client.post("/sorts", json={"sorts": {"甲": 5, "乙": 5}})
    client.post("/pages", json={"page_id": "old", "body": "甲"})
    client.post("/pages", json={"page_id": "new", "body": "乙"})
    for pid in ("old", "new"):
        assert client.post(f"/pages/{pid}/lock").status_code == 200
        assert client.post(f"/pages/{pid}/printed", json={"run_no": 1}).status_code == 200
    # 先退 old，后退 new：new 是最近一次退样
    assert client.post("/pages/old/inspection",
                       json={"run_no": 1, "ok": False, "reason": "旧退样"}).status_code == 200
    assert client.post("/pages/new/inspection",
                       json={"run_no": 1, "ok": False, "reason": "新退样"}).status_code == 200

    cur = client.get("/errata/current").json()["eligible"]
    assert cur["page_id"] == "new" and cur["run_no"] == 1

    # 对旧退样校样确认勘误 -> 409 并指明当前受理对象
    r = client.post("/errata", json={
        "page_id": "old", "run_no": 1, "start": 0, "end": 1, "replacement": "甲甲"})
    assert r.status_code == 409
    assert r.json()["code"] == "errata_only_latest_returned"
    assert r.json()["detail"]["eligible"] == {"page_id": "new", "run_no": 1}

    # 对当前校样确认成功
    r = client.post("/errata", json={
        "page_id": "new", "run_no": 1, "start": 0, "end": 1, "replacement": "乙乙"})
    assert r.status_code == 200, r.text

    # new 开了新印次后不再受理；仍在等待的 old 成为最近可受理校样
    assert client.post("/pages/new/reprint").status_code == 200
    cur = client.get("/errata/current").json()["eligible"]
    assert cur["page_id"] == "old" and cur["run_no"] == 1
    r = client.post("/errata", json={
        "page_id": "old", "run_no": 1, "start": 0, "end": 1, "replacement": "甲甲"})
    assert r.status_code == 200, r.text


def test_errata_rejected_when_no_returned_proof(client):
    client.post("/sorts", json={"sorts": {"甲": 2}})
    client.post("/pages", json={"page_id": "p1", "body": "甲"})
    client.post("/pages/p1/lock")
    client.post("/pages/p1/printed", json={"run_no": 1})
    client.post("/pages/p1/inspection", json={"run_no": 1, "ok": True})  # 通过，非退样

    assert client.get("/errata/current").json()["eligible"] is None
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 0, "end": 1, "replacement": "甲甲"})
    assert r.status_code == 409 and r.json()["code"] == "errata_proof_not_eligible"

    assert client.post("/errata", json={
        "page_id": "nope", "run_no": 1, "start": 0, "end": 1, "replacement": ""
    }).status_code == 404
    assert client.post("/errata", json={
        "page_id": "p1", "run_no": 9, "start": 0, "end": 1, "replacement": ""
    }).status_code == 404


# ---------- 重启续办 ----------

def test_errata_continues_after_restart(make_client, db_path):
    with make_client() as c1:
        _setup_returned_split(c1, page_id="p1")
        r = c1.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 3, "end": 4, "replacement": "甲甲"})
        assert r.status_code == 200
        assert c1.get("/errata", params={"page_id": "p1"}).json().__len__() == 1

    # 新 app 实例指向同一 SQLite 文件 = 进程重启
    with make_client() as c2:
        records = c2.get("/errata", params={"page_id": "p1"}).json()
        assert len(records) == 1 and records[0]["synthesized_body"] == "原 文甲甲乙"
        cur = c2.get("/errata/current").json()["eligible"]
        assert cur["page_id"] == "p1" and cur["errata_count"] == 1
        runs = {r["run_no"]: r for r in c2.get("/runs", params={"page_id": "p1"}).json()}
        assert runs[1]["body"] == ANCHOR

        # 重启后继续按原坐标确认第 2 笔
        r = c2.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 4, "end": 5, "replacement": "乙乙乙"})
        assert r.status_code == 200, r.text
        assert r.json()["synthesized_body"] == "原 文甲甲乙乙乙"
        assert len(c2.get("/errata", params={"page_id": "p1"}).json()) == 2


# ---------- 旧 SQLite 库迁移：旧印次也能查正文、继续勘误 ----------

LEGACY_SCHEMA = """
CREATE TABLE sorts (char TEXT PRIMARY KEY, total INTEGER NOT NULL, held INTEGER NOT NULL DEFAULT 0);
CREATE TABLE pages (page_id TEXT PRIMARY KEY, body TEXT NOT NULL, status TEXT NOT NULL, reject_reason TEXT);
CREATE TABLE page_sorts (page_id TEXT NOT NULL, char TEXT NOT NULL, need INTEGER NOT NULL, PRIMARY KEY(page_id,char));
CREATE TABLE lockups (page_id TEXT PRIMARY KEY, locked_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE lockup_sorts (page_id TEXT NOT NULL, char TEXT NOT NULL, qty INTEGER NOT NULL, PRIMARY KEY(page_id,char));
CREATE TABLE runs (run_id INTEGER PRIMARY KEY AUTOINCREMENT, page_id TEXT NOT NULL, run_no INTEGER NOT NULL,
  status TEXT NOT NULL, result TEXT, reject_reason TEXT, created_at TEXT NOT NULL DEFAULT (datetime('now')),
  printed_at TEXT, inspected_at TEXT, UNIQUE(page_id,run_no));
CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL DEFAULT (datetime('now')),
  kind TEXT NOT NULL, page_id TEXT, run_id INTEGER, detail TEXT NOT NULL);
"""


def _seed_legacy_db(db_path: str) -> str:
    body = "旧稿 甲甲\n"  # 下标 0旧 1稿 2空格 3甲 4甲 5\n
    conn = sqlite3.connect(db_path)
    conn.executescript(LEGACY_SCHEMA)
    conn.execute("INSERT INTO sorts(char,total,held) VALUES('甲',3,0)")
    conn.execute("INSERT INTO sorts(char,total,held) VALUES('旧',2,0)")
    conn.execute("INSERT INTO sorts(char,total,held) VALUES('稿',2,0)")
    conn.execute("INSERT INTO pages(page_id,body,status,reject_reason) VALUES('p-old',?,'rejected','旧库退样')",
                 (body,))
    for ch, n in (("旧", 1), ("稿", 1), ("甲", 2)):
        conn.execute("INSERT INTO page_sorts(page_id,char,need) VALUES('p-old',?,?)", (ch, n))
    conn.execute(
        "INSERT INTO runs(run_id,page_id,run_no,status,result,reject_reason,inspected_at) "
        "VALUES(1,'p-old',1,'rejected','rejected','旧库退样',datetime('now'))")
    conn.execute("INSERT INTO events(kind,page_id,run_id,detail) "
                 "VALUES('inspection_rejected','p-old',1,'{}')")
    conn.commit()
    conn.close()
    return body


def test_legacy_sqlite_runs_backfilled_and_errata_continues(make_client, db_path):
    legacy_body = _seed_legacy_db(db_path)

    with make_client() as c:
        # 启动迁移后 /runs 带出旧印次开印正文（从 pages.body 回填）
        runs = {r["run_no"]: r for r in c.get("/runs", params={"page_id": "p-old"}).json()}
        assert runs[1]["body"] == legacy_body

        cur = c.get("/errata/current").json()["eligible"]
        assert cur["page_id"] == "p-old" and cur["run_no"] == 1
        assert cur["anchor_body"] == legacy_body

        # 旧库退样页在默认策略下已是拆版态：勘误只更新正文/需字
        r = c.post("/errata", json={
            "page_id": "p-old", "run_no": 1, "start": 3, "end": 4, "replacement": "甲乙"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["form_mode"] == "split_form"
        assert d["synthesized_body"] == "旧稿 甲乙甲\n"
        assert d["needs"] == {"旧": 1, "稿": 1, "甲": 2, "乙": 1}
        assert len(c.get("/errata", params={"page_id": "p-old"}).json()) == 1

    # 新表已落盘到旧库文件
    conn = sqlite3.connect(db_path)
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"errata", "run_texts"} <= tables
    assert conn.execute("SELECT body FROM run_texts WHERE run_id=1").fetchone()[0] == legacy_body
    assert conn.execute("SELECT COUNT(*) FROM errata").fetchone()[0] == 1
    conn.close()


# ---------- 并发：同一区间两笔同时确认，最多一笔成功 ----------

def test_concurrent_same_interval_only_one_confirms(client):
    _setup_returned_split(client)
    barrier = Barrier(2)

    def confirm(rep):
        barrier.wait()
        return client.post("/errata", json={
            "page_id": "p1", "run_no": 1, "start": 3, "end": 4, "replacement": rep})

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(confirm, ["甲甲", "乙乙"]))

    codes = sorted(r.status_code for r in results)
    assert codes == [200, 409]
    conflict = next(r for r in results if r.status_code == 409).json()
    assert conflict["code"] == "errata_interval_overlap"
    assert len(client.get("/errata", params={"page_id": "p1"}).json()) == 1


def test_indices_are_unicode_codepoints_not_bytes_or_utf16(client):
    # 「😀」是 1 个 Unicode 码位（UTF-8 占 4 字节、UTF-16 占 2 个代理单元）；
    # 题面的「Unicode 字符从 0 起计」按 Python 码位下标，[1,2) 必须正好命中它。
    body = "甲😀乙"
    _setup_returned_split(client, body=body, sorts={"甲": 2, "乙": 2, "笑": 1, "😀": 1})
    r = client.post("/errata", json={
        "page_id": "p1", "run_no": 1, "start": 1, "end": 2, "replacement": "笑"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["original_slice"] == "😀"
    assert d["synthesized_body"] == "甲笑乙"
    assert d["needs"] == {"甲": 1, "笑": 1, "乙": 1}
    runs = {r["run_no"]: r for r in client.get("/runs", params={"page_id": "p1"}).json()}
    assert runs[1]["body"] == body


def test_errata_nested_page_route_alias(client):
    """POST /pages/{page_id}/errata 与 POST /errata 同一逻辑（页号取路径）。"""
    _setup_returned_split(client)
    r = client.post("/pages/p1/errata", json={
        "run_no": 1, "start": 3, "end": 4, "replacement": "甲甲"})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["page_id"] == "p1" and d["synthesized_body"] == "原 文甲甲乙"
    # 路径页号与库内资格一致；body 里不必再带 page_id
    assert len(client.get("/errata", params={"page_id": "p1"}).json()) == 1
