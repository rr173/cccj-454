#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
考古剖面「影像覆盖 -> 证据核验 -> 剥取登记」HTTP 服务（仅 Python 标准库 + SQLite）。

核心约定
--------
* 所有矩形均为整数毫米、半开区间 [x0, x1) × [y0, y1)；边缘接触（面积交为 0）
  不算重叠。
* 证据：某一点在某个测绘批次 b 下，同时被一张 status='verified' 的左视(L)影像和
  一张同批次、已核验的右视(R)影像覆盖。不同批次不得拼成一对。
* 坐标跨度可能非常大，不按毫米逐格建表/扫描；查询与剥取校验都使用「坐标压缩 +
  板层(slab)分解」，复杂度只与矩形边数有关。
* 所有写请求必须带请求编号 req_id（body.req_id 或 X-Request-Id 头）：
  同号同内容 -> 回放首次的状态码与响应体（原回执）；同号不同内容 -> 409。
* 写事务使用 BEGIN IMMEDIATE，SQLite 写锁把并发的核验/判废/剥取/登记完全串行化，
  其结果等价于按某个顺序完整受理。
* 回执及其保存的影像组合永久保留；判废只改影像状态，不删记录、不改回执。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import traceback
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

# ---------------------------------------------------------------------------
# 常量与基础工具
# ---------------------------------------------------------------------------

COORD_LIMIT = 10 ** 12          # 单坐标上限（毫米），约 1000 km，远超工地尺度
MAX_BODY_BYTES = 2 * 1024 * 1024
SERVICE_NAME = "archaeo-site-evidence"
SERVICE_VERSION = "1.1.0"

# 土样称重为正整数毫克；SQLite INTEGER 有符号 64 位上限，显式校验以避免绑定溢出。
MAX_WEIGHT_MG = 2 ** 63 - 1
MAX_ID_LEN = 96

# 盒生命周期：在库未锁定 -> 被检测单锁定(待交接) -> 交接离库；
# 或在混合/分装操作中整盒投入而退役（由新盒接续）。撤回锁定则回到 active。
BOX_ACTIVE = "active"
BOX_LOCKED = "locked"
BOX_HANDED = "handed"
BOX_RETIRED = "retired"

ORDER_PENDING = "pending"     # 已锁定、待交接（可整单撤回）
ORDER_HANDED = "handed"       # 已确认交接、样品离库（不可撤回）
ORDER_WITHDRAWN = "withdrawn"  # 已整单撤回、原盒释放回在库

RECT_KEYS = ("x0", "y0", "x1", "y1")

DIRECTION_CN = {"L": "左视", "R": "右视"}
DIRECTION_FROM_INPUT = {
    "L": "L", "LEFT": "L", "LENS-LEFT": "L",
    "R": "R", "RIGHT": "R",
    "左": "L", "左视": "L", "左侧": "L",
    "右": "R", "右视": "R", "右侧": "R",
}

IMAGE_STATUS_REGISTERED = "registered"
IMAGE_STATUS_VERIFIED = "verified"
IMAGE_STATUS_CONDEMNED = "condemned"


def now_iso() -> str:
    """UTC 秒级 ISO8601，带 Z 后缀。"""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class ApiError(Exception):
    """携带 HTTP 状态码与机器可读错误码的业务异常。"""

    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def envelope(self) -> dict:
        err = {"code": self.code, "message": self.message}
        if self.details is not None:
            err["details"] = self.details
        return {"error": err}


# ---------------------------------------------------------------------------
# 矩形几何（半开整数矩形）
# ---------------------------------------------------------------------------

def rect_area(r: dict) -> int:
    return (r["x1"] - r["x0"]) * (r["y1"] - r["y0"])


def positive_overlap(a: dict, b: dict) -> bool:
    """两个半开矩形是否有正面积交；仅边缘/角点接触返回 False。"""
    return (max(a["x0"], b["x0"]) < min(a["x1"], b["x1"])
            and max(a["y0"], b["y0"]) < min(a["y1"], b["y1"]))


def intersection_rect(a: dict, b: dict):
    r = {
        "x0": max(a["x0"], b["x0"]),
        "y0": max(a["y0"], b["y0"]),
        "x1": min(a["x1"], b["x1"]),
        "y1": min(a["y1"], b["y1"]),
    }
    if r["x0"] < r["x1"] and r["y0"] < r["y1"]:
        return r
    return None


def rect_contains(outer: dict, inner: dict) -> bool:
    """半开意义下的包含（边界重合合法）。"""
    return (outer["x0"] <= inner["x0"] and inner["x1"] <= outer["x1"]
            and outer["y0"] <= inner["y0"] and inner["y1"] <= outer["y1"])


def parse_rect(obj, field: str) -> dict:
    """从 JSON 输入解析并校验整数半开矩形。"""
    if not isinstance(obj, dict):
        raise ApiError(400, "invalid_rect", f"字段 {field} 必须是矩形对象 {{x0,y0,x1,y1}}")
    missing = [k for k in RECT_KEYS if k not in obj]
    if missing:
        raise ApiError(400, "missing_coordinate", f"字段 {field} 缺少坐标: {', '.join(missing)}")
    r = {}
    for k in RECT_KEYS:
        v = obj[k]
        # bool 是 int 的子类，显式拒绝
        if isinstance(v, bool) or not isinstance(v, int):
            raise ApiError(400, "invalid_coordinate",
                           f"字段 {field}.{k} 必须是整数毫米（收到 {v!r}）")
        if abs(v) > COORD_LIMIT:
            raise ApiError(400, "coordinate_out_of_range",
                           f"字段 {field}.{k}={v} 超出允许范围 ±{COORD_LIMIT} mm")
        r[k] = v
    if r["x0"] >= r["x1"] or r["y0"] >= r["y1"]:
        raise ApiError(400, "invalid_rect",
                       f"字段 {field} 必须满足 x0<x1 且 y0<y1（半开矩形，零面积不接受）")
    return r


def parse_rect_from_query(qs: dict):
    """从 GET query 解析矩形；四个参数缺省则返回 None（调用方改用剖面边界）。"""
    if not all(k in qs for k in RECT_KEYS):
        return None
    r = {}
    for k in RECT_KEYS:
        raw = qs[k][0]
        try:
            v = int(raw)
        except (ValueError, TypeError):
            raise ApiError(400, "invalid_coordinate", f"查询参数 {k} 必须是整数毫米（收到 {raw!r}）")
        if abs(v) > COORD_LIMIT:
            raise ApiError(400, "coordinate_out_of_range", f"查询参数 {k} 超出允许范围")
        r[k] = v
    if r["x0"] >= r["x1"] or r["y0"] >= r["y1"]:
        raise ApiError(400, "invalid_rect", "查询矩形必须满足 x0<x1 且 y0<y1")
    return r


def require_text(body: dict, key: str, max_len: int = 64) -> str:
    v = body.get(key)
    if not isinstance(v, str) or not v.strip():
        raise ApiError(400, "missing_field", f"缺少非空字符串字段 {key}")
    v = v.strip()
    if len(v) > max_len or any(ord(ch) < 32 for ch in v):
        raise ApiError(400, "invalid_field", f"字段 {key} 长度需在 1..{max_len} 且不含控制字符")
    return v


def normalize_direction(raw) -> str:
    if not isinstance(raw, str):
        raise ApiError(400, "invalid_direction", "direction 必须是 L(左视) 或 R(右视)")
    key = raw.strip().upper()
    if key in DIRECTION_FROM_INPUT:
        return DIRECTION_FROM_INPUT[key]
    if raw.strip() in DIRECTION_FROM_INPUT:  # 中文等大小写无关场景
        return DIRECTION_FROM_INPUT[raw.strip()]
    raise ApiError(400, "invalid_direction",
                   f"无法识别方向 {raw!r}；请使用 L/左视 或 R/右视")


# ---------------------------------------------------------------------------
# 坐标压缩板层分解 + 证据判定
# ---------------------------------------------------------------------------

def choose_combo(covering_images: list):
    """
    对一个原子网格单元选择服务方决定的合法影像组合。
    规则（确定性，便于回执与测试复现）：
      1) 遍历所有「同时有左、右有效影像」的测绘批次，按批次号字典序取最小批次；
      2) 该批次内按 image_id 字典序取最小的左视、最小的右视。
    调用方保证传入的影像均为 verified。
    返回 (batch, left_image_id, right_image_id) 或 None。
    """
    sides = {}
    for im in covering_images:
        bucket = sides.setdefault(im["batch"], {"L": [], "R": []})
        bucket[im["direction"]].append(im["image_id"])
    for batch in sorted(sides):
        lefts = sides[batch]["L"]
        rights = sides[batch]["R"]
        if lefts and rights:
            return batch, min(lefts), min(rights)
    return None


def analyze_scope(scope: dict, images: list, extractions: list) -> dict:
    """
    对查询/剥取范围 scope 做坐标压缩分解。

    images:      [{"image_id","batch","direction","rect"}, ...] 仅含当前有效(verified)影像
    extractions: [{"receipt_id","rect"}, ...]                    已有剥取范围

    返回 {"xs": [...], "ys": [...], "cells": [cell, ...]}，
    每个 cell 是一个原子矩形（相邻坐标边之间），其覆盖状态在单元内恒定：
      evidenced: 该单元是否存在同批次有效左右对
      combo:     服务选定的组合（evidenced=True 时非 None）
      receipt_id: 该单元落入的已取回执（至多一个；已取范围互不正面积重叠）
    """
    xs_set = {scope["x0"], scope["x1"]}
    ys_set = {scope["y0"], scope["y1"]}

    def add_edges(r: dict):
        if positive_overlap(r, scope):
            xs_set.add(max(scope["x0"], r["x0"]))
            xs_set.add(min(scope["x1"], r["x1"]))
            ys_set.add(max(scope["y0"], r["y0"]))
            ys_set.add(min(scope["y1"], r["y1"]))

    for im in images:
        add_edges(im["rect"])
    for ex in extractions:
        add_edges(ex["rect"])

    xs = sorted(xs_set)
    ys = sorted(ys_set)

    # 预计算每个 x 板层被哪些矩形在 x 方向完整覆盖
    x_image_cov = []
    x_ext_cov = []
    for i in range(len(xs) - 1):
        xa, xb = xs[i], xs[i + 1]
        x_image_cov.append([
            im for im in images
            if im["rect"]["x0"] <= xa and xb <= im["rect"]["x1"]
        ])
        x_ext_cov.append([
            ex for ex in extractions
            if ex["rect"]["x0"] <= xa and xb <= ex["rect"]["x1"]
        ])

    cells = []
    for j in range(len(ys) - 1):
        ya, yb = ys[j], ys[j + 1]
        for i in range(len(xs) - 1):
            xa, xb = xs[i], xs[i + 1]
            covering = [
                im for im in x_image_cov[i]
                if im["rect"]["y0"] <= ya and yb <= im["rect"]["y1"]
            ]
            combo = choose_combo(covering)

            receipt_id = None
            for ex in x_ext_cov[i]:
                r = ex["rect"]
                if r["y0"] <= ya and yb <= r["y1"]:
                    receipt_id = ex["receipt_id"]
                    break

            cells.append({
                "x0": xa, "y0": ya, "x1": xb, "y1": yb,
                "evidenced": combo is not None,
                "combo": combo,
                "receipt_id": receipt_id,
            })
    return {"xs": xs, "ys": ys, "cells": cells}


