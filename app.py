#!/usr/bin/env python3
"""采购复核：同一标包投标方最终控股核查。

- 开标台账、控股历史两张表存 SQLite，均可整表换报（CSV 上传）。
- 控股表换报前校验：同一企业同一日期至多一个控股方（区间含首不含尾，
  跨年记录同样按区间校验）；任一日期形成控股环也整单退回。
  同一天可能有多组企业同时成环，全部报出；逐家列出涉环企业及各自最早
  成环日（企业当天沿生效的控股关系能回到自身才算涉环）。校验失败注明
  日期和企业，旧表继续生效。
- 退回明细逐条入库、不截断：上传后立即跳转到该批次明细页，换报记录里
  点开同一批次看到相同结果，几百条也完整保留。
- 核查页在同一读事务内取两张表的当前版本，保证开标信息、控股链与版号
  来自核查期间同时生效的两张表；控股换报后重查旧标包即使用更正后的历史。
"""
import csv
import io
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_from_directory, url_for)

sys.setrecursionlimit(10000)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.environ.get("SAMPLE_DIR", os.path.join(BASE_DIR, "samples"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

INF = date(9999, 12, 31)  # 生效止为空（至今）时的上界

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT NOT NULL,          -- ledger / control
  version INTEGER,                   -- 退回的换报不占版号，记 NULL
  uploaded_at TEXT NOT NULL,
  filename TEXT,
  rows INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- applied / rejected
  message TEXT
);
CREATE TABLE IF NOT EXISTS current_version(
  table_name TEXT PRIMARY KEY,
  version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_rows(
  version INTEGER NOT NULL,
  package_no TEXT NOT NULL,
  open_date TEXT NOT NULL,           -- ISO 日期字符串
  bidder_code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_rows(
  version INTEGER NOT NULL,
  subsidiary TEXT NOT NULL,
  controller TEXT NOT NULL,
  start_date TEXT NOT NULL,          -- 含首
  end_date TEXT                      -- 不含尾；NULL = 至今
);
CREATE TABLE IF NOT EXISTS version_errors(
  batch_id INTEGER NOT NULL,         -- versions.id
  seq INTEGER NOT NULL,
  message TEXT NOT NULL,
  PRIMARY KEY(batch_id, seq)
);
"""

TABLES = {
    "ledger": {
        "label": "开标台账",
        "aliases": {
            "package_no": ["标包号", "包号", "标包", "package_no", "package"],
            "open_date": ["开标日", "开标日期", "open_date"],
            "bidder_code": ["投标企业码", "投标企业", "企业码", "bidder_code", "bidder"],
        },
    },
    "control": {
        "label": "控股历史",
        "aliases": {
            "subsidiary": ["子公司", "子企业", "subsidiary"],
            "controller": ["控股方", "母公司", "controller"],
            "start_date": ["生效起", "生效起始日", "生效自", "start_date", "start"],
            "end_date": ["生效止", "生效截止日", "生效至", "end_date", "end"],
        },
    },
}

SAMPLES = {
    "ledger_v1": ("ledger", "ledger_v1.csv"),
    "control_v1": ("control", "control_v1.csv"),
}
SAMPLE_FILES = {
    "ledger_v1.csv", "ledger_v2.csv",
    "control_v1.csv", "control_v2.csv", "control_bad.csv",
    "control_multi_cycle.csv",
}


def db_path():
    return os.environ.get("APP_DB", os.path.join(BASE_DIR, "data", "app.db"))


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(db_path(), isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    path = db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    conn.close()


# ---------------------------------------------------------------- CSV 解析

def parse_csv(text, aliases):
    """按表头别名定位列，返回 [{field: value, _lineno: n}, ...]。"""
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("CSV 为空")
    header = [h.strip() for h in rows[0]]
    colmap = {}
    for field, names in aliases.items():
        idx = [i for i, h in enumerate(header)
               if h.lower() in {n.lower() for n in names}]
        if not idx:
            raise ValueError(f"缺少列：{names[0]}（可用名：{'、'.join(names)}）")
        if len(idx) > 1:
            raise ValueError(f"列重复：{names[0]}")
        colmap[field] = idx[0]
    out = []
    for lineno, r in enumerate(rows[1:], start=2):
        rec = {f: (r[i].strip() if i < len(r) else "") for f, i in colmap.items()}
        rec["_lineno"] = lineno
        out.append(rec)
    return out


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


# ---------------------------------------------------------------- 校验

def validate_ledger(recs):
    rows, errors = [], []
    for r in recs:
        if not r["package_no"] or not r["bidder_code"]:
            errors.append(f"第{r['_lineno']}行：标包号或投标企业码为空")
            continue
        try:
            d = parse_date(r["open_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：开标日格式无效（{r['open_date']}），应为 YYYY-MM-DD")
            continue
        rows.append((r["package_no"], d.isoformat(), r["bidder_code"]))
    return rows, errors


def find_cycles(edges):
    """找出有向图（子公司 -> 控股方，可能一对多）中的全部成环企业。

    返回 [[企业, ...], ...]：每组为同一个强连通分量（含自环）上的全部企业，
    组内按名称排序，组间按首个企业名排序。强连通分量即"彼此可达"的极大
    企业集合；多条链缠成的多个环（如 A→B→A 与 B→C→B）会合并为同一组，
    不会因只沿一条 DFS 路径找环而漏报同批的其它环。
    """
    nodes = set(edges)
    for vs in edges.values():
        nodes.update(vs)
    index, low, on_stack, stack, comps = {}, {}, set(), [], []
    counter = [0]

    def strongconnect(v):
        # 迭代版 Tarjan，避免深链触发递归深度限制
        work = [(v, iter(edges.get(v, [])))]
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        while work:
            u, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter[0]
                    counter[0] += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter(edges.get(w, []))))
                    advanced = True
                    break
                if w in on_stack:
                    low[u] = min(low[u], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[u])
            if low[u] == index[u]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == u:
                        break
                if len(comp) > 1 or u in edges.get(u, []):
                    comps.append(sorted(comp))

    for n in sorted(nodes):
        if n not in index:
            strongconnect(n)
    comps.sort()
    return comps


def find_cycle_through(edges, start, comp):
    """在 comp 这个强连通分量内，找一条从 start 出发并回到 start 的实际环。"""
    comp = set(comp)
    path = [start]
    onpath = {start}
    stack = [(start, iter(edges.get(start, [])))]
    while stack:
        _u, it = stack[-1]
        for v in it:
            if v not in comp:
                continue
            if v == start:
                return path + [start]
            if v not in onpath:
                path.append(v)
                onpath.add(v)
                stack.append((v, iter(edges.get(v, []))))
                break
        else:
            stack.pop()
            onpath.discard(path.pop())
    return [start, start]


def validate_control(recs):
    rows, errors = [], []
    for r in recs:
        sub, ctl = r["subsidiary"], r["controller"]
        if not sub or not ctl:
            errors.append(f"第{r['_lineno']}行：子公司或控股方为空")
            continue
        try:
            s = parse_date(r["start_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：生效起格式无效（{r['start_date']}），应为 YYYY-MM-DD")
            continue
        e = None
        if r["end_date"]:
            try:
                e = parse_date(r["end_date"])
            except ValueError:
                errors.append(f"第{r['_lineno']}行：生效止格式无效（{r['end_date']}），应为 YYYY-MM-DD")
                continue
            if e <= s:
                errors.append(f"第{r['_lineno']}行：企业 {sub} 生效止（{e}）须晚于生效起（{s}）")
                continue
        rows.append({"sub": sub, "ctl": ctl, "start": s, "end": e})
    if errors:
        return None, errors

    # 1) 同一企业同一日期至多一个控股方（区间含首不含尾，跨年按区间判定）
    by_sub = defaultdict(list)
    for row in rows:
        by_sub[row["sub"]].append(row)
    for sub, ivs in by_sub.items():
        ivs.sort(key=lambda x: (x["start"], x["end"] or INF))
        max_end, max_ctl = None, None
        for iv in ivs:
            if max_end is not None and iv["start"] < max_end:
                errors.append(
                    f"{iv['start'].isoformat()}：企业 {sub} 在该日同时受 "
                    f"{max_ctl}、{iv['ctl']} 控股（同一企业同日至多一个控股方）")
            if max_end is None or (iv["end"] or INF) > max_end:
                max_end, max_ctl = iv["end"] or INF, iv["ctl"]

    # 2) 任一日期不得形成控股环：以全部区间端点切分日期，逐段查环。
    #    - 同一天可能有多组企业同时成环，须全部找出（按强连通分量取全部环组，
    #      而不是只取 DFS 找到的第一条环）；
    #    - "涉环"以当天沿生效关系能否回到自身判定（强连通分量即可回到自身）；
    #    - 同一企业在多天成环时只记其最早成环日；随后按企业合并成组报告。
    bounds = sorted({x["start"] for x in rows} | {x["end"] for x in rows if x["end"]})
    checkpoints = list(bounds)
    checkpoints.append((bounds[-1] + timedelta(days=1)) if bounds else date.today())

    def edges_on(d):
        edges = defaultdict(list)
        for x in rows:
            if x["start"] <= d and (x["end"] is None or d < x["end"]):
                edges[x["sub"]].append(x["ctl"])
        return edges

    earliest = {}   # 企业 -> 最早成环日
    parent = {}     # 并查集：同一天同组的成环企业合并

    def find(n):
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for d in checkpoints:
        for comp in find_cycles(edges_on(d)):
            for n in comp:
                earliest.setdefault(n, d)
                parent.setdefault(n, n)
            for n in comp[1:]:
                union(comp[0], n)

    groups = defaultdict(list)
    for n in earliest:
        groups[find(n)].append(n)
    for members in sorted(groups.values(), key=lambda ms: (min(earliest[m] for m in ms), ms)):
        members.sort(key=lambda m: (earliest[m], m))
        first_day = min(earliest[m] for m in members)
        # 在成组首日取一条该企业实际所在的环作为说明；该日必有环可走
        edges = edges_on(first_day)
        start = next(m for m in members if earliest[m] == first_day)
        comp0 = next(c for c in find_cycles(edges) if start in c)
        path = find_cycle_through(edges, start, comp0)
        detail = "、".join(f"{m}（最早 {earliest[m].isoformat()}）" for m in members)
        errors.append(
            f"{first_day.isoformat()}：控股环 {' → '.join(path)}"
            f"（涉环企业及各自最早成环日：{detail}；任一日期形成控股环均须退回）")
    return (rows if not errors else None), errors


# ---------------------------------------------------------------- 换报

def insert_version(db, table, version, uploaded_at, filename, n_rows, status, errors):
    """登记一条换报记录，并把退回明细单独逐条存档，不截断、不限条数。"""
    cur = db.execute(
        "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
        " VALUES(?,?,?,?,?,?,?)",
        (table, version, uploaded_at, filename, n_rows, status,
         "" if status == "applied" else f"退回 {len(errors)} 条错误，详见明细"))
    batch_id = cur.lastrowid
    db.executemany(
        "INSERT INTO version_errors(batch_id,seq,message) VALUES(?,?,?)",
        [(batch_id, i, e) for i, e in enumerate(errors, start=1)])
    return batch_id


def record_rejection(db, table, now, filename, errors):
    """整批退回明细在一个事务内登记，避免只写下一半明细。"""
    db.execute("BEGIN IMMEDIATE")
    try:
        batch_id = insert_version(db, table, None, now, filename, 0, "rejected", errors)
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return batch_id


def load_version_errors(db, batch_id):
    return [r["message"] for r in db.execute(
        "SELECT message FROM version_errors WHERE batch_id=? ORDER BY seq",
        (batch_id,))]


def replace_table(table, text, filename):
    """校验并整表替换。返回 (ok, errors, version, n_rows, batch_id)；
    失败不改库，旧表继续生效。"""
    label = TABLES[table]["label"]
    db = get_db()
    now = datetime.now().isoformat(timespec="seconds")
    try:
        recs = parse_csv(text, TABLES[table]["aliases"])
    except ValueError as e:
        errors = [f"{label} CSV 解析失败：{e}"]
        batch_id = record_rejection(db, table, now, filename, errors)
        return False, errors, None, 0, batch_id
    if table == "ledger":
        rows, errors = validate_ledger(recs)
    else:
        rows, errors = validate_control(recs)

    if errors:
        batch_id = record_rejection(db, table, now, filename, errors)
        return False, errors, None, 0, batch_id

    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute("SELECT version FROM current_version WHERE table_name=?",
                         (table,)).fetchone()
        version = (cur["version"] + 1) if cur else 1
        if table == "ledger":
            db.executemany("INSERT INTO ledger_rows VALUES(?,?,?,?)",
                           [(version, p, d, b) for p, d, b in rows])
        else:
            db.executemany(
                "INSERT INTO control_rows VALUES(?,?,?,?,?)",
                [(version, r["sub"], r["ctl"], r["start"].isoformat(),
                  r["end"].isoformat() if r["end"] else None) for r in rows])
        db.execute(
            "INSERT INTO current_version(table_name,version) VALUES(?,?)"
            " ON CONFLICT(table_name) DO UPDATE SET version=excluded.version",
            (table, version))
        batch_id = insert_version(db, table, version, now, filename, len(rows),
                                  "applied", [])
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return True, [], version, len(rows), batch_id


def do_replace_and_flash(table, text, filename):
    """换报并提示；退回时返回批次号，由调用方跳转到完整明细页。"""
    label = TABLES[table]["label"]
    ok, errors, version, n_rows, batch_id = replace_table(table, text, filename)
    if ok:
        flash(f"{label}换报成功：v{version}（{n_rows} 行数据）", "ok")
        return ok, None
    # 不在闪存里塞几百条明细（会话 Cookie 有大小限制），只给摘要；
    # 全部错误逐条入库，明细页完整展示，换报记录里点开同一批次也是同一份结果。
    flash(f"{label}换报被退回（共 {len(errors)} 条错误），旧表继续生效。", "error")
    flash(f"已打开批次 #{batch_id} 的完整退回明细。", "info")
    return ok, batch_id


# ---------------------------------------------------------------- 核查

def build_chain(control_rows, bidder, day):
    """沿开标日生效的控股关系逐级追到无上级的企业。day 为 ISO 字符串。"""
    chain, seen, cur, status = [bidder], {bidder}, bidder, "ok"
    while True:
        ups = [r for r in control_rows
               if r["subsidiary"] == cur and r["start_date"] <= day
               and (r["end_date"] is None or day < r["end_date"])]
        if not ups:
            break
        if len(ups) > 1:  # 已通过校验，理论不出现；兜底标注
            status = "conflict"
            break
        nxt = ups[0]["controller"]
        chain.append(nxt)
        if nxt in seen:
            status = "cycle"
            break
        seen.add(nxt)
        cur = nxt
    return chain, status


# ---------------------------------------------------------------- 路由

@app.route("/")
def index():
    db = get_db()
    current = {}
    for t in TABLES:
        current[t] = db.execute(
            "SELECT v.* FROM current_version c"
            " JOIN versions v ON v.table_name=c.table_name AND v.version=c.version"
            " WHERE c.table_name=?", (t,)).fetchone()
    packages = []
    if current["ledger"]:
        packages = db.execute(
            "SELECT package_no, GROUP_CONCAT(DISTINCT open_date) AS dates,"
            " COUNT(DISTINCT bidder_code) AS n"
            " FROM ledger_rows WHERE version=?"
            " GROUP BY package_no ORDER BY package_no",
            (current["ledger"]["version"],)).fetchall()
    history = db.execute("SELECT * FROM versions ORDER BY id DESC LIMIT 30").fetchall()
    return render_template("index.html", tables=TABLES, current=current,
                           packages=packages, history=history)


@app.route("/history/<int:batch_id>")
def history_detail(batch_id):
    db = get_db()
    batch = db.execute("SELECT * FROM versions WHERE id=?", (batch_id,)).fetchone()
    if not batch:
        abort(404)
    errors = load_version_errors(db, batch_id)
    return render_template("history.html", batch=batch, errors=errors,
                           label=TABLES[batch["table_name"]]["label"])


def _reject_and_show(table, text, filename):
    """换报成功回首页；被退回则跳转到本批完整明细页（上传后立即可见）。

    明细页与"换报记录"里点开同一批次是同一个 URL、同一份数据。
    """
    ok, batch_id = do_replace_and_flash(table, text, filename)
    if ok or batch_id is None:
        return redirect(url_for("index"))
    return redirect(url_for("history_detail", batch_id=batch_id))


@app.route("/upload/<table>", methods=["POST"])
def upload(table):
    if table not in TABLES:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("请选择 CSV 文件", "error")
        return redirect(url_for("index"))
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("文件须为 UTF-8 编码的 CSV", "error")
        return redirect(url_for("index"))
    return _reject_and_show(table, text, f.filename)


@app.route("/load_sample/<name>", methods=["POST"])
def load_sample(name):
    if name not in SAMPLES:
        abort(404)
    table, fname = SAMPLES[name]
    with open(os.path.join(SAMPLE_DIR, fname), encoding="utf-8-sig") as f:
        return _reject_and_show(table, f.read(), fname)


@app.route("/samples/<path:filename>")
def download_sample(filename):
    if filename not in SAMPLE_FILES:
        abort(404)
    return send_from_directory(SAMPLE_DIR, filename, as_attachment=True)


@app.route("/package/<package_no>")
def review(package_no):
    db = get_db()
    # 同一读事务内取两张表的当前版本与数据：开标信息、控股链、版号
    # 均来自核查期间同时生效的两张表；核查期间他人换报不影响本快照。
    db.execute("BEGIN")
    try:
        vers = {r["table_name"]: r["version"]
                for r in db.execute("SELECT table_name, version FROM current_version")}
        if "ledger" not in vers or "control" not in vers:
            db.execute("COMMIT")
            flash("请先换报开标台账和控股历史两张表", "error")
            return redirect(url_for("index"))
        meta = {r["table_name"]: r for r in db.execute(
            "SELECT * FROM versions WHERE (table_name='ledger' AND version=?)"
            " OR (table_name='control' AND version=?)",
            (vers["ledger"], vers["control"]))}
        led = db.execute(
            "SELECT open_date, bidder_code FROM ledger_rows"
            " WHERE version=? AND package_no=? ORDER BY open_date, bidder_code",
            (vers["ledger"], package_no)).fetchall()
        ctl = db.execute(
            "SELECT subsidiary, controller, start_date, end_date"
            " FROM control_rows WHERE version=?", (vers["control"],)).fetchall()
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    if not led:
        abort(404)

    by_date = defaultdict(list)
    for r in led:
        if r["bidder_code"] not in by_date[r["open_date"]]:
            by_date[r["open_date"]].append(r["bidder_code"])

    sections = []
    for day in sorted(by_date):
        items, groups = [], defaultdict(list)
        for b in sorted(by_date[day]):
            chain, status = build_chain(ctl, b, day)
            items.append({"bidder": b, "chain": chain,
                          "ultimate": chain[-1], "status": status})
            groups[chain[-1]].append(b)
        shared = {u: bs for u, bs in groups.items() if len(bs) > 1}
        sections.append({"open_date": day, "rows": items, "shared": shared})

    return render_template("review.html", package_no=package_no, sections=sections,
                           ledger_version=vers["ledger"], control_version=vers["control"],
                           lmeta=meta["ledger"], cmeta=meta["control"])


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), threaded=True)