def merge_cells(cells: list, label_fn) -> list:
    """
    把同标签的相邻原子单元合并为尽量大的轴对齐矩形。
    label_fn(cell) -> 可哈希标签（相同标签才允许合并）。
    返回 [{"x0","y0","x1","y1","label"}, ...]，这些矩形互不重叠且精确覆盖输入单元并集。
    """
    rows = {}
    for c in cells:
        rows.setdefault((c["y0"], c["y1"]), []).append(c)

    runs = []
    for (y0, y1) in sorted(rows):
        row = sorted(rows[(y0, y1)], key=lambda c: (c["x0"], c["x1"]))
        cur = None
        for c in row:
            lab = label_fn(c)
            if (cur is not None and cur["label"] == lab
                    and cur["x1"] == c["x0"]):
                cur["x1"] = c["x1"]
            else:
                if cur is not None:
                    runs.append(cur)
                cur = {"x0": c["x0"], "y0": y0, "x1": c["x1"], "y1": y1, "label": lab}
        if cur is not None:
            runs.append(cur)

    # 纵向合并：相邻 y 板层、x 跨度与标签完全一致的游程
    while True:
        index = {(r["x0"], r["x1"], r["y0"]): r for r in runs}
        consumed = set()
        merged = []
        changed = False
        for r in runs:
            if id(r) in consumed:
                continue
            cur = dict(r)
            while True:
                nxt = index.get((cur["x0"], cur["x1"], cur["y1"]))
                if (nxt is not None and id(nxt) not in consumed
                        and nxt["label"] == cur["label"]):
                    cur["y1"] = nxt["y1"]
                    consumed.add(id(nxt))
                    changed = True
                else:
                    break
            consumed.add(id(r))
            merged.append(cur)
        runs = merged
        if not changed:
            break
    return runs


def run_rect(run: dict) -> dict:
    return {k: run[k] for k in RECT_KEYS}


# ---------------------------------------------------------------------------
# SQLite 持久化
# ---------------------------------------------------------------------------

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS profiles (
    profile_id TEXT PRIMARY KEY,
    name       TEXT,
    x0 INTEGER NOT NULL,
    y0 INTEGER NOT NULL,
    x1 INTEGER NOT NULL,
    y1 INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS images (
    image_id      TEXT PRIMARY KEY,
    profile_id    TEXT NOT NULL REFERENCES profiles(profile_id),
    batch         TEXT NOT NULL,
    direction     TEXT NOT NULL CHECK (direction IN ('L','R')),
    x0 INTEGER NOT NULL,
    y0 INTEGER NOT NULL,
    x1 INTEGER NOT NULL,
    y1 INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'registered'
                  CHECK (status IN ('registered','verified','condemned')),
    created_at    TEXT NOT NULL,
    verified_at   TEXT,
    condemned_at  TEXT,
    condemn_reason TEXT,
    CHECK (x0 < x1 AND y0 < y1)
);
CREATE INDEX IF NOT EXISTS idx_images_profile_status ON images(profile_id, status);
CREATE INDEX IF NOT EXISTS idx_images_batch ON images(profile_id, batch);

CREATE TABLE IF NOT EXISTS extractions (
    receipt_id  TEXT PRIMARY KEY,
    profile_id  TEXT NOT NULL REFERENCES profiles(profile_id),
    x0 INTEGER NOT NULL,
    y0 INTEGER NOT NULL,
    x1 INTEGER NOT NULL,
    y1 INTEGER NOT NULL,
    note        TEXT,
    created_at  TEXT NOT NULL,
    CHECK (x0 < x1 AND y0 < y1)
);
CREATE INDEX IF NOT EXISTS idx_extractions_profile ON extractions(profile_id);

-- 回执保存的「各处采用的影像组合」分片：分片矩形之并恰好等于剥取范围。
CREATE TABLE IF NOT EXISTS extraction_pieces (
    piece_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id     TEXT NOT NULL REFERENCES extractions(receipt_id),
    seq            INTEGER NOT NULL,
    x0 INTEGER NOT NULL,
    y0 INTEGER NOT NULL,
    x1 INTEGER NOT NULL,
    y1 INTEGER NOT NULL,
    batch          TEXT NOT NULL,
    left_image_id  TEXT NOT NULL,
    right_image_id TEXT NOT NULL,
    UNIQUE (receipt_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_pieces_receipt ON extraction_pieces(receipt_id);

-- 写请求幂等记录：req_id 全局唯一，保存首次受理的状态码与响应体。
CREATE TABLE IF NOT EXISTS write_requests (
    req_id        TEXT PRIMARY KEY,
    method        TEXT NOT NULL,
    path          TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    status_code   INTEGER NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

-- ===========================================================================
-- 土样送样子系统：入库回执 -> 盒 -> 混合/分装操作 -> 检测单
-- ===========================================================================

-- 每张剥取回执最多首次入库一盒；同时登记该回执固定的最低留样量（mg）。
-- box_id 同时在 sample_boxes 中为主键，保证一盒只来自一张回执、编号永不复用。
CREATE TABLE IF NOT EXISTS box_intakes (
    receipt_id       TEXT PRIMARY KEY REFERENCES extractions(receipt_id),
    profile_id       TEXT NOT NULL REFERENCES profiles(profile_id),
    box_id           TEXT NOT NULL UNIQUE,
    net_weight_mg    INTEGER NOT NULL CHECK (net_weight_mg > 0),
    min_reserve_mg   INTEGER NOT NULL CHECK (min_reserve_mg >= 0),
    note             TEXT,
    req_id           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    CHECK (min_reserve_mg <= net_weight_mg)
);
CREATE INDEX IF NOT EXISTS idx_intakes_profile ON box_intakes(profile_id);
CREATE INDEX IF NOT EXISTS idx_intakes_box ON box_intakes(box_id);

-- 盒台账：编号全局唯一；无论退役、锁定、离库都保留行，编号绝不复用。
-- status: active(在库未锁定) / locked(检测单已锁定待交接) /
--         handed(已交接离库) / retired(被混合分装整盒投入)
CREATE TABLE IF NOT EXISTS sample_boxes (
    box_id               TEXT PRIMARY KEY,
    profile_id           TEXT NOT NULL REFERENCES profiles(profile_id),
    weight_mg            INTEGER NOT NULL CHECK (weight_mg > 0),
    origin               TEXT NOT NULL CHECK (origin IN ('intake','operation')),
    source_receipt_id    TEXT REFERENCES extractions(receipt_id),
    status               TEXT NOT NULL
                         CHECK (status IN ('active','locked','handed','retired')),
    intake_receipt_id    TEXT REFERENCES box_intakes(receipt_id),
    retired_by_op_id     TEXT,
    locked_by_order_id   TEXT,
    handed_by_order_id   TEXT,
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_boxes_profile_status ON sample_boxes(profile_id, status);
CREATE INDEX IF NOT EXISTS idx_boxes_locked_order ON sample_boxes(locked_by_order_id);

-- 一次混合/分装操作：若干同剖面在库盒整盒投入，登记若干新盒净重；
-- 投入总重必须等于产出总重（业务事务内校验）。
CREATE TABLE IF NOT EXISTS sample_operations (
    op_id            TEXT PRIMARY KEY,
    profile_id       TEXT NOT NULL REFERENCES profiles(profile_id),
    op_seq           INTEGER NOT NULL,
    note             TEXT,
    req_id           TEXT NOT NULL,
    total_input_mg   INTEGER NOT NULL CHECK (total_input_mg > 0),
    total_output_mg  INTEGER NOT NULL CHECK (total_output_mg > 0),
    created_at       TEXT NOT NULL,
    UNIQUE (profile_id, op_seq)
);
CREATE INDEX IF NOT EXISTS idx_ops_profile ON sample_operations(profile_id, op_seq);

-- 操作投入盒（整盒退役；weight_mg 为当时称重快照）
CREATE TABLE IF NOT EXISTS sample_op_inputs (
    op_id      TEXT NOT NULL REFERENCES sample_operations(op_id),
    box_id     TEXT NOT NULL REFERENCES sample_boxes(box_id),
    seq        INTEGER NOT NULL,
    weight_mg  INTEGER NOT NULL CHECK (weight_mg > 0),
    PRIMARY KEY (op_id, box_id),
    UNIQUE (op_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_op_inputs_box ON sample_op_inputs(box_id);

-- 操作产出新盒（每盒编号唯一；weight_mg 为登记净重）
CREATE TABLE IF NOT EXISTS sample_op_outputs (
    op_id      TEXT NOT NULL REFERENCES sample_operations(op_id),
    box_id     TEXT NOT NULL UNIQUE REFERENCES sample_boxes(box_id),
    seq        INTEGER NOT NULL,
    weight_mg  INTEGER NOT NULL CHECK (weight_mg > 0),
    PRIMARY KEY (op_id, seq),
    UNIQUE (op_id, seq)
);

-- 检测单：一次锁定同一剖面的若干整盒；名单落 test_order_boxes，一次锁定。
CREATE TABLE IF NOT EXISTS test_orders (
    order_id      TEXT PRIMARY KEY,
    profile_id    TEXT NOT NULL REFERENCES profiles(profile_id),
    status        TEXT NOT NULL
                  CHECK (status IN ('pending','handed','withdrawn')),
    note          TEXT,
    req_id        TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    locked_at     TEXT NOT NULL,
    withdrawn_at  TEXT,
    handed_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_orders_profile_status ON test_orders(profile_id, status);

CREATE TABLE IF NOT EXISTS test_order_boxes (
    order_id   TEXT NOT NULL REFERENCES test_orders(order_id),
    box_id     TEXT NOT NULL REFERENCES sample_boxes(box_id),
    seq        INTEGER NOT NULL,
    weight_mg  INTEGER NOT NULL CHECK (weight_mg > 0),
    PRIMARY KEY (order_id, box_id),
    UNIQUE (order_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_order_boxes_box ON test_order_boxes(box_id);
"""


def connect_db(db_path: str) -> sqlite3.Connection:
    # isolation_level=None => 自动提交模式，事务由我们显式 BEGIN/COMMIT 控制
    conn = sqlite3.connect(db_path, timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(db_path: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = connect_db(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 行 -> 字典
# ---------------------------------------------------------------------------

def profile_to_dict(r: sqlite3.Row) -> dict:
    return {
        "profile_id": r["profile_id"],
        "name": r["name"],
        "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
        "created_at": r["created_at"],
    }


def image_to_dict(r: sqlite3.Row) -> dict:
    return {
        "image_id": r["image_id"],
        "profile_id": r["profile_id"],
        "batch": r["batch"],
        "direction": r["direction"],
        "direction_cn": DIRECTION_CN.get(r["direction"], r["direction"]),
        "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
        "status": r["status"],
        "created_at": r["created_at"],
        "verified_at": r["verified_at"],
        "condemned_at": r["condemned_at"],
        "condemn_reason": r["condemn_reason"],
    }


def extraction_rect_from_row(r: sqlite3.Row) -> dict:
    return {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]}


def piece_to_dict(r: sqlite3.Row) -> dict:
    return {
        "seq": r["seq"],
        "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
        "batch": r["batch"],
        "left_image_id": r["left_image_id"],
        "right_image_id": r["right_image_id"],
    }


def receipt_summary(r: sqlite3.Row) -> dict:
    return {
        "receipt_id": r["receipt_id"],
        "profile_id": r["profile_id"],
        "rect": extraction_rect_from_row(r),
        "note": r["note"],
        "created_at": r["created_at"],
    }


def get_profile_row(conn: sqlite3.Connection, profile_id: str):
    return conn.execute("SELECT * FROM profiles WHERE profile_id=?", (profile_id,)).fetchone()


def get_image_row(conn: sqlite3.Connection, image_id: str):
    return conn.execute("SELECT * FROM images WHERE image_id=?", (image_id,)).fetchone()


# ---------------------------------------------------------------------------
# 领域动作（均在已开启的 BEGIN IMMEDIATE 事务内执行）
# ---------------------------------------------------------------------------

def action_create_profile(conn: sqlite3.Connection, body: dict):
    profile_id = require_text(body, "profile_id", 64)
    if "/" in profile_id:
        raise ApiError(400, "invalid_field", "profile_id 不能包含 '/'")
    bounds = parse_rect(body.get("bounds"), "bounds")
    name = body.get("name")
    if name is not None and not isinstance(name, str):
        raise ApiError(400, "invalid_field", "name 必须是字符串")
    name = name.strip() if isinstance(name, str) and name.strip() else None

    if get_profile_row(conn, profile_id) is not None:
        raise ApiError(409, "profile_exists", f"剖面 {profile_id} 已存在（剖面边界固定，不可重建）")

    conn.execute(
        "INSERT INTO profiles(profile_id,name,x0,y0,x1,y1,created_at) VALUES(?,?,?,?,?,?,?)",
        (profile_id, name, bounds["x0"], bounds["y0"], bounds["x1"], bounds["y1"], now_iso()),
    )
    row = get_profile_row(conn, profile_id)
    return 201, {"profile": profile_to_dict(row)}


def action_register_image(conn: sqlite3.Connection, body: dict):
    image_id = require_text(body, "image_id", 96)
    profile_id = require_text(body, "profile_id", 64)
    batch = require_text(body, "batch", 64)
    direction = normalize_direction(body.get("direction"))
    rect = parse_rect(body.get("rect"), "rect")

    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在，请先登记剖面边界")
    prof_rect = {"x0": prof["x0"], "y0": prof["y0"], "x1": prof["x1"], "y1": prof["y1"]}
    if not rect_contains(prof_rect, rect):
        raise ApiError(400, "rect_outside_profile",
                       "影像覆盖矩形必须整块位于剖面固定边界内",
                       details={"profile_bounds": prof_rect, "rect": rect})

    if get_image_row(conn, image_id) is not None:
        raise ApiError(409, "image_exists", f"影像编号 {image_id} 已登记；唯一编号不可复用")

    # 登记时覆盖区域必须仍未剥取：与任何已取范围有正面积交即拒绝（边缘接触允许）。
    ex_rows = conn.execute(
        "SELECT receipt_id,x0,y0,x1,y1 FROM extractions WHERE profile_id=?",
        (profile_id,),
    ).fetchall()
    overlaps = []
    for er in ex_rows:
        ex_rect = extraction_rect_from_row(er)
        inter = intersection_rect(rect, ex_rect)
        if inter is not None:
            overlaps.append({"receipt_id": er["receipt_id"], "extraction_rect": ex_rect,
                             "intersection": inter})
    if overlaps:
        raise ApiError(409, "image_coverage_overlaps_extraction",
                       "影像登记时其覆盖区域必须仍未剥取；该覆盖与已取范围存在面积重叠",
                       details={"overlaps": overlaps})

    conn.execute(
        """INSERT INTO images(image_id,profile_id,batch,direction,x0,y0,x1,y1,
                              status,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (image_id, profile_id, batch, direction,
         rect["x0"], rect["y0"], rect["x1"], rect["y1"],
         IMAGE_STATUS_REGISTERED, now_iso()),
    )
    row = get_image_row(conn, image_id)
    return 201, {"image": image_to_dict(row)}


def action_verify_image(conn: sqlite3.Connection, image_id: str, body: dict):
    row = get_image_row(conn, image_id)
    if row is None:
        raise ApiError(404, "image_not_found", f"影像 {image_id} 不存在")
    if row["status"] == IMAGE_STATUS_CONDEMNED:
        raise ApiError(409, "image_condemned",
                       f"影像 {image_id} 已判废，不能再核验为证据；原记录保留")
    changed = False
    if row["status"] == IMAGE_STATUS_REGISTERED:
        conn.execute(
            "UPDATE images SET status=?, verified_at=? WHERE image_id=?",
            (IMAGE_STATUS_VERIFIED, now_iso(), image_id),
        )
        changed = True
    # verified -> verified 视为幂等无操作；剥取后补核验同样走这里，且不检查几何。
    row = get_image_row(conn, image_id)
    return 200, {"image": image_to_dict(row), "changed": changed}


def action_condemn_image(conn: sqlite3.Connection, image_id: str, body: dict):
    row = get_image_row(conn, image_id)
    if row is None:
        raise ApiError(404, "image_not_found", f"影像 {image_id} 不存在")
    reason = body.get("reason")
    if reason is not None and not isinstance(reason, str):
        raise ApiError(400, "invalid_field", "reason 必须是字符串")
    reason = reason.strip() if isinstance(reason, str) and reason.strip() else None
    if reason and len(reason) > 500:
        raise ApiError(400, "invalid_field", "reason 最长 500 字")

    changed = False
    if row["status"] != IMAGE_STATUS_CONDEMNED:
        conn.execute(
            "UPDATE images SET status=?, condemned_at=?, condemn_reason=? WHERE image_id=?",
            (IMAGE_STATUS_CONDEMNED, now_iso(), reason, image_id),
        )
        changed = True
    row = get_image_row(conn, image_id)
    return 200, {"image": image_to_dict(row), "changed": changed}


def load_verified_images(conn: sqlite3.Connection, profile_id: str) -> list:
    rows = conn.execute(
        "SELECT image_id,profile_id,batch,direction,x0,y0,x1,y1 "
        "FROM images WHERE profile_id=? AND status=? ORDER BY image_id",
        (profile_id, IMAGE_STATUS_VERIFIED),
    ).fetchall()
    return [{
        "image_id": r["image_id"],
        "batch": r["batch"],
        "direction": r["direction"],
        "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
    } for r in rows]


def action_create_extraction(conn: sqlite3.Connection, body: dict):
    profile_id = require_text(body, "profile_id", 64)
    rect = parse_rect(body.get("rect"), "rect")
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None

    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    prof_rect = {"x0": prof["x0"], "y0": prof["y0"], "x1": prof["x1"], "y1": prof["y1"]}
    if not rect_contains(prof_rect, rect):
        raise ApiError(400, "rect_outside_profile",
                       "一次剥取的整块范围必须位于剖面固定边界内",
                       details={"profile_bounds": prof_rect, "rect": rect})

    # 1) 不得与任何已取范围正面积重叠（半开语义，边缘接触允许）。
    ex_rows = conn.execute(
        "SELECT receipt_id,x0,y0,x1,y1,created_at FROM extractions WHERE profile_id=?",
        (profile_id,),
    ).fetchall()
    overlaps = []
    for er in ex_rows:
        ex_rect = extraction_rect_from_row(er)
        inter = intersection_rect(rect, ex_rect)
        if inter is not None:
            overlaps.append({
                "receipt_id": er["receipt_id"],
                "extraction_rect": ex_rect,
                "intersection": inter,
            })
    if overlaps:
        # 整笔拒绝：此时尚未写入任何剥取数据。
        raise ApiError(409, "extraction_overlap",
                       "剥取范围与已取范围存在面积重叠，整笔拒绝",
                       details={"overlaps": overlaps})

    # 2) 范围内每一处都必须有同批次有效左+右同时覆盖。
    verified_images = load_verified_images(conn, profile_id)
    analysis = analyze_scope(rect, verified_images, [])
    missing_cells = [c for c in analysis["cells"] if not c["evidenced"]]
    if missing_cells:
        missing_runs = merge_cells(missing_cells, lambda c: 1)
        missing_rects = [{"rect": run_rect(r)} for r in missing_runs]
        raise ApiError(
            422, "insufficient_evidence",
            "剥取范围内存在没有「同批次有效左视+右视」同时覆盖的区域，整笔拒绝",
            details={
                "missing_evidence": missing_rects,
                "rule": "每一点都需同一测绘批次的一张 verified 左视与一张 verified 右视覆盖；"
                        "不同批次不得拼对；仅登记/未核验/已判废影像不算证据。",
            },
        )

    # 3) 全部有证：按服务确定性规则为每个原子单元选组合，再合并同组合分片。
    combo_runs = merge_cells(analysis["cells"], lambda c: c["combo"])
    pieces = []
    for run in combo_runs:
        batch, left_id, right_id = run["label"]
        pieces.append({
            "rect": run_rect(run),
            "batch": batch,
            "left_image_id": left_id,
            "right_image_id": right_id,
        })
    pieces.sort(key=lambda p: (p["rect"]["y0"], p["rect"]["x0"]))

    receipt_id = "RCP-" + uuid.uuid4().hex
    created_at = now_iso()
    conn.execute(
        "INSERT INTO extractions(receipt_id,profile_id,x0,y0,x1,y1,note,created_at) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (receipt_id, profile_id, rect["x0"], rect["y0"], rect["x1"], rect["y1"],
         note, created_at),
    )
    for seq, p in enumerate(pieces, start=1):
        r = p["rect"]
        conn.execute(
            """INSERT INTO extraction_pieces
               (receipt_id,seq,x0,y0,x1,y1,batch,left_image_id,right_image_id)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (receipt_id, seq, r["x0"], r["y0"], r["x1"], r["y1"],
             p["batch"], p["left_image_id"], p["right_image_id"]),
        )

    receipt = {
        "receipt_id": receipt_id,
        "profile_id": profile_id,
        "rect": rect,
        "note": note,
        "created_at": created_at,
        "selection_rule": "多种合法组合时，服务按批次号字典序、影像编号字典序确定性选定",
        "pieces": [{"seq": i, **p} for i, p in enumerate(pieces, start=1)],
    }
    return 201, {"receipt": receipt}


# ---------------------------------------------------------------------------
# 查询与追查
# ---------------------------------------------------------------------------

def build_query(conn: sqlite3.Connection, profile_id: str, qrect):
    prof_row = get_profile_row(conn, profile_id)
    if prof_row is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    prof = profile_to_dict(prof_row)
    prof_rect = prof["rect"]
    if qrect is None:
        qrect = dict(prof_rect)
    elif not rect_contains(prof_rect, qrect):
        raise ApiError(400, "query_rect_outside_profile",
                       "查询范围必须位于剖面固定边界内（缺省查询整个剖面）",
                       details={"profile_bounds": prof_rect})

    verified_images = load_verified_images(conn, profile_id)
    ex_rows = conn.execute(
        "SELECT * FROM extractions WHERE profile_id=? ORDER BY created_at, receipt_id",
        (profile_id,),
    ).fetchall()
    exts = [{"receipt_id": r["receipt_id"], "rect": extraction_rect_from_row(r)} for r in ex_rows]

    analysis = analyze_scope(qrect, verified_images, exts)
    cells = analysis["cells"]

    # 完整分区：每个合并矩形带状态与（已取时的）回执号。
    def region_label(c):
        if c["receipt_id"] is not None:
            return ("X", c["receipt_id"], bool(c["evidenced"]))
        return ("U", bool(c["evidenced"]))

    region_runs = merge_cells(cells, region_label)
    regions = []
    for run in region_runs:
        kind, *rest = run["label"]
        r = run_rect(run)
        if kind == "X":
            receipt_id, evidenced = rest
            state = "extracted_evidenced" if evidenced else "extracted_missing"
            regions.append({"rect": r, "state": state, "receipt_id": receipt_id})
        else:
            (evidenced,) = rest
            state = "ready" if evidenced else "missing_evidence"
            regions.append({"rect": r, "state": state})

    # 面积对账（合并分区必须精确覆盖查询范围）
    areas = {
        "range_mm2": rect_area(qrect),
        "extracted_mm2": 0,
        "extracted_currently_missing_mm2": 0,
        "unextracted_ready_mm2": 0,
        "unextracted_missing_mm2": 0,
    }
    for reg in regions:
        a = rect_area(reg["rect"])
        if reg["state"] == "extracted_evidenced":
            areas["extracted_mm2"] += a
        elif reg["state"] == "extracted_missing":
            areas["extracted_mm2"] += a
            areas["extracted_currently_missing_mm2"] += a
        elif reg["state"] == "ready":
            areas["unextracted_ready_mm2"] += a
        else:
            areas["unextracted_missing_mm2"] += a

    # 每个与查询范围相交的回执：已取范围 + 查询区内当前缺证子区 + 原始组合。
    piece_rows = conn.execute(
        """SELECT * FROM extraction_pieces
           WHERE receipt_id IN (SELECT receipt_id FROM extractions WHERE profile_id=?)
           ORDER BY receipt_id, seq""",
        (profile_id,),
    ).fetchall()
    pieces_by_receipt = {}
    for pr in piece_rows:
        pieces_by_receipt.setdefault(pr["receipt_id"], []).append(piece_to_dict(pr))

    extracted_out = []
    for er in ex_rows:
        er_rect = extraction_rect_from_row(er)
        inter = intersection_rect(er_rect, qrect)
        if inter is None:
            continue
        rid = er["receipt_id"]
        miss_cells = [c for c in cells
                      if c["receipt_id"] == rid and not c["evidenced"]]
        miss_runs = merge_cells(miss_cells, lambda c: 1)
        missing_rects = [run_rect(r) for r in miss_runs]
        miss_area = sum(rect_area(m) for m in missing_rects)
        inter_area = rect_area(inter)
        if miss_area == 0:
            current_status = "full"
        elif miss_area == inter_area:
            current_status = "none"
        else:
            current_status = "partial"
        extracted_out.append({
            "receipt_id": rid,
            "rect": er_rect,
            "created_at": er["created_at"],
            "note": er["note"],
            "query_intersection": inter,
            "current_evidence_status": current_status,
            "currently_missing_evidence": [{"rect": m} for m in missing_rects],
            "saved_combinations": pieces_by_receipt.get(rid, []),
        })

    ready_runs = merge_cells(
        [c for c in cells if c["receipt_id"] is None and c["evidenced"]], lambda c: 1)
    missing_runs = merge_cells(
        [c for c in cells if c["receipt_id"] is None and not c["evidenced"]], lambda c: 1)
    ready_rects = [{"rect": run_rect(r)} for r in ready_runs]
    missing_rects = [{"rect": run_rect(r)} for r in missing_runs]

    return {
        "service": SERVICE_NAME,
        "profile_id": profile_id,
        "range": qrect,
        "half_open": True,
        "generated_at": now_iso(),
        "evidence_rule": "每一处需同一测绘批次的一张 verified 左视(L)与一张 verified 右视(R)同时覆盖；"
                         "不同批次不得拼对；半开矩形边缘接触不算面积重叠。",
        "regions": regions,
        "extracted": extracted_out,
        "unextracted": {
            "ready": ready_rects,
            "missing_evidence": missing_rects,
        },
        # 便捷字段：未取且当前缺证的区域（已取区域内的缺证见 extracted[].currently_missing_evidence）
        "missing_evidence": missing_rects,
        "areas_mm2": areas,
    }


def build_receipt_detail(conn: sqlite3.Connection, receipt_id: str):
    row = conn.execute("SELECT * FROM extractions WHERE receipt_id=?", (receipt_id,)).fetchone()
    if row is None:
        raise ApiError(404, "receipt_not_found", f"剥取回执 {receipt_id} 不存在")
    pieces = [piece_to_dict(r) for r in conn.execute(
        "SELECT * FROM extraction_pieces WHERE receipt_id=? ORDER BY seq", (receipt_id,)).fetchall()]

    rect = extraction_rect_from_row(row)
    verified_images = load_verified_images(conn, row["profile_id"])
    cells = analyze_scope(rect, verified_images, [])["cells"]
    missing_runs = merge_cells([c for c in cells if not c["evidenced"]], lambda c: 1)
    missing_rects = [run_rect(r) for r in missing_runs]
    miss_area = sum(rect_area(m) for m in missing_rects)
    total_area = rect_area(rect)
    if miss_area == 0:
        current_status = "full"
    elif miss_area == total_area:
        current_status = "none"
    else:
        current_status = "partial"

    # 逐分片核对：原引影像当前状态 + 该分片是否仍被（任意批次的）当前有效组合覆盖。
    for p in pieces:
        left_row = get_image_row(conn, p["left_image_id"])
        right_row = get_image_row(conn, p["right_image_id"])
        p["cited_left_status"] = left_row["status"] if left_row else None
        p["cited_right_status"] = right_row["status"] if right_row else None
        p["cited_combo_still_valid"] = (
            left_row is not None and right_row is not None
            and left_row["status"] == IMAGE_STATUS_VERIFIED
            and right_row["status"] == IMAGE_STATUS_VERIFIED
        )
        p["piece_currently_covered"] = not any(
            positive_overlap(p["rect"], m) for m in missing_rects
        )

    return {
        "receipt": {
            **receipt_summary(row),
            "pieces": pieces,
            "current_assessment": {
                "evidence_status": current_status,
                "currently_missing_evidence": [{"rect": m} for m in missing_rects],
                "note": "原回执组合为剥取当时的合法依据，永久保留、不被事后核验替换；"
                        "若原引影像失效但另有有效组合覆盖同一处，则该处 piece_currently_covered 仍为 true。",
            },
        }
    }


# ---------------------------------------------------------------------------
# 土样来源分配：整数毫克流网络 + 最小保证留样
# ---------------------------------------------------------------------------
#
# 业务模型（见任务说明）
# --------------------
# * 每张剥取回执 R 首次入库的盒 B_R 是该回执材料进入盒网络的唯一入口，
#   净重 W_R 即该回执在系统内的全部来源质量；入库时登记回执固定最低留样 m_R。
# * 每次混合/分装是一个「黑箱转运节点」：投入盒整盒退役、产出新盒带已知净重，
#   操作总重分别守恒。记录不含均匀比例信息，因此某盒内各来源质量是未知的
#   整数分配，只需满足：每个操作按来源守恒、每盒来源质量之和=盒净重。
# * 锁定检测单时，把「本单盒 + 其他待交接锁定盒 + 已交接盒」视为已承诺集合 C，
#   其余在库未锁定盒为自由留样集合 F。要求在**所有**符合历史的整数分配下，
#   每张回执 R 在 F 中的质量都 >= m_R。
#
# 算法
# ----
# 对每张回执 R 单独建一个单商品整数流网络（商品=回执 R 的毫克）：
#   s -> B_R(容量 W_R)；每个盒节点按其去向连边：
#     - 被某操作退役：盒 -> 操作节点，容量=盒净重；
#     - 仍是终端盒：盒 -> t，容量=盒净重，属于 F 时费用 1，属于 C 时费用 0；
#   每个操作节点 -> 每个产出盒，容量=产出盒净重，费用 0。
# 发送恰好 W_R 单位的最小费用整数流：最小费用就是「R 在 F 中至少能被保证
# 留下的毫克数」g_R（费用按流经 F 终端边的毫克数累计，增广按瓶颈成块进行，
# 绝不逐毫克展开）。
#
# 为什么单回执最优值就是联合分配下的最坏值
# ----------------------------------------
# 任一合法联合分配在 R 上的投影都是该网络的合法流，故 R 在 F 中的质量
# 不可能低于最小费用。反过来，取该最小费用（或任意）R 流后，按操作时间
# 顺序做整数运输表补全：每个操作上 R 的输入/输出总量已由流守恒固定，
# 剩余质量按各其他回执的输入边距与产出盒余量做整数运输（行列和相等的
# 整数运输矩阵总存在，贪心即可），即可构造出完整的多来源整数分配。
# 因此逐回执求到的 g_R 正是「全部可行分配下的最小保证量」，锁单条件
# 可逐回执独立判定：g_R >= m_R 对所有入库回执成立。

class MinCostFlow:
    """稀疏图最小费用流（SSP + Dijkstra 势能）；容量/费用均为整数。

    边用可变列表 [to, cap, cost, rev_index] 表示；每次增广取路径瓶颈容量，
    一次推进成块的毫克数，复杂度只与节点/边数及增广次数有关。
    """

    def __init__(self, n: int):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int, cost: int):
        forward = [v, cap, cost, len(self.graph[v])]
        backward = [u, 0, -cost, len(self.graph[u])]
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def min_cost_flow(self, s: int, t: int, required: int):
        import heapq
        n = self.n
        potential = [0] * n          # 势能保证约化费用非负
        flow = 0
        total_cost = 0
        INF = 10 ** 100
        while flow < required:
            dist = [INF] * n
            prev_node = [-1] * n
            prev_edge = [-1] * n
            dist[s] = 0
            heap = [(0, s)]
            while heap:
                d, u = heapq.heappop(heap)
                if d != dist[u]:
                    continue
                for ei, e in enumerate(self.graph[u]):
                    v, cap, cost, _rev = e
                    if cap <= 0:
                        continue
                    reduced = cost + potential[u] - potential[v]
                    nd = d + reduced
                    if nd < dist[v]:
                        dist[v] = nd
                        prev_node[v] = u
                        prev_edge[v] = ei
                        heapq.heappush(heap, (nd, v))
            if dist[t] == INF:
                raise RuntimeError("provenance flow network is infeasible")
            for v in range(n):
                if dist[v] < INF:
                    potential[v] += dist[v]
            add = required - flow
            v = t
            while v != s:
                e = self.graph[prev_node[v]][prev_edge[v]]
                if e[1] < add:
                    add = e[1]
                v = prev_node[v]
            v = t
            while v != s:
                u = prev_node[v]
                e = self.graph[u][prev_edge[v]]
                e[1] -= add
                rev_index = e[3]
                rev = self.graph[v][rev_index]
                rev[1] += add
                total_cost += add * e[2]
                v = u
            flow += add
        return total_cost, flow


def load_profile_sample_graph(conn: sqlite3.Connection, profile_id: str) -> dict:
    """加载某剖面全部入库回执、盒、操作及其投入产出关系（只读）。"""
    intakes = [dict(r) for r in conn.execute(
        """SELECT receipt_id, box_id AS intake_box_id, net_weight_mg AS weight_mg,
                  min_reserve_mg, note, created_at
           FROM box_intakes WHERE profile_id=? ORDER BY created_at, receipt_id""",
        (profile_id,),
    ).fetchall()]
    boxes = [dict(r) for r in conn.execute(
        """SELECT box_id, profile_id, weight_mg, origin, source_receipt_id,
                  status, retired_by_op_id, locked_by_order_id, handed_by_order_id
           FROM sample_boxes WHERE profile_id=? ORDER BY created_at, box_id""",
        (profile_id,),
    ).fetchall()]
    ops = [dict(r) for r in conn.execute(
        "SELECT op_id, profile_id, op_seq, note, total_input_mg, total_output_mg, created_at "
        "FROM sample_operations WHERE profile_id=? ORDER BY op_seq",
        (profile_id,),
    ).fetchall()]
    inputs_by_op = {}
    for r in conn.execute(
        "SELECT op_id, box_id, seq, weight_mg FROM sample_op_inputs "
        "WHERE op_id IN (SELECT op_id FROM sample_operations WHERE profile_id=?) "
        "ORDER BY op_id, seq", (profile_id,),
    ).fetchall():
        inputs_by_op.setdefault(r["op_id"], []).append(dict(r))
    outputs_by_op = {}
    for r in conn.execute(
        "SELECT op_id, box_id, seq, weight_mg FROM sample_op_outputs "
        "WHERE op_id IN (SELECT op_id FROM sample_operations WHERE profile_id=?) "
        "ORDER BY op_id, seq", (profile_id,),
    ).fetchall():
        outputs_by_op.setdefault(r["op_id"], []).append(dict(r))
    return {
        "intakes": intakes,
        "boxes": {b["box_id"]: b for b in boxes},
        "box_list": boxes,
        "ops": ops,
        "inputs_by_op": inputs_by_op,
        "outputs_by_op": outputs_by_op,
    }


def guaranteed_min_for_receipt(graph: dict, intake: dict, free_box_ids: set) -> int:
    """
    计算某张入库回执在全部可行整数来源分配下，于自由留样盒 F 中能保证留下的
    最少毫克数（最小费用流的最小费用）。
    """
    boxes = graph["box_list"]
    ops = graph["ops"]
    s = 0
    t = 1
    # 节点编号：s=0, t=1；盒节点从 2 开始，操作节点紧随盒节点。
    box_node = {b["box_id"]: 2 + i for i, b in enumerate(boxes)}
    op_node = {o["op_id"]: 2 + len(boxes) + i for i, o in enumerate(ops)}
    mcf = MinCostFlow(2 + len(boxes) + len(ops))

    target_box = intake["intake_box_id"]
    supply = int(intake["weight_mg"])
    # 回执材料在其首次入库盒中为纯来源、总量 W_R。
    mcf.add_edge(s, box_node[target_box], supply, 0)

    for b in boxes:
        bid = b["box_id"]
        w = int(b["weight_mg"])
        if b["retired_by_op_id"]:
            # 该盒已整盒投入某操作 -> 流向操作转运节点。
            mcf.add_edge(box_node[bid], op_node[b["retired_by_op_id"]], w, 0)
        else:
            # 终端盒（active/locked/handed）：进入汇点；自由留样盒每毫克费用 1，
            # 已承诺盒（本单候选/其他锁定/已交接）费用 0。
            cost = 1 if bid in free_box_ids else 0
            mcf.add_edge(box_node[bid], t, w, cost)

    for o in ops:
        oid = o["op_id"]
        for out in graph["outputs_by_op"].get(oid, []):
            mcf.add_edge(op_node[oid], box_node[out["box_id"]],
                         int(out["weight_mg"]), 0)

    cost, flowed = mcf.min_cost_flow(s, t, supply)
    if flowed != supply:  # 理论不可达；历史守恒由写事务保证
        raise RuntimeError(f"receipt {intake['receipt_id']} provenance flow "
                           f"short: {flowed}/{supply}")
    return int(cost)


def compute_reserve_guarantees(conn: sqlite3.Connection, profile_id: str,
                                free_box_ids) -> list:
    """
    对剖面每张已入库回执计算 (guaranteed_min_mg, min_reserve_mg, sufficient)。
    free_box_ids: 本次判定中计入「扣除后仍在库自由留样」的盒编号集合。
    返回按入库时间排序的字典列表。
    """
    graph = load_profile_sample_graph(conn, profile_id)
    free_set = set(free_box_ids)
    result = []
    for intake in graph["intakes"]:
        g = guaranteed_min_for_receipt(graph, intake, free_set)
        req_min = int(intake["min_reserve_mg"])
        result.append({
            "receipt_id": intake["receipt_id"],
            "intake_box_id": intake["intake_box_id"],
            "intake_weight_mg": int(intake["weight_mg"]),
            "min_reserve_mg": req_min,
            "guaranteed_min_mg": g,
            "shortfall_mg": max(0, req_min - g),
            "sufficient": g >= req_min,
        })
    return result


def current_free_box_ids(conn: sqlite3.Connection, profile_id: str,
                         exclude_box_ids=None) -> list:
    """当前在库未锁定盒；exclude 用于把本单候选盒也从自由集合中扣除。"""
    exclude = set(exclude_box_ids or ())
    rows = conn.execute(
        "SELECT box_id FROM sample_boxes WHERE profile_id=? AND status=? "
        "ORDER BY created_at, box_id",
        (profile_id, BOX_ACTIVE),
    ).fetchall()
    return [r["box_id"] for r in rows if r["box_id"] not in exclude]


# ---------------------------------------------------------------------------
# 土样送样子系统：行 -> 字典 与领域动作（均在 BEGIN IMMEDIATE 事务内执行）
# ---------------------------------------------------------------------------

def parse_mg(value, field: str, *, allow_zero: bool = False) -> int:
    """解析正整数毫克净重/留样量；显式拒绝布尔、浮点、字符串与越界值。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "invalid_weight",
                       f"字段 {field} 必须是整数毫克（收到 {value!r}）")
    if value < 0 or (value == 0 and not allow_zero):
        raise ApiError(400, "invalid_weight",
                       f"字段 {field} 必须是{('非负' if allow_zero else '正')}整数毫克（收到 {value}）")
    if value > MAX_WEIGHT_MG:
        raise ApiError(400, "weight_out_of_range",
                       f"字段 {field}={value} 超过 SQLite 整数上限 {MAX_WEIGHT_MG} mg")
    return value


def parse_box_id(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "invalid_box_id", f"字段 {field} 必须是非空盒编号字符串")
    bid = value.strip()
    if len(bid) > MAX_ID_LEN or any(ord(ch) < 32 for ch in bid) or "/" in bid:
        raise ApiError(400, "invalid_box_id",
                       f"字段 {field} 盒编号长度需 1..{MAX_ID_LEN} 且不含 '/' 或控制字符")
    return bid


def box_to_dict(r: sqlite3.Row) -> dict:
    return {
        "box_id": r["box_id"],
        "profile_id": r["profile_id"],
        "weight_mg": r["weight_mg"],
        "origin": r["origin"],
        "source_receipt_id": r["source_receipt_id"],
        "intake_receipt_id": r["intake_receipt_id"],
        "status": r["status"],
        "retired_by_op_id": r["retired_by_op_id"],
        "locked_by_order_id": r["locked_by_order_id"],
        "handed_by_order_id": r["handed_by_order_id"],
        "created_at": r["created_at"],
    }


def get_box_row(conn: sqlite3.Connection, box_id: str):
    return conn.execute("SELECT * FROM sample_boxes WHERE box_id=?", (box_id,)).fetchone()


def get_order_row(conn: sqlite3.Connection, order_id: str):
    return conn.execute("SELECT * FROM test_orders WHERE order_id=?", (order_id,)).fetchone()


def order_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    boxes = conn.execute(
        "SELECT box_id,seq,weight_mg FROM test_order_boxes WHERE order_id=? ORDER BY seq",
        (row["order_id"],)).fetchall()
    box_list = [{"seq": b["seq"], "box_id": b["box_id"], "weight_mg": b["weight_mg"]}
                for b in boxes]
    return {
        "order_id": row["order_id"],
        "profile_id": row["profile_id"],
        "status": row["status"],
        "note": row["note"],
        "req_id": row["req_id"],
        "created_at": row["created_at"],
        "locked_at": row["locked_at"],
        "withdrawn_at": row["withdrawn_at"],
        "handed_at": row["handed_at"],
        "box_count": len(box_list),
        "total_weight_mg": sum(b["weight_mg"] for b in box_list),
        "boxes": box_list,
    }


def operation_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    inputs = [dict(seq=r["seq"], box_id=r["box_id"], weight_mg=r["weight_mg"])
              for r in conn.execute(
                  "SELECT seq,box_id,weight_mg FROM sample_op_inputs "
                  "WHERE op_id=? ORDER BY seq", (row["op_id"],)).fetchall()]
    outputs = [dict(seq=r["seq"], box_id=r["box_id"], weight_mg=r["weight_mg"])
               for r in conn.execute(
                   "SELECT seq,box_id,weight_mg FROM sample_op_outputs "
                   "WHERE op_id=? ORDER BY seq", (row["op_id"],)).fetchall()]
    return {
        "op_id": row["op_id"],
        "profile_id": row["profile_id"],
        "op_seq": row["op_seq"],
        "kind": "mix_or_split",
        "note": row["note"],
        "created_at": row["created_at"],
        "total_input_mg": row["total_input_mg"],
        "total_output_mg": row["total_output_mg"],
        "inputs": inputs,
        "outputs": outputs,
    }


def action_register_intake(conn: sqlite3.Connection, body: dict):
    """以一张已有剥取回执为来源首次入库一盒，登记净重与该回执固定最低留样量。"""
    receipt_id = require_text(body, "receipt_id", MAX_ID_LEN)
    box_id = parse_box_id(body.get("box_id"), "box_id")
    net_weight = parse_mg(body.get("net_weight_mg"), "net_weight_mg")
    min_reserve = parse_mg(body.get("min_reserve_mg"), "min_reserve_mg", allow_zero=True)
    if min_reserve > net_weight:
        raise ApiError(400, "min_reserve_exceeds_weight",
                       f"回执 {receipt_id} 最低留样量 {min_reserve} mg 不得超过入库净重 "
                       f"{net_weight} mg",
                       details={"min_reserve_mg": min_reserve, "net_weight_mg": net_weight})
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    receipt = conn.execute(
        "SELECT receipt_id, profile_id FROM extractions WHERE receipt_id=?",
        (receipt_id,)).fetchone()
    if receipt is None:
        raise ApiError(404, "receipt_not_found",
                       f"剥取回执 {receipt_id} 不存在；入库必须以已有剥取回执为来源")
    profile_id = receipt["profile_id"]

    if conn.execute("SELECT 1 FROM box_intakes WHERE receipt_id=?", (receipt_id,)).fetchone():
        raise ApiError(409, "receipt_already_intaked",
                       f"回执 {receipt_id} 已首次入库一盒；每张回执只能入库一次")
    if get_box_row(conn, box_id) is not None or conn.execute(
            "SELECT 1 FROM box_intakes WHERE box_id=?", (box_id,)).fetchone():
        raise ApiError(409, "box_id_reused",
                       f"盒编号 {box_id} 已被使用；盒编号在退役或离库后仍不得复用")

    now = now_iso()
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO box_intakes(receipt_id,profile_id,box_id,net_weight_mg,
                                   min_reserve_mg,note,req_id,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (receipt_id, profile_id, box_id, net_weight, min_reserve, note, req_id, now),
    )
    conn.execute(
        """INSERT INTO sample_boxes(box_id,profile_id,weight_mg,origin,source_receipt_id,
                                    status,intake_receipt_id,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (box_id, profile_id, net_weight, "intake", receipt_id,
         BOX_ACTIVE, receipt_id, now),
    )
    box_row = get_box_row(conn, box_id)
    intake = {
        "receipt_id": receipt_id,
        "profile_id": profile_id,
        "box_id": box_id,
        "net_weight_mg": net_weight,
        "min_reserve_mg": min_reserve,
        "note": note,
        "created_at": now,
    }
    return 201, {"intake": intake, "box": box_to_dict(box_row)}


def _parse_box_id_list(raw, field: str, *, min_items: int = 1) -> list:
    if not isinstance(raw, list) or len(raw) < min_items:
        raise ApiError(400, "invalid_box_list",
                       f"字段 {field} 必须是至少 {min_items} 个盒编号的数组")
    ids = [parse_box_id(v, f"{field}[{i}]") for i, v in enumerate(raw)]
    if len(set(ids)) != len(ids):
        raise ApiError(400, "duplicate_box_in_list",
                       f"字段 {field} 中盒编号不得重复: {sorted({x for x in ids if ids.count(x) > 1})}")
    return ids


def action_register_operation(conn: sqlite3.Connection, body: dict):
    """登记一次混合/分装：若干同剖面在库未锁定盒整盒投入，产出若干新盒。

    投入盒退役；新盒总重必须等于投入总重。来源如何在各产出盒间分配不作记录，
    由流网络在锁单/查询时统一做「全部可行分配」判定。
    """
    input_ids = _parse_box_id_list(body.get("inputs"), "inputs")
    raw_outputs = body.get("outputs")
    if not isinstance(raw_outputs, list) or not raw_outputs:
        raise ApiError(400, "invalid_outputs", "字段 outputs 必须是非空数组，每项含 box_id 与正整数 weight_mg")
    outputs = []
    output_ids = []
    for i, item in enumerate(raw_outputs):
        if not isinstance(item, dict):
            raise ApiError(400, "invalid_outputs", f"outputs[{i}] 必须是对象 {{box_id, weight_mg}}")
        oid_box = parse_box_id(item.get("box_id"), f"outputs[{i}].box_id")
        w = parse_mg(item.get("weight_mg"), f"outputs[{i}].weight_mg")
        if oid_box in output_ids:
            raise ApiError(400, "duplicate_output_box", f"产出盒编号 {oid_box} 重复")
        output_ids.append(oid_box)
        outputs.append({"box_id": oid_box, "weight_mg": w})

    profile_id = body.get("profile_id")
    if profile_id is not None:
        profile_id = require_text(body, "profile_id", 64)
        if get_profile_row(conn, profile_id) is None:
            raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    # 投入盒必须全部存在、在库未锁定、属于同一剖面。
    input_rows = {}
    missing = []
    for bid in input_ids:
        row = get_box_row(conn, bid)
        if row is None:
            missing.append(bid)
        else:
            input_rows[bid] = row
    if missing:
        raise ApiError(404, "box_not_found",
                       f"投入盒不存在: {', '.join(missing)}",
                       details={"missing_box_ids": missing})
    profiles = {r["profile_id"] for r in input_rows.values()}
    if len(profiles) != 1:
        raise ApiError(400, "box_profile_mismatch",
                       "一次混合/分装的投入盒必须属于同一剖面",
                       details={"profile_ids": sorted(profiles)})
    derived_profile = next(iter(profiles))
    if profile_id is not None and profile_id != derived_profile:
        raise ApiError(400, "box_profile_mismatch",
                       f"请求 profile_id={profile_id} 与投入盒所属剖面 {derived_profile} 不一致",
                       details={"requested_profile_id": profile_id,
                                "box_profile_id": derived_profile})
    profile_id = derived_profile

    unavailable = []
    for bid in input_ids:
        row = input_rows[bid]
        if row["status"] != BOX_ACTIVE:
            unavailable.append({
                "box_id": bid, "status": row["status"],
                "locked_by_order_id": row["locked_by_order_id"],
                "handed_by_order_id": row["handed_by_order_id"],
                "retired_by_op_id": row["retired_by_op_id"],
            })
    if unavailable:
        raise ApiError(409, "box_not_available",
                       "只有在库、未锁定(active)的盒可以整盒投入混合/分装；"
                       "已锁定/已交接/已退役盒不得投入",
                       details={"unavailable_boxes": unavailable})

    # 产出新盒编号必须从未使用过（含退役/离库盒，编号永不复用）。
    reused = [bid for bid in output_ids if get_box_row(conn, bid) is not None]
    if reused:
        raise ApiError(409, "box_id_reused",
                       f"产出盒编号已存在（编号在退役或离库后仍不得复用）: {', '.join(reused)}",
                       details={"reused_box_ids": reused})
    overlap_io = sorted(set(input_ids) & set(output_ids))
    if overlap_io:
        raise ApiError(409, "box_id_reused",
                       f"产出盒编号不得与投入盒相同: {', '.join(overlap_io)}",
                       details={"reused_box_ids": overlap_io})

    total_input = sum(int(input_rows[bid]["weight_mg"]) for bid in input_ids)
    total_output = sum(o["weight_mg"] for o in outputs)
    if total_input != total_output:
        # 整笔拒绝：此时尚未写入任何操作/盒数据（savepoint 亦会兜底回滚）。
        raise ApiError(400, "weight_conservation_mismatch",
                       "新盒总重必须等于投入总重（各次操作分别守恒）",
                       details={"total_input_mg": total_input,
                                "total_output_mg": total_output,
                                "input_weights": [
                                    {"box_id": bid, "weight_mg": int(input_rows[bid]["weight_mg"])}
                                    for bid in input_ids],
                                "outputs": outputs})

    # ---- 全部校验通过，开始落库（单事务；dispatch 另有 savepoint 兜底） ----
    op_id = "OP-" + uuid.uuid4().hex
    now = now_iso()
    req_id = body.get("req_id") or ""
    op_seq = conn.execute(
        "SELECT COALESCE(MAX(op_seq),0)+1 FROM sample_operations WHERE profile_id=?",
        (profile_id,),
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO sample_operations(op_id,profile_id,op_seq,note,req_id,
                                          total_input_mg,total_output_mg,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (op_id, profile_id, op_seq, note, req_id, total_input, total_output, now),
    )
    for seq, bid in enumerate(input_ids, start=1):
        w = int(input_rows[bid]["weight_mg"])
        conn.execute(
            "INSERT INTO sample_op_inputs(op_id,box_id,seq,weight_mg) VALUES(?,?,?,?)",
            (op_id, bid, seq, w),
        )
        cur = conn.execute(
            "UPDATE sample_boxes SET status=?, retired_by_op_id=? "
            "WHERE box_id=? AND status=?",
            (BOX_RETIRED, op_id, bid, BOX_ACTIVE),
        )
        if cur.rowcount != 1:  # 写锁串行下不可能，防御性检查
            raise ApiError(409, "box_not_available", f"盒 {bid} 在受理时状态已变化")
    for seq, out in enumerate(outputs, start=1):
        bid, w = out["box_id"], out["weight_mg"]
        # 先建盒台账行（sample_op_outputs.box_id 外键指向 sample_boxes），再登记产出关系。
        conn.execute(
            """INSERT INTO sample_boxes(box_id,profile_id,weight_mg,origin,
                                        status,created_at)
               VALUES(?,?,?,?,?,?)""",
            (bid, profile_id, w, "operation", BOX_ACTIVE, now),
        )
        conn.execute(
            "INSERT INTO sample_op_outputs(op_id,box_id,seq,weight_mg) VALUES(?,?,?,?)",
            (op_id, bid, seq, w),
        )

    operation = {
        "op_id": op_id,
        "profile_id": profile_id,
        "kind": "mix_or_split",
        "note": note,
        "created_at": now,
        "total_input_mg": total_input,
        "total_output_mg": total_output,
        "inputs": [{"seq": i, "box_id": bid,
                    "weight_mg": int(input_rows[bid]["weight_mg"])}
                   for i, bid in enumerate(input_ids, start=1)],
        "outputs": [{"seq": i, "box_id": o["box_id"], "weight_mg": o["weight_mg"]}
                    for i, o in enumerate(outputs, start=1)],
        "conservation": "per_operation_integer_mg",
    }
    return 201, {"operation": operation}


def action_lock_test_order(conn: sqlite3.Connection, body: dict):
    """提交检测单：一次锁定同一剖面的若干整盒；留样保证全部可行分配下成立才锁定。"""
    profile_id = require_text(body, "profile_id", 64)
    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    box_ids = _parse_box_id_list(body.get("box_ids"), "box_ids")
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    box_rows = {}
    missing = []
    for bid in box_ids:
        row = get_box_row(conn, bid)
        if row is None:
            missing.append(bid)
        else:
            box_rows[bid] = row
    if missing:
        raise ApiError(404, "box_not_found",
                       f"检测单包含不存在的盒: {', '.join(missing)}",
                       details={"missing_box_ids": missing})

    wrong_profile = [{"box_id": bid, "box_profile_id": r["profile_id"]}
                     for bid, r in box_rows.items() if r["profile_id"] != profile_id]
    if wrong_profile:
        raise ApiError(400, "box_profile_mismatch",
                       "一张检测单只能指定同一剖面的盒",
                       details={"requested_profile_id": profile_id,
                                "boxes": wrong_profile})

    unavailable = [{"box_id": bid, "status": box_rows[bid]["status"],
                    "locked_by_order_id": box_rows[bid]["locked_by_order_id"]}
                   for bid in box_ids if box_rows[bid]["status"] != BOX_ACTIVE]
    if unavailable:
        raise ApiError(409, "box_not_available",
                       "只有在库、未锁定(active)的盒可列入检测单；"
                       "已锁定盒不能被别单占用，已退役/已交接盒不可送样",
                       details={"unavailable_boxes": unavailable})

    # 锁定后仍留在库的自由盒 = 当前 active 盒减去本单名单；
    # 其他待交接锁定盒与已交接盒本就不是 active，已被自然扣除（不重复扣减）。
    free_ids = current_free_box_ids(conn, profile_id, exclude_box_ids=box_ids)
    checks = compute_reserve_guarantees(conn, profile_id, free_ids)
    deficient = [c for c in checks if not c["sufficient"]]
    if deficient:
        # 整单拒绝：不创建检测单、不锁定任何盒（savepoint 兜底）。
        raise ApiError(
            422, "sample_reserve_insufficient",
            "在所有符合历史的整数来源分配下，本单锁定后仍有回执无法保证最低留样量；"
            "检测单整单拒绝，名单未锁定",
            details={
                "profile_id": profile_id,
                "order_boxes": [{"seq": i, "box_id": bid,
                                 "weight_mg": int(box_rows[bid]["weight_mg"])}
                                for i, bid in enumerate(box_ids, start=1)],
                "free_boxes_after_lock": free_ids,
                "receipts": checks,
                "deficient": deficient,
                "rule": "guaranteed_min_mg 为全部可行整数来源分配下，扣除本单、"
                        "其他待交接锁定单与已交接盒后，该回执在自由盒中至少留下的质量",
            },
        )

    # ---- 留样判定通过：一次锁定整份名单 ----
    order_id = "TSO-" + uuid.uuid4().hex
    now = now_iso()
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO test_orders(order_id,profile_id,status,note,req_id,
                                   created_at,locked_at)
           VALUES(?,?,?,?,?,?,?)""",
        (order_id, profile_id, ORDER_PENDING, note, req_id, now, now),
    )
    for seq, bid in enumerate(box_ids, start=1):
        w = int(box_rows[bid]["weight_mg"])
        conn.execute(
            "INSERT INTO test_order_boxes(order_id,box_id,seq,weight_mg) VALUES(?,?,?,?)",
            (order_id, bid, seq, w),
        )
        cur = conn.execute(
            "UPDATE sample_boxes SET status=?, locked_by_order_id=? "
            "WHERE box_id=? AND status=?",
            (BOX_LOCKED, order_id, bid, BOX_ACTIVE),
        )
        if cur.rowcount != 1:
            raise ApiError(409, "box_not_available", f"盒 {bid} 在受理时状态已变化")

    row = get_order_row(conn, order_id)
    return 201, {
        "order": order_to_dict(conn, row),
        "reserve_check": {
            "free_boxes_after_lock": free_ids,
            "receipts": checks,
        },
    }


def action_withdraw_order(conn: sqlite3.Connection, order_id: str, body: dict):
    """待交接单整单撤回：释放全部原盒回在库；已交接单不可撤回。"""
    row = get_order_row(conn, order_id)
    if row is None:
        raise ApiError(404, "order_not_found", f"检测单 {order_id} 不存在")
    if row["status"] == ORDER_HANDED:
        raise ApiError(409, "order_handed_cannot_withdraw",
                       f"检测单 {order_id} 已确认交接、样品离库，不能撤回")
    if row["status"] == ORDER_WITHDRAWN:
        # 对已撤回单的重复受理（新请求编号）幂等返回当前状态，不再释放盒。
        return 200, {"order": order_to_dict(conn, row), "changed": False,
                     "released_boxes": 0}

    now = now_iso()
    conn.execute(
        "UPDATE test_orders SET status=?, withdrawn_at=? WHERE order_id=? AND status=?",
        (ORDER_WITHDRAWN, now, order_id, ORDER_PENDING),
    )
    cur = conn.execute(
        "UPDATE sample_boxes SET status=?, locked_by_order_id=NULL "
        "WHERE locked_by_order_id=? AND status=?",
        (BOX_ACTIVE, order_id, BOX_LOCKED),
    )
    row = get_order_row(conn, order_id)
    return 200, {"order": order_to_dict(conn, row), "changed": True,
                 "released_boxes": cur.rowcount}


def action_handover_order(conn: sqlite3.Connection, order_id: str, body: dict):
    """整单确认交接：盒从此离库（handed）；不重复扣减锁定时已扣除的留样。"""
    row = get_order_row(conn, order_id)
    if row is None:
        raise ApiError(404, "order_not_found", f"检测单 {order_id} 不存在")
    if row["status"] == ORDER_WITHDRAWN:
        raise ApiError(409, "order_withdrawn_cannot_handover",
                       f"检测单 {order_id} 已撤回，请重新提交检测单锁定盒名单")
    if row["status"] == ORDER_HANDED:
        return 200, {"order": order_to_dict(conn, row), "changed": False,
                     "handed_boxes": 0}

    now = now_iso()
    conn.execute(
        "UPDATE test_orders SET status=?, handed_at=? WHERE order_id=? AND status=?",
        (ORDER_HANDED, now, order_id, ORDER_PENDING),
    )
    cur = conn.execute(
        "UPDATE sample_boxes SET status=?, handed_by_order_id=?, locked_by_order_id=NULL "
        "WHERE locked_by_order_id=? AND status=?",
        (BOX_HANDED, order_id, order_id, BOX_LOCKED),
    )
    row = get_order_row(conn, order_id)
    return 200, {"order": order_to_dict(conn, row), "changed": True,
                 "handed_boxes": cur.rowcount}


def build_sample_reserves_response(conn: sqlite3.Connection, profile_id: str) -> dict:
    """查询剖面每张已入库回执在全部可行分配下的最少保证留样与最低要求。"""
    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    free_ids = current_free_box_ids(conn, profile_id)
    checks = compute_reserve_guarantees(conn, profile_id, free_ids)

    def ids_by_status(status):
        return [r["box_id"] for r in conn.execute(
            "SELECT box_id FROM sample_boxes WHERE profile_id=? AND status=? "
            "ORDER BY created_at, box_id", (profile_id, status)).fetchall()]

    free_weight = conn.execute(
        "SELECT COALESCE(SUM(weight_mg),0) FROM sample_boxes "
        "WHERE profile_id=? AND status=?", (profile_id, BOX_ACTIVE)).fetchone()[0]
    intake_count = conn.execute(
        "SELECT COUNT(*) FROM box_intakes WHERE profile_id=?", (profile_id,)).fetchone()[0]
    total_intake = conn.execute(
        "SELECT COALESCE(SUM(net_weight_mg),0) FROM box_intakes WHERE profile_id=?",
        (profile_id,)).fetchone()[0]
    return {
        "service": SERVICE_NAME,
        "profile_id": profile_id,
        "generated_at": now_iso(),
        "rule": "guaranteed_min_mg 由整数毫克来源流网络的最小费用流求得："
                "枚举所有符合历次守恒操作的整数来源分配，取该回执在扣除"
                "待交接锁定单/已交接盒后、仍在库自由盒中的最小来源质量；"
                "计算按容量成块增广，不逐毫克展开。",
        "receipts": checks,
        "free_boxes": free_ids,
        "free_box_weight_mg": int(free_weight),
        "committed_boxes": {
            "locked_pending": ids_by_status(BOX_LOCKED),
            "handed": ids_by_status(BOX_HANDED),
            "retired": ids_by_status(BOX_RETIRED),
        },
        "totals": {
            "intake_receipts": intake_count,
            "total_intake_mg": int(total_intake),
            "all_reserves_met": all(c["sufficient"] for c in checks),
        },
    }


# ---------------------------------------------------------------------------
# HTTP 处理
# ---------------------------------------------------------------------------

class ArchaeoHandler(BaseHTTPRequestHandler):
    server_version = f"{SERVICE_NAME}/{SERVICE_VERSION}"
    protocol_version = "HTTP/1.1"

    # 数据库路径与静默开关由 build_server/测试夹具设置在 HTTPServer 实例上，
    # 处理器通过 self.server.db_path / self.server.quiet 读取。

    def log_message(self, fmt, *args):  # noqa: A003 - 标准库接口
        if not getattr(self.server, "quiet", False):
            sys.stderr.write("[%s] %s\n" % (self.log_date_time_string(), fmt % args))

    # -- 基础输出 -----------------------------------------------------------

    def send_json(self, status: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(400, "invalid_content_length", "Content-Length 非法")
        if length <= 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ApiError(413, "body_too_large", f"请求体超过 {MAX_BODY_BYTES} 字节")
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "invalid_json", "请求体必须是 UTF-8 JSON")
        if not isinstance(body, dict):
            raise ApiError(400, "invalid_body", "JSON 请求体必须是对象")
        return body

    # -- 写请求统一入口（幂等 + 串行事务） ---------------------------------

    def dispatch_write(self, action, body: dict) -> None:
        req_id = body.get("req_id")
        if not isinstance(req_id, str) or not req_id.strip():
            req_id = self.headers.get("X-Request-Id") or self.headers.get("Idempotency-Key")
        if not isinstance(req_id, str) or not req_id.strip():
            raise ApiError(400, "req_id_required",
                           "写请求必须提供请求编号：body.req_id 或请求头 X-Request-Id")
        req_id = req_id.strip()
        # 统一把解析出的 req_id 放回 body，供领域记录落库；指纹在其后计算。
        body["req_id"] = req_id

        parsed = urlparse(self.path)
        path = parsed.path
        # 内容指纹覆盖方法、路径与规范化后的完整内容（含业务字段；req_id 本身也在体内）。
        fingerprint_src = json.dumps(
            {"method": self.command, "path": path, "body": body},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode("utf-8")
        content_hash = hashlib.sha256(fingerprint_src).hexdigest()

        conn = connect_db(self.server.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute(
                "SELECT status_code, response_json, content_hash FROM write_requests WHERE req_id=?",
                (req_id,),
            ).fetchone()
            if old is not None:
                if old["content_hash"] != content_hash:
                    conn.execute("ROLLBACK")
                    raise ApiError(
                        409, "request_id_content_mismatch",
                        f"请求编号 {req_id} 已被使用且内容不同；同一请求编号必须重试完全相同的内容",
                        details={"req_id": req_id},
                    )
                conn.execute("COMMIT")
                self.send_json(int(old["status_code"]), json.loads(old["response_json"]))
                return

            # 领域动作在 SAVEPOINT 内执行：业务拒绝（ApiError）时回滚到保存点，
            # 保证不会留下任何部分业务状态；幂等拒绝回执仍单独写入 write_requests。
            conn.execute("SAVEPOINT biz_action")
            try:
                status, payload = action(conn, body)
            except ApiError as e:
                conn.execute("ROLLBACK TO SAVEPOINT biz_action")
                status, payload = e.status, e.envelope()
            except Exception:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT biz_action")
                except sqlite3.Error:
                    pass
                raise
            else:
                conn.execute("RELEASE SAVEPOINT biz_action")

            conn.execute(
                """INSERT INTO write_requests(req_id,method,path,content_hash,status_code,
                                              response_json,created_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (req_id, self.command, path, content_hash, status,
                 json.dumps(payload, ensure_ascii=False), now_iso()),
            )
            conn.execute("COMMIT")
            self.send_json(status, payload)
        except ApiError:
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    # -- GET ----------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            qs = parse_qs(parsed.query, keep_blank_values=True)
            conn = connect_db(self.server.db_path)
            try:
                if path == "/health":
                    conn.execute("SELECT 1").fetchone()
                    self.send_json(200, {
                        "status": "ok", "service": SERVICE_NAME, "version": SERVICE_VERSION,
                        "time": now_iso(),
                    })
                    return

                if path in ("/", "/api", "/api/"):
                    self.send_json(200, {
                        "service": SERVICE_NAME, "version": SERVICE_VERSION,
                        "endpoints": [
                            "GET  /health",
                            "POST /api/profiles",
                            "GET  /api/profiles",
                            "GET  /api/profiles/<profile_id>",
                            "POST /api/images",
                            "GET  /api/images?profile_id=<id>&status=",
                            "GET  /api/images/<image_id>",
                            "POST /api/images/<image_id>/verify",
                            "POST /api/images/<image_id>/condemn",
                            "GET  /api/profiles/<profile_id>/images",
                            "GET  /api/profiles/<profile_id>/query?x0=&y0=&x1=&y1=",
                            "POST /api/extractions",
                            "GET  /api/receipts?profile_id=",
                            "GET  /api/receipts/<receipt_id>",
                            "POST /api/sample-intakes",
                            "GET  /api/sample-intakes?profile_id=",
                            "POST /api/sample-operations",
                            "GET  /api/sample-operations?profile_id=",
                            "GET  /api/boxes?profile_id=&status=",
                            "GET  /api/boxes/<box_id>",
                            "GET  /api/profiles/<profile_id>/sample-reserves",
                            "POST /api/test-orders",
                            "GET  /api/test-orders?profile_id=&status=",
                            "GET  /api/test-orders/<order_id>",
                            "POST /api/test-orders/<order_id>/withdraw",
                            "POST /api/test-orders/<order_id>/handover",
                        ],
                    })
                    return

                if path == "/api/profiles":
                    rows = conn.execute("SELECT * FROM profiles ORDER BY created_at, profile_id").fetchall()
                    self.send_json(200, {"profiles": [profile_to_dict(r) for r in rows]})
                    return

                if path == "/api/receipts":
                    pid = qs.get("profile_id", [None])[0]
                    if pid:
                        rows = conn.execute(
                            "SELECT * FROM extractions WHERE profile_id=? ORDER BY created_at, receipt_id",
                            (pid,)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM extractions ORDER BY created_at, receipt_id").fetchall()
                    self.send_json(200, {"receipts": [receipt_summary(r) for r in rows]})
                    return

                if path == "/api/images":
                    pid = qs.get("profile_id", [None])[0]
                    status_filter = qs.get("status", [None])[0]
                    if status_filter is not None and status_filter not in (
                            IMAGE_STATUS_REGISTERED, IMAGE_STATUS_VERIFIED, IMAGE_STATUS_CONDEMNED):
                        raise ApiError(400, "invalid_status",
                                       "status 过滤值必须是 registered/verified/condemned")
                    sql = "SELECT * FROM images"
                    clauses, params = [], []
                    if pid:
                        clauses.append("profile_id=?")
                        params.append(pid)
                    if status_filter:
                        clauses.append("status=?")
                        params.append(status_filter)
                    if clauses:
                        sql += " WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY created_at, image_id"
                    rows = conn.execute(sql, params).fetchall()
                    self.send_json(200, {"images": [image_to_dict(r) for r in rows]})
                    return

                if path.startswith("/api/receipts/"):
                    rid = path[len("/api/receipts/"):].strip("/")
                    if not rid or "/" in rid:
                        raise ApiError(404, "not_found", "未知路径")
                    self.send_json(200, build_receipt_detail(conn, rid))
                    return

                # ---- 土样送样子系统查询 ----
                if path == "/api/sample-intakes":
                    pid = qs.get("profile_id", [None])[0]
                    if pid:
                        rows = conn.execute(
                            "SELECT * FROM box_intakes WHERE profile_id=? "
                            "ORDER BY created_at, receipt_id", (pid,)).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM box_intakes ORDER BY created_at, receipt_id").fetchall()
                    self.send_json(200, {"intakes": [{
                        "receipt_id": r["receipt_id"], "profile_id": r["profile_id"],
                        "box_id": r["box_id"], "net_weight_mg": r["net_weight_mg"],
                        "min_reserve_mg": r["min_reserve_mg"], "note": r["note"],
                        "created_at": r["created_at"],
                    } for r in rows]})
                    return

                if path == "/api/sample-operations":
                    pid = qs.get("profile_id", [None])[0]
                    if pid:
                        op_rows = conn.execute(
                            "SELECT * FROM sample_operations WHERE profile_id=? "
                            "ORDER BY op_seq", (pid,)).fetchall()
                    else:
                        op_rows = conn.execute(
                            "SELECT * FROM sample_operations ORDER BY profile_id, op_seq").fetchall()
                    ops_out = []
                    for orow in op_rows:
                        ops_out.append(operation_to_dict(conn, orow))
                    self.send_json(200, {"operations": ops_out})
                    return

                if path == "/api/boxes":
                    pid = qs.get("profile_id", [None])[0]
                    status_filter = qs.get("status", [None])[0]
                    if status_filter is not None and status_filter not in (
                            BOX_ACTIVE, BOX_LOCKED, BOX_HANDED, BOX_RETIRED):
                        raise ApiError(400, "invalid_status",
                                       "status 过滤值必须是 active/locked/handed/retired")
                    sql = "SELECT * FROM sample_boxes"
                    clauses, params = [], []
                    if pid:
                        clauses.append("profile_id=?")
                        params.append(pid)
                    if status_filter:
                        clauses.append("status=?")
                        params.append(status_filter)
                    if clauses:
                        sql += " WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY created_at, box_id"
                    rows = conn.execute(sql, params).fetchall()
                    self.send_json(200, {"boxes": [box_to_dict(r) for r in rows]})
                    return

                if path.startswith("/api/boxes/"):
                    bid = path[len("/api/boxes/"):].strip("/")
                    if not bid or "/" in bid:
                        raise ApiError(404, "not_found", "未知路径")
                    row = get_box_row(conn, bid)
                    if row is None:
                        raise ApiError(404, "box_not_found", f"盒 {bid} 不存在")
                    self.send_json(200, {"box": box_to_dict(row)})
                    return

                if path == "/api/test-orders":
                    pid = qs.get("profile_id", [None])[0]
                    status_filter = qs.get("status", [None])[0]
                    if status_filter is not None and status_filter not in (
                            ORDER_PENDING, ORDER_HANDED, ORDER_WITHDRAWN):
                        raise ApiError(400, "invalid_status",
                                       "status 过滤值必须是 pending/handed/withdrawn")
                    sql = "SELECT * FROM test_orders"
                    clauses, params = [], []
                    if pid:
                        clauses.append("profile_id=?")
                        params.append(pid)
                    if status_filter:
                        clauses.append("status=?")
                        params.append(status_filter)
                    if clauses:
                        sql += " WHERE " + " AND ".join(clauses)
                    sql += " ORDER BY created_at DESC, order_id"
                    rows = conn.execute(sql, params).fetchall()
                    self.send_json(200, {"orders": [order_to_dict(conn, r) for r in rows]})
                    return

                if path.startswith("/api/test-orders/"):
                    rest = path[len("/api/test-orders/"):].strip("/")
                    segs = rest.split("/")
                    if len(segs) == 1 and segs[0]:
                        row = get_order_row(conn, segs[0])
                        if row is None:
                            raise ApiError(404, "order_not_found",
                                           f"检测单 {segs[0]} 不存在")
                        self.send_json(200, {"order": order_to_dict(conn, row)})
                        return
                    raise ApiError(404, "not_found", f"路径 {path} 不存在")

                if path.startswith("/api/images/") and path.endswith("/verify") is False \
                        and path.endswith("/condemn") is False:
                    rest = path[len("/api/images/"):].strip("/")
                    if rest and "/" not in rest:
                        row = get_image_row(conn, rest)
                        if row is None:
                            raise ApiError(404, "image_not_found", f"影像 {rest} 不存在")
                        self.send_json(200, {"image": image_to_dict(row)})
                        return

                if path.startswith("/api/profiles/"):
                    rest = path[len("/api/profiles/"):]
                    parts = [p for p in rest.split("/") if p != ""]
                    if len(parts) == 1:
                        pid = parts[0]
                        row = get_profile_row(conn, pid)
                        if row is None:
                            raise ApiError(404, "profile_not_found", f"剖面 {pid} 不存在")
                        self.send_json(200, {"profile": profile_to_dict(row)})
                        return
                    if len(parts) == 2 and parts[1] == "query":
                        qrect = parse_rect_from_query(qs)
                        self.send_json(200, build_query(conn, parts[0], qrect))
                        return
                    if len(parts) == 2 and parts[1] == "sample-reserves":
                        self.send_json(200, build_sample_reserves_response(conn, parts[0]))
                        return
                    if len(parts) == 2 and parts[1] == "images":
                        status_filter = qs.get("status", [None])[0]
                        if status_filter is not None and status_filter not in (
                                IMAGE_STATUS_REGISTERED, IMAGE_STATUS_VERIFIED, IMAGE_STATUS_CONDEMNED):
                            raise ApiError(400, "invalid_status",
                                           "status 过滤值必须是 registered/verified/condemned")
                        if status_filter:
                            rows = conn.execute(
                                "SELECT * FROM images WHERE profile_id=? AND status=? "
                                "ORDER BY created_at, image_id",
                                (parts[0], status_filter)).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT * FROM images WHERE profile_id=? "
                                "ORDER BY created_at, image_id", (parts[0],)).fetchall()
                        self.send_json(200, {"images": [image_to_dict(r) for r in rows]})
                        return

                raise ApiError(404, "not_found", f"路径 {path} 不存在")
            finally:
                conn.close()
        except ApiError as e:
            self.send_json(e.status, e.envelope())
        except Exception:
            traceback.print_exc()
            self.send_json(500, {"error": {"code": "internal_error",
                                            "message": "服务内部错误，详见服务端日志"}})

    # -- POST ---------------------------------------------------------------

    def do_POST(self):  # noqa: N802
        try:
            body = self.read_json_body()
            parsed = urlparse(self.path)
            path = unquote(parsed.path)

            if path == "/api/profiles":
                self.dispatch_write(action_create_profile, body)
                return
            if path == "/api/images":
                self.dispatch_write(action_register_image, body)
                return
            if path == "/api/extractions":
                self.dispatch_write(action_create_extraction, body)
                return

            # ---- 土样送样子系统写接口 ----
            if path == "/api/sample-intakes":
                self.dispatch_write(action_register_intake, body)
                return
            if path == "/api/sample-operations":
                self.dispatch_write(action_register_operation, body)
                return
            if path == "/api/test-orders":
                self.dispatch_write(action_lock_test_order, body)
                return

            order_prefix = "/api/test-orders/"
            if path.startswith(order_prefix):
                rest = path[len(order_prefix):].strip("/")
                segs = rest.split("/")
                if len(segs) == 2 and segs[1] in ("withdraw", "handover", "confirm"):
                    order_id = segs[0]
                    if segs[1] == "withdraw":
                        self.dispatch_write(
                            lambda c, b: action_withdraw_order(c, order_id, b), body)
                    else:
                        self.dispatch_write(
                            lambda c, b: action_handover_order(c, order_id, b), body)
                    return

            # /api/images/<id>/verify | /condemn
            prefix = "/api/images/"
            if path.startswith(prefix):
                rest = path[len(prefix):].strip("/")
                segs = rest.split("/")
                if len(segs) == 2 and segs[1] == "verify":
                    image_id = segs[0]
                    self.dispatch_write(lambda conn, b: action_verify_image(conn, image_id, b), body)
                    return
                if len(segs) == 2 and segs[1] == "condemn":
                    image_id = segs[0]
                    self.dispatch_write(lambda conn, b: action_condemn_image(conn, image_id, b), body)
                    return

            self.send_json(404, {"error": {"code": "not_found", "message": f"路径 {path} 不存在"}})
        except ApiError as e:
            self.send_json(e.status, e.envelope())
        except Exception:
            traceback.print_exc()
            try:
                self.send_json(500, {"error": {"code": "internal_error",
                                                "message": "服务内部错误，详见服务端日志"}})
            except Exception:
                pass

    # 其它方法统一 405
    def do_PUT(self):
        self.send_json(405, {"error": {"code": "method_not_allowed",
                                       "message": "仅支持 GET 与 POST"}})

    def do_DELETE(self):
        self.send_json(405, {"error": {"code": "method_not_allowed",
                                       "message": "仅支持 GET 与 POST；记录不可删除"}})


def build_server(db_path: str, host: str = "127.0.0.1", port: int = 0,
                 quiet: bool = False, port_file: str = None) -> ThreadingHTTPServer:
    init_db(db_path)
    httpd = ThreadingHTTPServer((host, port), ArchaeoHandler)
    httpd.db_path = os.path.abspath(db_path)  # type: ignore[attr-defined]
    httpd.quiet = quiet                    # type: ignore[attr-defined]
    if port_file:
        with open(port_file, "w", encoding="utf-8") as f:
            f.write(str(httpd.server_address[1]))
    return httpd


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="考古剖面剥取证据 HTTP 服务（Python 标准库 + SQLite）")
    ap.add_argument("--db", default=os.environ.get("ARCHAEO_DB", "archaeo_service.db"),
                    help="SQLite 数据库路径（默认 ./archaeo_service.db 或环境变量 ARCHAEO_DB）")
    ap.add_argument("--host", default=os.environ.get("ARCHAEO_HOST", "127.0.0.1"),
                    help="监听地址，默认仅本机 127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ARCHAEO_PORT", "8765")),
                    help="监听端口，默认 8765；传 0 由系统分配")
    ap.add_argument("--port-file", default=None, help="启动后把实际端口写入该文件（测试用）")
    ap.add_argument("--quiet", action="store_true", help="静默访问日志")
    args = ap.parse_args(argv)

    httpd = build_server(args.db, args.host, args.port, args.quiet, args.port_file)
    actual_port = httpd.server_address[1]
    print(f"[{SERVICE_NAME}] listening on http://{args.host}:{actual_port} "
          f"db={os.path.abspath(args.db)}", flush=True)
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\nshutting down ...", flush=True)
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
