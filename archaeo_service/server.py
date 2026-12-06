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
SERVICE_VERSION = "1.3.0"

# 土样称重为正整数毫克；SQLite INTEGER 有符号 64 位上限，显式校验以避免绑定溢出。
MAX_WEIGHT_MG = 2 ** 63 - 1
MAX_ID_LEN = 96

# 保护性回填：体积单位为立方毫米(mm³)，厚度单位为整数毫米(mm)。
# 持久化体积/余额均落 SQLite INTEGER，按 64 位有符号上限显式校验；
# 几何与体积计算本身全部使用 Python 任意精度整数并按压缩板层成块处理，
# 绝不逐毫米格或逐体积单位展开。
MAX_VOLUME_MM3 = 2 ** 63 - 1
MAX_THICKNESS_MM = 10 ** 12

# 回填材料用途：隔离料（紧贴原剥取面的完整隔离层）/ 填料（铺在隔离层之上）。
BF_PURPOSE_ISOLATION = "isolation"
BF_PURPOSE_FILL = "fill"
BF_PURPOSE_CN = {
    BF_PURPOSE_ISOLATION: "隔离料",
    BF_PURPOSE_FILL: "填料",
}
BF_PURPOSE_FROM_INPUT = {
    "ISOLATION": BF_PURPOSE_ISOLATION,
    "ISOLATOR": BF_PURPOSE_ISOLATION,
    "SEPARATOR": BF_PURPOSE_ISOLATION,
    "SEPARATION": BF_PURPOSE_ISOLATION,
    "BARRIER": BF_PURPOSE_ISOLATION,
    "隔离料": BF_PURPOSE_ISOLATION,
    "隔离层材料": BF_PURPOSE_ISOLATION,
    "隔离": BF_PURPOSE_ISOLATION,
    "隔层料": BF_PURPOSE_ISOLATION,
    "FILL": BF_PURPOSE_FILL,
    "FILLER": BF_PURPOSE_FILL,
    "BACKFILL": BF_PURPOSE_FILL,
    "BACKFILL_MATERIAL": BF_PURPOSE_FILL,
    "填料": BF_PURPOSE_FILL,
    "填充料": BF_PURPOSE_FILL,
    "填土": BF_PURPOSE_FILL,
    "回填料": BF_PURPOSE_FILL,
}

# 回填作业种类与材料去向。
BF_KIND_PLACE = "place"        # 铺填
BF_KIND_UNCOVER = "uncover"    # 揭开
BF_KIND_CN = {BF_KIND_PLACE: "铺填", BF_KIND_UNCOVER: "揭开"}

BF_DISP_PLACED = "placed"                       # 铺填扣减（现场留存）
BF_DISP_RETURNED = "returned_reusable"           # 揭出可复用 -> 记回原批次可用量
BF_DISP_SCRAPPED = "scrapped"                    # 揭出不可复用 -> 报废

# 年代编目：整数日历年允许的绝对范围（远超考古/地质年代尺度；区间运算本身不逐年份枚举）。
YEAR_LIMIT = 10 ** 12

# 取样年代结果状态：measured=有有效闭区间测量；none=没有可用年代（不约束年份）。
DATE_SAMPLE_MEASURED = "measured"
DATE_SAMPLE_NONE = "none"
CATALOG_ISSUED = "issued"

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

-- ===========================================================================
-- 剖面年代编目（v1.2 新增）：实验室取样与年代结果 -> 档案员签发不可变年代目录
-- ===========================================================================

-- 实验室对「已确认交接(handed)」盒登记的一次取样：取样编号全局唯一；
-- used_mg 为实际使用的正整数毫克；同盒各次取样互不重叠，累计不得超过盒重
-- （事务内强校验）。取样身份/盒/质量登记后不变；年代结果通过版本表更正。
CREATE TABLE IF NOT EXISTS date_samples (
    sample_id        TEXT PRIMARY KEY,
    profile_id       TEXT NOT NULL REFERENCES profiles(profile_id),
    box_id           TEXT NOT NULL REFERENCES sample_boxes(box_id),
    used_mg          INTEGER NOT NULL CHECK (used_mg > 0),
    date_status      TEXT NOT NULL DEFAULT 'none'
                     CHECK (date_status IN ('measured','none')),
    current_version  INTEGER NOT NULL DEFAULT 1 CHECK (current_version >= 1),
    note             TEXT,
    req_id           TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_date_samples_profile ON date_samples(profile_id);
CREATE INDEX IF NOT EXISTS idx_date_samples_box ON date_samples(box_id);

-- 取样年代结果的追加式版本：首次登记为 version=1；每次更正/撤销追加新版本，
-- 旧版本永久保留（目录快照与取样详情可追查当时采用的实验室依据）。
CREATE TABLE IF NOT EXISTS date_sample_versions (
    sample_id    TEXT NOT NULL REFERENCES date_samples(sample_id),
    version      INTEGER NOT NULL CHECK (version >= 1),
    date_status  TEXT NOT NULL CHECK (date_status IN ('measured','none')),
    note         TEXT,
    req_id       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    PRIMARY KEY (sample_id, version)
);

-- 某版本年代结果的若干闭区间（整数日历年，闭区间；可有多段、段间空档保留）。
CREATE TABLE IF NOT EXISTS date_sample_intervals (
    sample_id  TEXT NOT NULL,
    version    INTEGER NOT NULL,
    seq        INTEGER NOT NULL,
    year_lo    INTEGER NOT NULL,
    year_hi    INTEGER NOT NULL,
    PRIMARY KEY (sample_id, version, seq),
    FOREIGN KEY (sample_id, version)
        REFERENCES date_sample_versions(sample_id, version),
    CHECK (year_lo <= year_hi)
);
CREATE INDEX IF NOT EXISTS idx_date_sample_intervals_sample
    ON date_sample_intervals(sample_id, version);

-- 档案员签发的年代目录：整份目录文档（含研究条件、每张回执可能年份区间、
-- 当时采用的取样与年代结果快照、完整解释见证）原样存入 document_json，
-- 之后更正实验室记录绝不改写已签发目录。
CREATE TABLE IF NOT EXISTS date_catalogs (
    catalog_id       TEXT PRIMARY KEY,
    profile_id       TEXT NOT NULL REFERENCES profiles(profile_id),
    req_id           TEXT NOT NULL,
    study_lo         INTEGER NOT NULL,
    study_hi         INTEGER NOT NULL,
    conditions_json  TEXT NOT NULL,
    document_json    TEXT NOT NULL,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_date_catalogs_profile
    ON date_catalogs(profile_id, created_at);

-- ===========================================================================
-- 保护性回填子系统（v1.3 新增）：料库批次 -> 铺填/揭开作业 -> 层状现场状态
-- ===========================================================================

-- 料库按唯一批号登记；所有剖面共用同一料库（批次不绑定 profile）。
-- 每个批次的守恒恒等式：initial_volume_mm3 =
--   available_volume_mm3 + on_site_volume_mm3 + scrapped_volume_mm3。
-- 铺填：available -= V, on_site += V；
-- 揭开可复用：on_site -= V, available += V（记回原批次）；
-- 揭开不可复用：on_site -= V, scrapped += V。
CREATE TABLE IF NOT EXISTS backfill_batches (
    batch_id              TEXT PRIMARY KEY,
    purpose               TEXT NOT NULL
                          CHECK (purpose IN ('isolation','fill')),
    initial_volume_mm3   INTEGER NOT NULL CHECK (initial_volume_mm3 > 0),
    reusable              INTEGER NOT NULL CHECK (reusable IN (0,1)),
    available_volume_mm3  INTEGER NOT NULL CHECK (available_volume_mm3 >= 0),
    on_site_volume_mm3    INTEGER NOT NULL CHECK (on_site_volume_mm3 >= 0),
    scrapped_volume_mm3   INTEGER NOT NULL CHECK (scrapped_volume_mm3 >= 0),
    note                  TEXT,
    req_id                TEXT NOT NULL,
    created_at            TEXT NOT NULL
);

-- 一笔回填作业：place=铺填（指定批次+正厚度），uncover=揭开（指定统一保留总厚度）。
-- 矩形为剖面半开整数毫米坐标，整块必须落在该剖面已剥取区域（可跨多张回执）。
-- document_json 为受理当时的完整不可变明细快照（分区层厚/批次、退库报废明细）。
CREATE TABLE IF NOT EXISTS backfill_ops (
    op_id                 TEXT PRIMARY KEY,
    profile_id            TEXT NOT NULL REFERENCES profiles(profile_id),
    op_seq                INTEGER NOT NULL,
    kind                  TEXT NOT NULL CHECK (kind IN ('place','uncover')),
    batch_id              TEXT REFERENCES backfill_batches(batch_id),
    x0 INTEGER NOT NULL, y0 INTEGER NOT NULL, x1 INTEGER NOT NULL, y1 INTEGER NOT NULL,
    thickness_mm          INTEGER CHECK (thickness_mm IS NULL OR thickness_mm > 0),
    retain_thickness_mm  INTEGER CHECK (retain_thickness_mm IS NULL OR retain_thickness_mm >= 0),
    total_volume_mm3      INTEGER NOT NULL CHECK (total_volume_mm3 > 0),
    crossed_receipts_json TEXT NOT NULL,
    document_json         TEXT NOT NULL,
    note                  TEXT,
    req_id                TEXT NOT NULL,
    created_at            TEXT NOT NULL,
    UNIQUE (profile_id, op_seq),
    CHECK (x0 < x1 AND y0 < y1),
    CHECK (
        (kind = 'place' AND batch_id IS NOT NULL
             AND thickness_mm IS NOT NULL AND retain_thickness_mm IS NULL)
        OR
        (kind = 'uncover' AND batch_id IS NULL
             AND thickness_mm IS NULL AND retain_thickness_mm IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS idx_backfill_ops_profile_seq
    ON backfill_ops(profile_id, op_seq);
CREATE INDEX IF NOT EXISTS idx_backfill_ops_created ON backfill_ops(created_at);

-- 作业的逐原批次体积明细：铺填一行 placed；揭开按实际揭出体积每批次一行，
--  disposition 为 returned_reusable（退回原批次可用）或 scrapped（报废）。
CREATE TABLE IF NOT EXISTS backfill_op_lines (
    line_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id       TEXT NOT NULL REFERENCES backfill_ops(op_id),
    seq         INTEGER NOT NULL,
    batch_id    TEXT NOT NULL REFERENCES backfill_batches(batch_id),
    purpose     TEXT NOT NULL CHECK (purpose IN ('isolation','fill')),
    volume_mm3  INTEGER NOT NULL CHECK (volume_mm3 > 0),
    disposition TEXT NOT NULL
                CHECK (disposition IN ('placed','returned_reusable','scrapped')),
    UNIQUE (op_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_backfill_lines_batch ON backfill_op_lines(batch_id);

-- 料库余额变动台账（每作业每批次一行带符号增量），与余额列在同一事务内更新。
CREATE TABLE IF NOT EXISTS backfill_ledger (
    ledger_id            INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id                TEXT NOT NULL REFERENCES backfill_ops(op_id),
    batch_id             TEXT NOT NULL REFERENCES backfill_batches(batch_id),
    delta_available_mm3  INTEGER NOT NULL,
    delta_on_site_mm3    INTEGER NOT NULL,
    delta_scrapped_mm3   INTEGER NOT NULL,
    created_at           TEXT NOT NULL,
    UNIQUE (op_id, batch_id)
);
CREATE INDEX IF NOT EXISTS idx_backfill_ledger_batch
    ON backfill_ledger(batch_id, ledger_id);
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
# 剖面年代编目（v1.2）：实验室取样/年代结果 + 档案员年代目录签发
# ---------------------------------------------------------------------------
#
# 业务模型（见任务说明）
# --------------------
# * 实验室只能对「已确认交接(handed)」的盒登记取样：sample_id 唯一、used_mg 为
#   正整数毫克；同盒各次取样是互不重叠的同源 aliquots，累计质量不得超过盒重
#   （登记事务内强校验）。取样的盒/质量登记后不变；年代结果可多次更正或撤销
#   （追加版本，不释放材料、不改变「每次取样必来自某一张回执」的事实）。
# * 一次取样已确认来自该剖面某张剥取回执，但具体回执未知。有效年代测量给出
#   若干整数日历年闭区间（允许多段、段间空档），约束其来源回执的年份；
#   标为 none 的取样无年代约束，但仍占用材料、仍须有同源来源。
# * 档案员签发目录时给出：本次研究年份范围（全局闭区间）、个别回执更窄界限、
#   若干「A 严格早于 B」的先后约束。目录对每张回执输出「在至少一份完整解释中
#   可取」的全部年份，连续年份合并为闭区间、空档保留。
# * 完整解释 = 每张回执一个年份 + 一套满足历次混合/分装按来源守恒、每盒各来源
#   质量之和等于盒重的整数毫克来源分配，使全部取样都能从对应盒取得足量且互不
#   重叠的同源材料，且现行测量与档案员限制同时满足。
#
# 算法（不逐毫克、不逐年份枚举）
# -----------------------------
# 材料侧：对给定「取样→回执」绑定，每个回执 R 单独建整数流网络（复用与留样
# 保证相同的 DAG 拓扑），并把取样需求作为终端盒边 B→t 的下界 D_(B,R)；
# 用带下界变换的 Dinic 最大流（容量成块推进，与毫克数值大小无关）判定。
# 随机穷举 oracle（test_dating.py）验证：逐回执下界流全部可行 ⇔ 存在满足
# 全部盒重等式的联合整数来源分配（运输补全定理，与土样流内核同一论证）。
# 年份侧：每个回执的候选域是若干闭区间之并（研究范围 ∩ 个别界限 ∩ 绑定到该
# 回执的全部测量区间并的交）；先后约束是 DAG 上的严格不等式 y_u<y_v。
# 对「每个变量选一个区间分量」的每种分量组合，用拓扑序前向最长链下界
# L_v=max(lo_v, L_pred+1) 与逆拓扑后向上界 U_v=min(hi_v, U_succ-1) 做
# 两趟差分边界 DP，[L_v,U_v] 即该分量组合下 v 的精确投影；所有分量组合取并
# 即得精确区间并投影（端点只来自输入端点与不超过回执数的链长偏移）。
# 顶层：按 MRV 顺序对取样绑定做记忆化 DFS；状态键为 (深度, 累计需求签名,
# 各回执当前年份域签名)，材料判定与年份投影均按签名缓存；对所有可行绑定世界
# 的投影取并，得到每张回执的全部可能年份。另跑一次首解 DFS 取一份具体完整
# 解释（绑定 + 年份 + 材料流凭证）写入目录快照供追查。
# 结构离散选择（取样→回执、区间分量）的数量只与回执/取样/区间条数有关，
# 与年份跨度、毫克量级无关；测试含 10^12 mg 与 10^9 年跨度用例。

_YEAR_LO_KEYS = ("lo", "year_lo", "year_min", "min_year", "start",
                 "year_start", "year_from", "from_year", "min")
_YEAR_HI_KEYS = ("hi", "year_hi", "year_max", "max_year", "end",
                 "year_end", "year_to", "to_year", "max")
_YEAR_RANGE_FIELDS = (
    "study_year_range", "study_range", "year_range", "study_years",
    "range", "years",
)
_RECEIPT_LIMIT_FIELDS = (
    "receipt_year_limits", "receipt_limits", "year_limits",
    "per_receipt_year_limits", "receipt_bounds",
)
_ORDERING_FIELDS = (
    "ordering", "strict_ordering", "order_constraints", "precedence",
    "must_precede", "year_ordering", "before_after",
)
_EARLIER_KEYS = ("earlier_receipt_id", "earlier", "before", "prior",
                 "from_receipt_id", "from", "a", "earlier_id")
_LATER_KEYS = ("later_receipt_id", "later", "after", "following",
               "to_receipt_id", "to", "b", "later_id")
_DATE_RESULT_STATUSES = {
    "measured": DATE_SAMPLE_MEASURED, "dated": DATE_SAMPLE_MEASURED,
    "has_date": DATE_SAMPLE_MEASURED, "measurement": DATE_SAMPLE_MEASURED,
    "有": DATE_SAMPLE_MEASURED, "有年代": DATE_SAMPLE_MEASURED,
    "测量": DATE_SAMPLE_MEASURED, "已测": DATE_SAMPLE_MEASURED,
    "none": DATE_SAMPLE_NONE, "undated": DATE_SAMPLE_NONE,
    "no_date": DATE_SAMPLE_NONE, "no_age": DATE_SAMPLE_NONE,
    "无": DATE_SAMPLE_NONE, "没有可用年代": DATE_SAMPLE_NONE,
    "无年代": DATE_SAMPLE_NONE, "未测": DATE_SAMPLE_NONE,
}
_MISSING = object()


def parse_year_int(v, field: str) -> int:
    """解析整数日历年；显式拒绝布尔、浮点、字符串与超范围值。"""
    if isinstance(v, bool) or not isinstance(v, int):
        raise ApiError(400, "invalid_year",
                       f"字段 {field} 必须是整数日历年（收到 {v!r}）")
    if abs(v) > YEAR_LIMIT:
        raise ApiError(400, "year_out_of_range",
                       f"字段 {field}={v} 超出允许范围 ±{YEAR_LIMIT}")
    return v


def _year_pair(raw, field: str) -> tuple:
    """把 [lo,hi] 或 {lo/start/... , hi/end/...} 解析为 (lo,hi)。"""
    if isinstance(raw, (list, tuple)):
        if len(raw) != 2:
            raise ApiError(400, "invalid_year_interval",
                           f"字段 {field} 必须是 [起年, 止年] 两个整数（收到 {raw!r}）")
        lo, hi = parse_year_int(raw[0], f"{field}[0]"), parse_year_int(raw[1], f"{field}[1]")
    elif isinstance(raw, dict):
        lo_v = next((raw[k] for k in _YEAR_LO_KEYS if k in raw), _MISSING)
        hi_v = next((raw[k] for k in _YEAR_HI_KEYS if k in raw), _MISSING)
        if lo_v is _MISSING or hi_v is _MISSING:
            raise ApiError(400, "invalid_year_interval",
                           f"字段 {field} 的区间对象必须同时给出起年与止年"
                           f"（支持 {_YEAR_LO_KEYS[0]}/{_YEAR_HI_KEYS[0]} 等键）")
        lo, hi = parse_year_int(lo_v, f"{field}.lo"), parse_year_int(hi_v, f"{field}.hi")
    else:
        raise ApiError(400, "invalid_year_interval",
                       f"字段 {field} 必须是 [起年, 止年] 数组或区间对象（收到 {raw!r}）")
    if lo > hi:
        raise ApiError(400, "invalid_year_interval",
                       f"字段 {field} 的起年 {lo} 不得晚于止年 {hi}")
    return lo, hi


def merge_year_intervals(ivs) -> list:
    """合并整数闭区间；重叠或首尾相邻（[a,b] 与 [b+1,c]）的段合并，空档保留。"""
    cleaned = []
    for iv in ivs:
        a, b = iv
        if a <= b:
            cleaned.append((int(a), int(b)))
    cleaned.sort()
    out = []
    for a, b in cleaned:
        if out and a <= out[-1][1] + 1:
            if b > out[-1][1]:
                out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def intersect_year_unions(u1: list, u2: list) -> list:
    """两个闭区间并的交（结果仍为合并后的区间并）。"""
    out = []
    i = j = 0
    while i < len(u1) and j < len(u2):
        a = max(u1[i][0], u2[j][0])
        b = min(u1[i][1], u2[j][1])
        if a <= b:
            out.append((a, b))
        if u1[i][1] < u2[j][1]:
            i += 1
        else:
            j += 1
    return merge_year_intervals(out)


def union_year_unions(us) -> list:
    return merge_year_intervals([iv for u in us for iv in u])


def parse_year_intervals(raw, field: str) -> list:
    """解析若干闭区间（非空数组），返回规范化合并后的区间并。"""
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "invalid_year_intervals",
                       f"字段 {field} 必须是非空区间数组，如 [[1900,1950],[1960,1980]]")
    ivs = [_year_pair(item, f"{field}[{i}]") for i, item in enumerate(raw)]
    return merge_year_intervals(ivs)


def parse_id_field(value, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ApiError(400, "invalid_field", f"字段 {field} 必须是非空字符串编号")
    vid = value.strip()
    if len(vid) > MAX_ID_LEN or any(ord(ch) < 32 for ch in vid) or "/" in vid:
        raise ApiError(400, "invalid_field",
                       f"字段 {field} 编号长度需 1..{MAX_ID_LEN} 且不含 '/' 或控制字符")
    return vid


def _first_present(body: dict, names) -> tuple:
    for k in names:
        if k in body and body[k] is not None:
            return k, body[k]
    return None, _MISSING


def parse_study_range(body: dict) -> tuple:
    """档案员本次研究的年份范围（全局闭区间，必填）。"""
    _k, raw = _first_present(body, _YEAR_RANGE_FIELDS)
    if raw is not _MISSING:
        return _year_pair(raw, "study_year_range")
    # 兼容顶层 study_year_min/study_year_max 之类的散列写法
    lo_v = body.get("study_year_min", body.get("study_year_start", body.get("year_min")))
    hi_v = body.get("study_year_max", body.get("study_year_end", body.get("year_max")))
    if lo_v is not None and hi_v is not None:
        return parse_year_int(lo_v, "study_year_min"), parse_year_int(hi_v, "study_year_max")
    raise ApiError(400, "missing_study_year_range",
                   "签发年代目录必须提供本次研究的年份范围 study_year_range: [起年, 止年]")


def parse_receipt_limits(body: dict) -> dict:
    """个别回执的更窄年份界限：{receipt_id: (lo,hi)}；缺省为空。"""
    _k, raw = _first_present(body, _RECEIPT_LIMIT_FIELDS)
    if raw is _MISSING:
        return {}
    limits = {}
    if isinstance(raw, dict):
        for rid, spec in raw.items():
            rid = parse_id_field(rid, "receipt_limits 的键")
            if isinstance(spec, dict) and ("year_range" in spec or "range" in spec):
                spec = spec.get("year_range", spec.get("range"))
            limits[rid] = _year_pair(spec, f"receipt_limits[{rid}]")
    elif isinstance(raw, list):
        for i, item in enumerate(raw):
            if not isinstance(item, dict):
                raise ApiError(400, "invalid_receipt_limits",
                               f"receipt_limits[{i}] 必须是 {{receipt_id, year_range}} 对象")
            rid = parse_id_field(item.get("receipt_id"), f"receipt_limits[{i}].receipt_id")
            spec = item.get("year_range", item.get("range"))
            if spec is None:
                spec = {k: item[k] for k in _YEAR_LO_KEYS + _YEAR_HI_KEYS if k in item}
            limits[rid] = _year_pair(spec, f"receipt_limits[{i}]")
    else:
        raise ApiError(400, "invalid_receipt_limits",
                       "receipt_limits 必须是数组（每项含 receipt_id 与年份区间）或 "
                       "{receipt_id: [lo,hi]} 对象")
    return limits


def parse_ordering(body: dict) -> list:
    """档案员登记的严格先后约束，返回 [(earlier_rid, later_rid), ...]（去重保序）。"""
    _k, raw = _first_present(body, _ORDERING_FIELDS)
    if raw is _MISSING:
        return []
    if not isinstance(raw, list):
        raise ApiError(400, "invalid_ordering", "ordering 必须是约束数组，每项为 [早回执, 晚回执] 或对象")
    pairs = []
    seen = set()
    for i, item in enumerate(raw):
        if isinstance(item, (list, tuple)):
            if len(item) != 2:
                raise ApiError(400, "invalid_ordering",
                               f"ordering[{i}] 必须是 [earlier_receipt_id, later_receipt_id]")
            a, b = parse_id_field(item[0], f"ordering[{i}][0]"), parse_id_field(item[1], f"ordering[{i}][1]")
        elif isinstance(item, dict):
            a_v = next((item[k] for k in _EARLIER_KEYS if k in item), _MISSING)
            b_v = next((item[k] for k in _LATER_KEYS if k in item), _MISSING)
            if a_v is _MISSING or b_v is _MISSING:
                raise ApiError(400, "invalid_ordering",
                               f"ordering[{i}] 必须给出较早与较晚回执编号"
                               f"（如 {{\"earlier_receipt_id\":...,\"later_receipt_id\":...}}）")
            a = parse_id_field(a_v, f"ordering[{i}].earlier")
            b = parse_id_field(b_v, f"ordering[{i}].later")
        else:
            raise ApiError(400, "invalid_ordering", f"ordering[{i}] 必须是数组或对象")
        key = (a, b)
        if key not in seen:
            seen.add(key)
            pairs.append(key)
    return pairs


def parse_date_result(body: dict, *, require_explicit: bool) -> tuple:
    """解析取样的年代结果登记/更正。

    返回 (date_status, intervals)；measured 时 intervals 为非空合并区间并，
    none 时 intervals=[]。require_explicit=True 用于更正接口：必须明确给出
    新区间或显式撤销为没有可用年代。
    """
    # 嵌套 date_result 对象（{"status":..., "intervals":[...]}）
    nested = body.get("date_result")
    nested_raw = _MISSING
    nested_status = _MISSING
    if isinstance(nested, dict):
        nested_raw = nested.get("year_intervals", nested.get("intervals", _MISSING))
        nested_status = nested.get("date_status", nested.get("status", _MISSING))

    raw = body.get("year_intervals", body.get("intervals", _MISSING))
    if raw is _MISSING and nested_raw is not _MISSING:
        raw = nested_raw

    if raw is not _MISSING:
        if raw is None:
            return DATE_SAMPLE_NONE, []
        if isinstance(raw, list):
            if len(raw) == 0:
                return DATE_SAMPLE_NONE, []  # 空区间数组 = 撤销年代结果
            return DATE_SAMPLE_MEASURED, parse_year_intervals(raw, "year_intervals")
        raise ApiError(400, "invalid_year_intervals",
                       "year_intervals 必须是区间数组（或 null/[] 表示没有可用年代）")

    status_v = body.get("date_status", _MISSING)
    if status_v is _MISSING and nested_status is not _MISSING:
        status_v = nested_status
    if status_v is not _MISSING:
        if not isinstance(status_v, str):
            raise ApiError(400, "invalid_date_status",
                           "date_status 必须是 measured 或 none（也接受中文/别名）")
        key = status_v.strip().lower()
        mapped = _DATE_RESULT_STATUSES.get(key) or _DATE_RESULT_STATUSES.get(status_v.strip())
        if mapped is DATE_SAMPLE_NONE:
            return DATE_SAMPLE_NONE, []
        if mapped is DATE_SAMPLE_MEASURED:
            raise ApiError(400, "invalid_date_result",
                           "date_status=measured 时必须同时提供非空 year_intervals 闭区间数组")
        raise ApiError(400, "invalid_date_status",
                       f"无法识别 date_status={status_v!r}；请使用 measured（附 year_intervals）或 none")

    if require_explicit:
        raise ApiError(400, "missing_date_result",
                       "更正年代结果必须提供 year_intervals（新的若干闭区间）"
                       "或 date_status=\"none\"（标为没有可用年代）")
    return DATE_SAMPLE_NONE, []


# ---------------------------------------------------------------------------
# 材料侧：取样需求作为终端盒下界的逐回执整数流可行性（Dinic 成块增广）
# ---------------------------------------------------------------------------

class IntegerMaxFlow:
    """稀疏图整数最大流（Dinic）；边容量为大整数，按瓶颈成块推送，不逐单位。"""

    def __init__(self, n: int):
        self.n = n
        self.graph = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int):
        # 边表示为 [to, cap, rev_index]
        self.graph[u].append([v, cap, len(self.graph[v])])
        self.graph[v].append([u, 0, len(self.graph[u]) - 1])

    def max_flow(self, s: int, t: int) -> int:
        from collections import deque
        flow = 0
        INF = 10 ** 100
        while True:
            level = [-1] * self.n
            level[s] = 0
            queue = deque([s])
            while queue:
                u = queue.popleft()
                for v, cap, _rev in self.graph[u]:
                    if cap > 0 and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[t] < 0:
                return flow
            it = [0] * self.n

            def dfs(u: int, push: int) -> int:
                if u == t:
                    return push
                while it[u] < len(self.graph[u]):
                    e = self.graph[u][it[u]]
                    v, cap, _rev = e
                    if cap > 0 and level[v] == level[u] + 1:
                        sent = dfs(v, min(push, cap))
                        if sent:
                            e[1] -= sent
                            self.graph[v][e[2]][1] += sent
                            return sent
                    it[u] += 1
                return 0

            while True:
                sent = dfs(s, INF)
                if not sent:
                    break
                flow += sent


def material_demands_verdict(intakes: list, box_weights: dict, operations: list,
                             demands: dict) -> tuple:
    """
    对给定「取样→回执」绑定产生的需求 D={(box_id, receipt_id): 毫克数}，
    逐回执判定带终端下界的整数来源流是否可行。

    intakes: [{"receipt_id","intake_box_id","weight_mg"}]（每张已入库回执）
    box_weights: {box_id: 盒净重 mg}
    operations: [{"op_id","inputs":[box_id...(seq 序)],
                  "outputs":[{"box_id","weight_mg"}]}]
    返回 (ok, per_receipt_info)。
    """
    intake_rids = {it["receipt_id"] for it in intakes}
    for (_bid, rid) in demands:
        if rid not in intake_rids:
            return False, []

    box_ids = list(box_weights)
    op_ids = [op["op_id"] for op in operations]
    retired_by_box = {}
    for op in operations:
        for bid in op["inputs"]:
            retired_by_box[bid] = op["op_id"]

    info = []
    for it in intakes:
        rid = it["receipt_id"]
        supply = int(it["weight_mg"])
        box_node = {bid: 2 + i for i, bid in enumerate(box_ids)}
        op_node = {oid: 2 + len(box_ids) + i for i, oid in enumerate(op_ids)}
        ss = 2 + len(box_ids) + len(op_ids)
        tt = ss + 1
        n_nodes = tt + 1
        din = IntegerMaxFlow(n_nodes)
        s, t = 0, 1
        balance = [0] * n_nodes

        def add_lb_edge(u: int, v: int, cap: int, lower: int = 0):
            if lower > cap:
                raise ApiError(422, "date_catalog_infeasible",
                               f"材料需求 {lower}mg 超过盒容量 {cap}mg")
            din.add_edge(u, v, cap - lower)
            balance[u] -= lower
            balance[v] += lower

        # 回执 R 的全部来源质量在其首盒为纯来源、总量 W_R。
        add_lb_edge(s, box_node[it["intake_box_id"]], supply, 0)

        for bid in box_ids:
            w = int(box_weights[bid])
            if bid in retired_by_box:
                # 退役盒整盒投入操作 -> 流向操作转运节点（容量=盒重）。
                add_lb_edge(box_node[bid], op_node[retired_by_box[bid]], w, 0)
            else:
                # 终端盒（active/locked/handed）-> 汇点；该回执在该盒的取样需求
                # 是此边上的下界。
                add_lb_edge(box_node[bid], t, w, demands.get((bid, rid), 0))

        for op in operations:
            for out in op["outputs"]:
                add_lb_edge(op_node[op["op_id"]], box_node[out["box_id"]],
                            int(out["weight_mg"]), 0)

        # 要求该回执恰好运送 W_R：等价于加一条 t->s、下界=上界=W_R 的人工边，
        # 只登记余额（残量容量为 0）。
        balance[t] -= supply
        balance[s] += supply

        super_need = 0
        for v in range(n_nodes):
            if balance[v] > 0:
                din.add_edge(ss, v, balance[v])
                super_need += balance[v]
            elif balance[v] < 0:
                din.add_edge(v, tt, -balance[v])
        got = din.max_flow(ss, tt)
        ok = got == super_need
        dem = [{"box_id": bid, "required_mg": d}
               for (bid, rr), d in sorted(demands.items()) if rr == rid]
        info.append({"receipt_id": rid, "supply_mg": supply,
                     "demands": dem, "feasible": ok})
        if not ok:
            return False, info
    return True, info


# ---------------------------------------------------------------------------
# 年份侧：区间并域 + 严格先后 DAG 的精确投影
# ---------------------------------------------------------------------------

def ordering_cycle(edges: list, n: int):
    """返回有向环上的节点索引列表（含重复起点）；无环返回 None。"""
    adj = [[] for _ in range(n)]
    for u, v in edges:
        adj[u].append(v)
    color = [0] * n  # 0=未访问 1=在当前栈 2=完成
    stack = []

    def dfs(u):
        color[u] = 1
        stack.append(u)
        for w in adj[u]:
            if color[w] == 1:
                return stack[stack.index(w):] + [w]
            if color[w] == 0:
                found = dfs(w)
                if found:
                    return found
        stack.pop()
        color[u] = 2
        return None

    for u in range(n):
        if color[u] == 0:
            found = dfs(u)
            if found:
                return found
    return None


def topological_order(edges: list, n: int):
    adj = [[] for _ in range(n)]
    indeg = [0] * n
    for u, v in edges:
        adj[u].append(v)
        indeg[v] += 1
    queue = [i for i in range(n) if indeg[i] == 0]
    order = []
    while queue:
        u = queue.pop()
        order.append(u)
        for w in adj[u]:
            indeg[w] -= 1
            if indeg[w] == 0:
                queue.append(w)
    return order if len(order) == n else None


def year_projection(domains: list, edges: list) -> tuple:
    """
    对固定的回执年份域 domains[i]（合并闭区间并）与严格约束 edges=[(u,v)]
    （y_u < y_v），计算每个变量在全部可行年份赋值中的精确可能年份区间并，
    并返回一份具体可行年份赋值（分量组合中前向最小解）作为见证。

    方法：枚举每个变量选择的一个区间分量；单区间 + 纯先后约束下，两趟
    差分边界 DP 给出该分量组合的精确投影 [L_v,U_v]；所有分量组合取并。
    不逐年枚举。
    """
    n = len(domains)
    if any(len(d) == 0 for d in domains):
        return [[] for _ in range(n)], None
    order = topological_order(edges, n)
    if order is None:
        return [[] for _ in range(n)], None
    succ = [[] for _ in range(n)]
    pred = [[] for _ in range(n)]
    for u, v in edges:
        succ[u].append(v)
        pred[v].append(u)

    result = [[] for _ in range(n)]
    witness = None
    choice = [0] * n

    def evaluate_choice():
        nonlocal witness
        low = [domains[v][choice[v]][0] for v in range(n)]
        high = [domains[v][choice[v]][1] for v in range(n)]
        forward = low[:]
        for v in order:
            bound = domains[v][choice[v]][0]
            for u in pred[v]:
                bound = max(bound, forward[u] + 1)  # 严格早于 => 至少 +1 年
            forward[v] = bound
        backward = high[:]
        for v in reversed(order):
            bound = domains[v][choice[v]][1]
            for w in succ[v]:
                bound = min(bound, backward[w] - 1)
            backward[v] = bound
        for v in range(n):
            if forward[v] > backward[v]:
                return  # 该分量组合整体不可行
        for v in range(n):
            result[v].append((forward[v], backward[v]))
        if witness is None:
            witness = dict(enumerate(forward))

    def enumerate_components(v: int):
        if v == n:
            evaluate_choice()
            return
        for c in range(len(domains[v])):
            choice[v] = c
            enumerate_components(v + 1)

    enumerate_components(0)
    return [merge_year_intervals(r) for r in result], witness


def solve_date_catalog(*, receipt_ids: list, intakes: list, box_weights: dict,
                       operations: list, samplings: list, study_range: tuple,
                       receipt_limits: dict, ordering: list) -> dict:
    """
    求解一份年代目录的全部可能年份。纯数据入口（HTTP 动作与单元测试共用）。

    samplings: [{"sample_id","box_id","used_mg","intervals": [[lo,hi],...] 或 None}]
    返回 {"ok": True, "possible": {rid: 区间并}, "witness": {...}, ...}
    或 {"ok": False, "reason": "ordering_cycle|material_infeasible|year_infeasible", ...}。
    """
    n = len(receipt_ids)
    index = {rid: i for i, rid in enumerate(receipt_ids)}
    edges = [(index[a], index[b]) for a, b in ordering]

    cycle = ordering_cycle(edges, n)
    if cycle is not None:
        cyc_ids = [receipt_ids[i] for i in cycle[:-1] if 0 <= i < n]
        return {"ok": False, "reason": "ordering_cycle", "cycle": cyc_ids}

    intake_rids = [it["receipt_id"] for it in intakes]

    # 材料判定缓存：键为排序后的需求项；年份投影缓存：键为规范化域签名。
    material_cache = {}

    def material_ok(demands: dict) -> bool:
        key = tuple(sorted(demands.items()))
        if key not in material_cache:
            material_cache[key] = material_demands_verdict(
                intakes, box_weights, operations, demands)[0]
        return material_cache[key]

    # 每个取样可绑定的回执：先做单取样需求流筛选（MRV 排序也用它）。
    candidates = {}
    for s in samplings:
        cand = [rid for rid in intake_rids
                if material_ok({(s["box_id"], rid): int(s["used_mg"])})]
        candidates[s["sample_id"]] = cand

    ordered_sids = sorted(
        [s["sample_id"] for s in samplings],
        key=lambda sid: (len(candidates[sid]), sid),
    )
    sample_by_id = {s["sample_id"]: s for s in samplings}

    study_union = [tuple(study_range)]
    limits = receipt_limits or {}

    def initial_domains() -> list:
        domains = []
        for rid in receipt_ids:
            d = list(study_union)
            if rid in limits:
                d = intersect_year_unions(d, [tuple(limits[rid])])
            domains.append(d)
        return domains

    projection_cache = {}

    def projection_for(domains: list):
        key = tuple(tuple(d) for d in domains)
        if key not in projection_cache:
            projection_cache[key] = year_projection(domains, edges)
        return projection_cache[key]

    empty_proj = [[] for _ in range(n)]
    memo = {}
    nodes = 0

    def dfs_union(k: int, demands: dict, domains: list):
        nonlocal nodes
        nodes += 1
        demand_sig = tuple(sorted(demands.items()))
        domain_sig = tuple(tuple(d) for d in domains)
        mkey = (k, demand_sig, domain_sig)
        if mkey in memo:
            return memo[mkey]

        proj, _w = projection_for(domains)
        if any(len(p) == 0 for p in proj):
            memo[mkey] = empty_proj
            return empty_proj

        if k == len(ordered_sids):
            memo[mkey] = proj
            return proj

        sid = ordered_sids[k]
        s = sample_by_id[sid]
        accumulated = [[] for _ in range(n)]
        for rid in candidates[sid]:
            new_demands = dict(demands)
            dkey = (s["box_id"], rid)
            new_demands[dkey] = new_demands.get(dkey, 0) + int(s["used_mg"])
            if not material_ok(new_demands):
                continue
            ri = index[rid]
            new_domains = [list(d) for d in domains]
            if s.get("intervals"):
                new_domains[ri] = intersect_year_unions(
                    new_domains[ri], s["intervals"])
            sub = dfs_union(k + 1, new_demands, new_domains)
            for i in range(n):
                accumulated[i] = union_year_unions([accumulated[i], sub[i]])
        result = [merge_year_intervals(a) for a in accumulated]
        memo[mkey] = result
        return result

    init_domains = initial_domains()
    possible = dfs_union(0, {}, init_domains)

    if n > 0 and not any(possible):
        any_material = _any_material_binding(
            intakes, box_weights, operations, samplings, candidates,
            ordered_sids, sample_by_id, material_ok)
        return {"ok": False,
                "reason": "year_infeasible" if any_material else "material_infeasible",
                "search_nodes": nodes, "memo_states": len(memo)}

    witness = _find_witness(
        receipt_ids, index, edges, intakes, box_weights, operations,
        samplings, ordered_sids, sample_by_id, candidates, init_domains,
        projection_for, material_ok)

    return {"ok": True,
            "possible": {rid: possible[i] for i, rid in enumerate(receipt_ids)},
            "witness": witness,
            "search_nodes": nodes,
            "memo_states": len(memo),
            "projection_cache_size": len(projection_cache),
            "material_cache_size": len(material_cache)}


def _any_material_binding(intakes, box_weights, operations, samplings, candidates,
                          ordered_sids, sample_by_id, material_ok) -> bool:
    """是否存在至少一个完整绑定满足材料流（用于区分拒绝原因）。"""
    def rec(k: int, demands: dict) -> bool:
        if k == len(ordered_sids):
            return material_ok(demands)
        sid = ordered_sids[k]
        s = sample_by_id[sid]
        for rid in candidates[sid]:
            new_demands = dict(demands)
            key = (s["box_id"], rid)
            new_demands[key] = new_demands.get(key, 0) + int(s["used_mg"])
            if material_ok(new_demands) and rec(k + 1, new_demands):
                return True
        return False
    return rec(0, {})


def _find_witness(receipt_ids, index, edges, intakes, box_weights, operations,
                  samplings, ordered_sids, sample_by_id, candidates,
                  init_domains, projection_for, material_ok):
    """首解 DFS：找一份具体完整解释（绑定 + 年份 + 材料流凭证）。"""
    n = len(receipt_ids)

    def rec(k: int, demands: dict, domains: list, attach: dict):
        if k == len(ordered_sids):
            proj, years = projection_for(domains)
            if years is not None and all(proj[i] for i in range(n)):
                ok, info = material_demands_verdict(
                    intakes, box_weights, operations, demands)
                if ok:
                    return {
                        "binding": dict(attach),
                        "years": {receipt_ids[i]: years[i] for i in range(n)},
                        "material_checks": info,
                    }
            return None
        sid = ordered_sids[k]
        s = sample_by_id[sid]
        for rid in candidates[sid]:
            new_demands = dict(demands)
            key = (s["box_id"], rid)
            new_demands[key] = new_demands.get(key, 0) + int(s["used_mg"])
            if not material_ok(new_demands):
                continue
            ri = index[rid]
            new_domains = [list(d) for d in domains]
            if s.get("intervals"):
                new_domains[ri] = intersect_year_unions(
                    new_domains[ri], s["intervals"])
            attach[sid] = rid
            found = rec(k + 1, new_demands, new_domains, attach)
            if found is not None:
                return found
            del attach[sid]
        return None

    return rec(0, {}, init_domains, {})


# ---------------------------------------------------------------------------
# 年代取样 / 年代目录：行 -> 字典 与领域动作（均在 BEGIN IMMEDIATE 事务内）
# ---------------------------------------------------------------------------

def current_intervals_for_version(conn, sample_id: str, version: int) -> list:
    rows = conn.execute(
        "SELECT year_lo, year_hi FROM date_sample_intervals "
        "WHERE sample_id=? AND version=? ORDER BY seq",
        (sample_id, version)).fetchall()
    return merge_year_intervals([(r["year_lo"], r["year_hi"]) for r in rows])


def date_sample_dict(conn, row: sqlite3.Row) -> dict:
    intervals = current_intervals_for_version(
        conn, row["sample_id"], row["current_version"])
    return {
        "sample_id": row["sample_id"],
        "profile_id": row["profile_id"],
        "box_id": row["box_id"],
        "used_mg": int(row["used_mg"]),
        "date_status": row["date_status"],
        "version": int(row["current_version"]),
        "year_intervals": intervals if row["date_status"] == DATE_SAMPLE_MEASURED else [],
        "note": row["note"],
        "req_id": row["req_id"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def load_date_samples(conn: sqlite3.Connection, profile_id: str = None) -> list:
    if profile_id is not None:
        rows = conn.execute(
            "SELECT * FROM date_samples WHERE profile_id=? "
            "ORDER BY created_at, sample_id", (profile_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM date_samples ORDER BY created_at, sample_id").fetchall()
    return [date_sample_dict(conn, r) for r in rows]


def get_date_sample_detail(conn: sqlite3.Connection, sample_id: str) -> dict:
    row = conn.execute("SELECT * FROM date_samples WHERE sample_id=?",
                       (sample_id,)).fetchone()
    if row is None:
        raise ApiError(404, "date_sample_not_found",
                       f"年代取样 {sample_id} 不存在")
    versions = []
    for vr in conn.execute(
            "SELECT version,date_status,note,req_id,created_at "
            "FROM date_sample_versions WHERE sample_id=? ORDER BY version",
            (sample_id,)).fetchall():
        ivs = current_intervals_for_version(conn, sample_id, vr["version"])
        versions.append({
            "version": int(vr["version"]),
            "date_status": vr["date_status"],
            "year_intervals": ivs if vr["date_status"] == DATE_SAMPLE_MEASURED else [],
            "note": vr["note"],
            "req_id": vr["req_id"],
            "created_at": vr["created_at"],
        })
    return {"sample": date_sample_dict(conn, row), "versions": versions}


def action_register_date_sample(conn: sqlite3.Connection, body: dict):
    """实验室对已交接盒登记一次取样（编号 + 正整数毫克 + 可选初始年代结果）。"""
    sample_id = parse_id_field(body.get("sample_id"), "sample_id")
    box_id = parse_box_id(body.get("box_id"), "box_id")
    used_mg = parse_mg(body.get("used_mg"), "used_mg")
    profile_id = body.get("profile_id")
    if profile_id is not None:
        profile_id = require_text(body, "profile_id", 64)
    date_status, intervals = parse_date_result(body, require_explicit=False)
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    box = get_box_row(conn, box_id)
    if box is None:
        raise ApiError(404, "box_not_found", f"取样对应盒 {box_id} 不存在")
    if profile_id is not None and profile_id != box["profile_id"]:
        raise ApiError(400, "box_profile_mismatch",
                       f"请求 profile_id={profile_id} 与盒所属剖面 {box['profile_id']} 不一致",
                       details={"requested_profile_id": profile_id,
                                "box_profile_id": box["profile_id"]})
    profile_id = box["profile_id"]
    if get_profile_row(conn, profile_id) is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")

    if box["status"] != BOX_HANDED:
        raise ApiError(
            409, "date_sample_box_not_handed",
            "只有已经确认交接（status=handed）的盒才能登记实验室年代取样；"
            "在库/锁定/退役盒的材料尚未经交接进入实验室",
            details={"box_id": box_id, "status": box["status"],
                     "locked_by_order_id": box["locked_by_order_id"],
                     "handed_by_order_id": box["handed_by_order_id"]})

    if conn.execute("SELECT 1 FROM date_samples WHERE sample_id=?",
                    (sample_id,)).fetchone():
        raise ApiError(409, "date_sample_exists",
                       f"取样编号 {sample_id} 已登记；取样编号全局唯一、不可复用")

    # 同盒各次取样互不重叠、累计正整数毫克不得超出盒重（登记时强校验）。
    used_total = int(conn.execute(
        "SELECT COALESCE(SUM(used_mg),0) FROM date_samples WHERE box_id=?",
        (box_id,)).fetchone()[0])
    box_weight = int(box["weight_mg"])
    if used_total + used_mg > box_weight:
        raise ApiError(
            409, "date_sample_mass_exceeds_box",
            "同一盒的各次取样质量之和不得超过盒净重（各次取样互不重叠）",
            details={"box_id": box_id, "box_weight_mg": box_weight,
                     "already_sampled_mg": used_total,
                     "requested_used_mg": used_mg,
                     "total_after_mg": used_total + used_mg})

    now = now_iso()
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO date_samples(sample_id,profile_id,box_id,used_mg,date_status,
                                     current_version,note,req_id,created_at,updated_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (sample_id, profile_id, box_id, used_mg, date_status, 1, note,
         req_id, now, now))
    conn.execute(
        """INSERT INTO date_sample_versions(sample_id,version,date_status,note,req_id,created_at)
           VALUES(?,1,?,?,?,?)""",
        (sample_id, date_status, note, req_id, now))
    for seq, (lo, hi) in enumerate(intervals, start=1):
        conn.execute(
            """INSERT INTO date_sample_intervals(sample_id,version,seq,year_lo,year_hi)
               VALUES(?,1,?,?,?)""",
            (sample_id, seq, lo, hi))

    row = conn.execute("SELECT * FROM date_samples WHERE sample_id=?",
                       (sample_id,)).fetchone()
    return 201, {"sample": date_sample_dict(conn, row)}


def action_correct_date_result(conn: sqlite3.Connection, sample_id: str, body: dict):
    """为已有取样登记/更正年代结果：追加新版本（区间或撤销为 none）。

    更正/撤销不释放已使用材料，也不改变取样必须同源的事实；旧版本与已签发
    目录的快照均不受影响。
    """
    row = conn.execute("SELECT * FROM date_samples WHERE sample_id=?",
                       (sample_id,)).fetchone()
    if row is None:
        raise ApiError(404, "date_sample_not_found",
                       f"年代取样 {sample_id} 不存在")
    date_status, intervals = parse_date_result(body, require_explicit=True)
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    new_version = int(row["current_version"]) + 1
    now = now_iso()
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO date_sample_versions(sample_id,version,date_status,note,req_id,created_at)
           VALUES(?,?,?,?,?,?)""",
        (sample_id, new_version, date_status, note, req_id, now))
    for seq, (lo, hi) in enumerate(intervals, start=1):
        conn.execute(
            """INSERT INTO date_sample_intervals(sample_id,version,seq,year_lo,year_hi)
               VALUES(?,?,?,?,?)""",
            (sample_id, new_version, seq, lo, hi))
    conn.execute(
        "UPDATE date_samples SET date_status=?, current_version=?, updated_at=? "
        "WHERE sample_id=?",
        (date_status, new_version, now, sample_id))

    updated = conn.execute("SELECT * FROM date_samples WHERE sample_id=?",
                           (sample_id,)).fetchone()
    return 200, {"sample": date_sample_dict(conn, updated),
                  "changed": True, "version": new_version}


def _build_catalog_document(conn: sqlite3.Connection, body: dict, catalog_id: str,
                            profile_row: sqlite3.Row, study: tuple, limits: dict,
                            ordering: list) -> dict:
    profile_id = profile_row["profile_id"]
    rec_rows = conn.execute(
        "SELECT receipt_id,created_at,note,x0,y0,x1,y1 FROM extractions "
        "WHERE profile_id=? ORDER BY created_at, receipt_id",
        (profile_id,)).fetchall()
    receipt_ids = [r["receipt_id"] for r in rec_rows]

    samples = load_date_samples(conn, profile_id)
    graph = load_profile_sample_graph(conn, profile_id)
    intakes_eng = [{
        "receipt_id": i["receipt_id"],
        "intake_box_id": i["intake_box_id"],
        "weight_mg": int(i["weight_mg"]),
    } for i in graph["intakes"]]
    box_weights = {b["box_id"]: int(b["weight_mg"]) for b in graph["box_list"]}
    operations_eng = []
    for op in graph["ops"]:
        operations_eng.append({
            "op_id": op["op_id"],
            "inputs": [x["box_id"] for x in graph["inputs_by_op"].get(op["op_id"], [])],
            "outputs": [{"box_id": x["box_id"], "weight_mg": int(x["weight_mg"])}
                        for x in graph["outputs_by_op"].get(op["op_id"], [])],
        })
    samplings_eng = [{
        "sample_id": s["sample_id"],
        "box_id": s["box_id"],
        "used_mg": int(s["used_mg"]),
        "intervals": s["year_intervals"]
        if s["date_status"] == DATE_SAMPLE_MEASURED else None,
    } for s in samples]

    result = solve_date_catalog(
        receipt_ids=receipt_ids, intakes=intakes_eng, box_weights=box_weights,
        operations=operations_eng, samplings=samplings_eng,
        study_range=study, receipt_limits=limits, ordering=ordering)

    if not result["ok"]:
        details = {
            "profile_id": profile_id,
            "reason": result["reason"],
            "study_year_range": [study[0], study[1]],
            "receipt_count": len(receipt_ids),
            "sampling_count": len(samples),
            "measured_sampling_count": sum(
                1 for s in samples if s["date_status"] == DATE_SAMPLE_MEASURED),
            "rule": "目录仅在存在一份完整解释时签发：每张回执有年份；全部取样"
                    "在守恒来源历史下取得足量、互不重叠的同源材料；现行测量与"
                    "档案员限制同时满足。",
        }
        if result.get("cycle"):
            details["ordering_cycle"] = result["cycle"]
        if result["reason"] == "year_infeasible":
            details["hint"] = "材料来源可行，但现行年代测量、个别界限与严格先后" \
                              "约束不存在同时满足的年份赋值；可更正测量/放宽限制后重试。"
        if result["reason"] == "material_infeasible":
            details["hint"] = "不存在满足全部取样同源足量、互不重叠与来源守恒的" \
                              "材料解释；请核对交接/混合分装记录与取样质量。"
        raise ApiError(422, "date_catalog_infeasible",
                       "不存在完整解释，年代目录拒绝签发（未保存任何目录）",
                       details=details)

    now = now_iso()
    possible = result["possible"]
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")

    conditions = {
        "study_year_range": [study[0], study[1]],
        "receipt_year_limits": [
            {"receipt_id": rid, "year_range": [limits[rid][0], limits[rid][1]]}
            for rid in receipt_ids if rid in limits
        ],
        "ordering": [
            {"earlier_receipt_id": a, "later_receipt_id": b} for a, b in ordering
        ],
        "ordering_acyclic": True,
    }
    document = {
        "catalog_id": catalog_id,
        "catalog_kind": "profile_year_catalog",
        "service": SERVICE_NAME,
        "service_version": SERVICE_VERSION,
        "profile_id": profile_id,
        "status": CATALOG_ISSUED,
        "issued_at": now,
        "note": note,
        "study_conditions": conditions,
        "possible_years": [
            {
                "receipt_id": rid,
                "year_intervals": possible.get(rid, []),
                "possible": bool(possible.get(rid)),
            }
            for rid in receipt_ids
        ],
        "receipts": [
            {
                "receipt_id": r["receipt_id"],
                "created_at": r["created_at"],
                "note": r["note"],
                "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
            }
            for r in rec_rows
        ],
        "adopted_samplings": samples,
        "complete_interpretation_witness": result.get("witness"),
        "method": {
            "year_representation": "整数日历年闭区间之并；连续年份合并、空档保留；"
                                  "区间代数与两趟差分边界 DP，不逐年枚举",
            "material_representation": "取样需求作为终端盒来源下界的逐回执整数流；"
                                       "Dinic 成块增广，不逐毫克展开；联合分配由"
                                       "整数运输补全定理保证",
            "binding_search": "取样→未知来源回执的记忆化 DFS（MRV + 需求/域签名缓存）",
        },
        "summary": {
            "receipt_count": len(receipt_ids),
            "sampling_count": len(samples),
            "measured_sampling_count": sum(
                1 for s in samples if s["date_status"] == DATE_SAMPLE_MEASURED),
            "possible_receipt_count": sum(1 for rid in receipt_ids if possible.get(rid)),
            "search_nodes": result.get("search_nodes"),
            "memo_states": result.get("memo_states"),
        },
    }
    return document


def action_issue_date_catalog(conn: sqlite3.Connection, body: dict):
    """档案员签发剖面年代目录：单次事务内读取完整实验室状态、求解并保存不可变快照。"""
    profile_id = require_text(body, "profile_id", 64)
    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")

    catalog_id = body.get("catalog_id")
    if catalog_id is not None:
        catalog_id = parse_id_field(catalog_id, "catalog_id")
        if conn.execute("SELECT 1 FROM date_catalogs WHERE catalog_id=?",
                        (catalog_id,)).fetchone():
            raise ApiError(409, "catalog_id_exists",
                          f"目录编号 {catalog_id} 已签发；目录编号不可复用")
    else:
        catalog_id = "CAT-" + uuid.uuid4().hex

    study = parse_study_range(body)
    limits = parse_receipt_limits(body)
    ordering = parse_ordering(body)

    receipt_rows = conn.execute(
        "SELECT receipt_id FROM extractions WHERE profile_id=?",
        (profile_id,)).fetchall()
    receipt_set = {r["receipt_id"] for r in receipt_rows}
    for rid in limits:
        if rid not in receipt_set:
            raise ApiError(404, "receipt_not_found",
                           f"个别年份界限引用的回执 {rid} 不属于剖面 {profile_id}")
    for a, b in ordering:
        for rid in (a, b):
            if rid not in receipt_set:
                raise ApiError(404, "receipt_not_found",
                               f"先后约束引用的回执 {rid} 不属于剖面 {profile_id}")

    document = _build_catalog_document(
        conn, body, catalog_id, prof, study, limits, ordering)

    now = document["issued_at"]
    conditions_json = json.dumps(document["study_conditions"], ensure_ascii=False,
                                 separators=(",", ":"))
    document_json = json.dumps(document, ensure_ascii=False, separators=(",", ":"))
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO date_catalogs(catalog_id,profile_id,req_id,study_lo,study_hi,
                                     conditions_json,document_json,created_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (catalog_id, profile_id, req_id, study[0], study[1],
         conditions_json, document_json, now))
    return 201, {"catalog": document}


def list_date_catalogs(conn: sqlite3.Connection, profile_id: str = None) -> list:
    if profile_id is not None:
        rows = conn.execute(
            "SELECT * FROM date_catalogs WHERE profile_id=? "
            "ORDER BY created_at DESC, catalog_id", (profile_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM date_catalogs ORDER BY created_at DESC, catalog_id").fetchall()
    out = []
    for r in rows:
        doc = json.loads(r["document_json"])
        out.append({
            "catalog_id": r["catalog_id"],
            "profile_id": r["profile_id"],
            "status": CATALOG_ISSUED,
            "issued_at": r["created_at"],
            "study_year_range": [r["study_lo"], r["study_hi"]],
            "note": doc.get("note"),
            "summary": doc.get("summary", {}),
            "possible_years": doc.get("possible_years", []),
        })
    return out


def get_date_catalog_document(conn: sqlite3.Connection, catalog_id: str) -> dict:
    row = conn.execute("SELECT document_json FROM date_catalogs WHERE catalog_id=?",
                       (catalog_id,)).fetchone()
    if row is None:
        raise ApiError(404, "date_catalog_not_found",
                       f"年代目录 {catalog_id} 不存在")
    return json.loads(row["document_json"])


# ---------------------------------------------------------------------------
# 保护性回填（v1.3）：坐标压缩层状内核 + 料库批次 + 铺填/揭开事务动作
# ---------------------------------------------------------------------------
#
# 现场模型（见任务说明）
# --------------------
# * 工作平面沿用剖面的半开整数毫米矩形 [x0,x1)×[y0,y1)；原剥取面（该剖面
#   全部剥取回执矩形之并）为厚度零点，材料沿「向外」方向按整数毫米堆叠。
# * 作业矩形必须整块落在已剥取区域内，可以跨多张回执（已取矩形两两无正面积
#   交，相邻贴边合法）。
# * 坐标压缩把所有剥取矩形与作业矩形的边收集排序，得到 O(边数²) 个原子单元；
#   每个单元内各作业矩形的覆盖关系与层栈恒定。层栈为从内（原面）到外的
#   层段列表 [{"batch_id","purpose","thickness_mm"}]，厚度为该层当前剩余厚度。
# * 不变量：有材料处最内层恰为一层完整隔离料；隔离料只可能由一次铺填贴裸面
#   形成（同一位置第二次铺隔离必因栈非空被拒）；填料只铺在已有隔离层处。
#   揭开把每处栈从内侧截到统一保留总厚 T：禁止 0 < T < 隔离层厚（把完整
#   隔离层切薄）；T≥隔离厚时只截填料（可部分揭掉填料）；T=0 全部取走
#   （隔离层一并取走）。
# * 体积 = 原子单元面积(mm²) × 层厚(mm)，成块整数运算；铺填体积恒等于
#   作业矩形面积 × 正厚度（矩形内每处均匀铺设）。全程不逐毫米格、不逐
#   体积单位展开，坐标与体积可达 SQLite 整数范围。
# * 料库批次全局唯一、各剖面共用；余额三列满足
#   initial = available + on_site + scrapped。铺填同事务扣 available、
#   增 on_site；揭开后可复用批次按实际揭出体积记回 available（原批次），
#   不可复用计入 scrapped，on_site 同步核减。现场状态与料库余额在同一
#   BEGIN IMMEDIATE 事务内一起生效。


def bf_parse_purpose(raw) -> str:
    if not isinstance(raw, str):
        raise ApiError(400, "invalid_purpose",
                       "材料用途 purpose 必须是 isolation(隔离料) 或 fill(填料)")
    mapped = BF_PURPOSE_FROM_INPUT.get(raw.strip().upper()) \
        or BF_PURPOSE_FROM_INPUT.get(raw.strip())
    if mapped is None:
        raise ApiError(400, "invalid_purpose",
                       f"无法识别材料用途 {raw!r}；请使用 isolation/隔离料 或 fill/填料")
    return mapped


def bf_parse_volume(value, field: str) -> int:
    """解析正整数体积（mm³）；显式拒绝布尔/浮点/字符串/非正/超 64 位。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "invalid_volume",
                       f"字段 {field} 必须是正整数立方毫米（收到 {value!r}）")
    if value <= 0:
        raise ApiError(400, "invalid_volume",
                       f"字段 {field} 必须是正整数（收到 {value}）")
    if value > MAX_VOLUME_MM3:
        raise ApiError(400, "volume_out_of_range",
                       f"字段 {field}={value} 超出 SQLite 有符号 64 位整数上限 "
                       f"{MAX_VOLUME_MM3} mm³；请按批次初始体积上限登记")
    return value


def bf_parse_thickness(value, field: str, *, allow_zero: bool = False) -> int:
    """解析整数毫米厚度；铺填厚度为正，揭开保留厚度允许为 0。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(400, "invalid_thickness",
                       f"字段 {field} 必须是整数毫米（收到 {value!r}）")
    if value < 0 or (value == 0 and not allow_zero):
        want = "非负" if allow_zero else "正"
        raise ApiError(400, "invalid_thickness",
                       f"字段 {field} 必须是{want}整数毫米（收到 {value}）")
    if value > MAX_THICKNESS_MM:
        raise ApiError(400, "thickness_out_of_range",
                       f"字段 {field}={value} 超出允许厚度上限 ±{MAX_THICKNESS_MM} mm")
    return value


def bf_parse_reusable(raw) -> bool:
    """解析「揭出后能否复用」布尔标记（接受 JSON bool 与常见写法）。"""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        key = raw.strip().lower()
        if key in ("true", "yes", "y", "1", "reusable", "可复用", "复用", "是"):
            return True
        if key in ("false", "no", "n", "0", "non-reusable", "scrap",
                   "不可复用", "不复用", "不能复用", "否", "报废"):
            return False
    raise ApiError(400, "invalid_reusable",
                   "字段 reusable 必须是布尔值 true/false，表示该批次材料揭出后能否复用")


def bf_batch_to_dict(row: sqlite3.Row) -> dict:
    initial = int(row["initial_volume_mm3"])
    available = int(row["available_volume_mm3"])
    on_site = int(row["on_site_volume_mm3"])
    scrapped = int(row["scrapped_volume_mm3"])
    return {
        "batch_id": row["batch_id"],
        "purpose": row["purpose"],
        "purpose_cn": BF_PURPOSE_CN[row["purpose"]],
        "reusable": bool(row["reusable"]),
        "initial_volume_mm3": initial,
        "available_volume_mm3": available,
        "on_site_volume_mm3": on_site,
        "scrapped_volume_mm3": scrapped,
        "conservation": {
            "identity": "initial_volume_mm3 = available + on_site + scrapped",
            "available_plus_on_site_plus_scrapped_mm3": available + on_site + scrapped,
            "ok": initial == available + on_site + scrapped,
        },
        "note": row["note"],
        "created_at": row["created_at"],
    }


def get_bf_batch_row(conn: sqlite3.Connection, batch_id: str):
    return conn.execute("SELECT * FROM backfill_batches WHERE batch_id=?",
                        (batch_id,)).fetchone()


def bf_op_kernel_row(r: sqlite3.Row) -> dict:
    return {
        "op_id": r["op_id"],
        "kind": r["kind"],
        "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
        "batch_id": r["batch_id"],
        "thickness_mm": r["thickness_mm"],
        "retain_thickness_mm": r["retain_thickness_mm"],
        "op_seq": r["op_seq"],
    }


def bf_build_cells(extractions: list, op_rects: list, extra_rects: list = ()) -> list:
    """
    坐标压缩：收集剥取矩形、全部作业矩形与本次候选/查询矩形的边，
    生成扁平原子单元列表。每个单元带 area、receipt_id（落入的已剥取回执，
    至多一个）与空 layers（由 bf_replay 填充）。
    """
    xs_set, ys_set = set(), set()

    def add_edges(r: dict):
        xs_set.add(r["x0"])
        xs_set.add(r["x1"])
        ys_set.add(r["y0"])
        ys_set.add(r["y1"])

    for e in extractions:
        add_edges(e["rect"])
    for r in op_rects:
        add_edges(r)
    for r in extra_rects:
        add_edges(r)

    xs = sorted(xs_set)
    ys = sorted(ys_set)
    cells = []
    for j in range(len(ys) - 1):
        ya, yb = ys[j], ys[j + 1]
        for i in range(len(xs) - 1):
            xa, xb = xs[i], xs[i + 1]
            receipt_id = None
            for e in extractions:
                er = e["rect"]
                # 所有相关边都在压缩坐标中，单元要么整块在内、要么整块在外。
                if (er["x0"] <= xa and xb <= er["x1"]
                        and er["y0"] <= ya and yb <= er["y1"]):
                    receipt_id = e["receipt_id"]
                    break
            cells.append({
                "x0": xa, "y0": ya, "x1": xb, "y1": yb,
                "area": (xb - xa) * (yb - ya),
                "receipt_id": receipt_id,
                "layers": [],
            })
    return cells


def bf_replay(cells: list, ops: list, batches: dict) -> list:
    """
    按 op_seq 顺序把已受理作业重放到单元层栈（纯整数、成块）。
    历史作业在受理时已通过全部铺设/截切规则，故这里的揭开截断只做
    「从内侧保留 T」的机械重放。
    """
    for op in ops:
        r = op["rect"]
        if op["kind"] == BF_KIND_PLACE:
            purpose = batches[op["batch_id"]]["purpose"]
            seg = {"batch_id": op["batch_id"], "purpose": purpose,
                   "thickness_mm": int(op["thickness_mm"])}
            for c in cells:
                if rect_contains(r, c):
                    c["layers"].append(dict(seg))
        else:
            target = int(op["retain_thickness_mm"])
            for c in cells:
                if not rect_contains(r, c):
                    continue
                kept = 0
                new_layers = []
                for seg in c["layers"]:
                    keep = min(int(seg["thickness_mm"]), max(0, target - kept))
                    if keep > 0:
                        new_layers.append({
                            "batch_id": seg["batch_id"],
                            "purpose": seg["purpose"],
                            "thickness_mm": keep,
                        })
                    kept += keep
                c["layers"] = new_layers
    return cells


def bf_stack_sig(layers: list) -> tuple:
    return tuple((s["batch_id"], s["purpose"], int(s["thickness_mm"])) for s in layers)


def bf_layer_dicts(sig: tuple, batches: dict) -> list:
    out = []
    for seq, (bid, purpose, thick) in enumerate(sig, start=1):
        brow = batches.get(bid)
        out.append({
            "seq": seq,
            "batch_id": bid,
            "purpose": purpose,
            "purpose_cn": BF_PURPOSE_CN.get(purpose, purpose),
            "thickness_mm": thick,
            "reusable": bool(brow["reusable"]) if brow is not None else None,
        })
    return out


def bf_regions(cells: list, batches: dict) -> list:
    """把同「回执 + 完整层栈签名」的相邻原子单元合并为尽量大的矩形。"""
    runs = merge_cells(
        cells,
        lambda c: (c["receipt_id"], bf_stack_sig(c["layers"])),
    )
    regions = []
    for run in runs:
        receipt_id, sig = run["label"]
        regions.append({
            "rect": run_rect(run),
            "receipt_id": receipt_id,
            "in_extraction": receipt_id is not None,
            "total_thickness_mm": sum(item[2] for item in sig),
            "layers": bf_layer_dicts(sig, batches),
        })
    regions.sort(key=lambda g: (g["rect"]["y0"], g["rect"]["x0"]))
    return regions


def _bf_load_scope(conn: sqlite3.Connection, body: dict):
    """通用前置：解析 profile/矩形，加载剥取区域、全部回填作业与全局批次台账。"""
    profile_id = require_text(body, "profile_id", 64)
    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found",
                       f"剖面 {profile_id} 不存在，请先登记剖面边界")
    rect = parse_rect(body.get("rect"), "rect")
    prof_rect = {"x0": prof["x0"], "y0": prof["y0"],
                 "x1": prof["x1"], "y1": prof["y1"]}
    if not rect_contains(prof_rect, rect):
        raise ApiError(400, "rect_outside_profile",
                       "回填作业矩形必须整块位于剖面固定边界内",
                       details={"profile_bounds": prof_rect, "rect": rect})

    ex_rows = conn.execute(
        "SELECT receipt_id,x0,y0,x1,y1 FROM extractions WHERE profile_id=? "
        "ORDER BY created_at, receipt_id", (profile_id,)).fetchall()
    extractions = [{"receipt_id": r["receipt_id"],
                    "rect": extraction_rect_from_row(r)} for r in ex_rows]

    op_rows = conn.execute(
        "SELECT * FROM backfill_ops WHERE profile_id=? ORDER BY op_seq",
        (profile_id,)).fetchall()
    ops = [bf_op_kernel_row(r) for r in op_rows]

    batch_rows = conn.execute("SELECT * FROM backfill_batches ORDER BY batch_id").fetchall()
    batches = {r["batch_id"]: r for r in batch_rows}
    return profile_id, rect, extractions, ops, batches


def _bf_scope_cells(cells: list, rect: dict) -> list:
    return [c for c in cells if rect_contains(rect, c)]


def _bf_ensure_scope_extracted(profile_id: str, rect: dict, scope_cells: list):
    """作业范围必须完全属于已剥取区域；否则整笔 422 并给出去并后的越界子矩形。"""
    outside = [c for c in scope_cells if c["receipt_id"] is None]
    if not outside:
        return sorted({c["receipt_id"] for c in scope_cells})
    runs = merge_cells(outside, lambda c: 1)
    outside_regions = [{"rect": run_rect(r)} for r in runs]
    raise ApiError(
        422, "backfill_scope_not_extracted",
        "回填作业范围必须完全属于该剖面已经剥取的区域（可以跨多张回执）；"
        "范围内存在从未剥取的部分，整笔拒绝，现场与料库均不变动",
        details={
            "profile_id": profile_id,
            "rect": rect,
            "outside_regions": outside_regions,
            "rule": "作业矩形整块须被该剖面已登记剥取回执的矩形并集覆盖；"
                    "半开矩形边缘/角点接触不算面积覆盖",
        },
    )


def _bf_note(body: dict) -> str | None:
    note = body.get("note")
    if note is not None and not isinstance(note, str):
        raise ApiError(400, "invalid_field", "note 必须是字符串")
    note = note.strip() if isinstance(note, str) and note.strip() else None
    if note and len(note) > 500:
        raise ApiError(400, "invalid_field", "note 最长 500 字")
    return note


def _bf_insert_op(conn, *, op_id: str, profile_id: str, op_seq: int, kind: str,
                  rect: dict, batch_id, thickness_mm, retain_mm, total_volume: int,
                  receipt_ids: list, document: dict, note, req_id: str, now: str,
                  lines: list, ledger: list):
    """落作业主表 + 逐批次明细 + 余额台账（调用方已完成余额 UPDATE）。"""
    conn.execute(
        """INSERT INTO backfill_ops(op_id,profile_id,op_seq,kind,batch_id,
                                    x0,y0,x1,y1,thickness_mm,retain_thickness_mm,
                                    total_volume_mm3,crossed_receipts_json,
                                    document_json,note,req_id,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (op_id, profile_id, op_seq, kind, batch_id,
         rect["x0"], rect["y0"], rect["x1"], rect["y1"],
         thickness_mm, retain_mm, total_volume,
         json.dumps(receipt_ids, ensure_ascii=False, separators=(",", ":")),
         json.dumps(document, ensure_ascii=False, separators=(",", ":")),
         note, req_id, now),
    )
    for seq, ln in enumerate(lines, start=1):
        conn.execute(
            """INSERT INTO backfill_op_lines(op_id,seq,batch_id,purpose,
                                             volume_mm3,disposition)
               VALUES(?,?,?,?,?,?)""",
            (op_id, seq, ln["batch_id"], ln["purpose"],
             int(ln["volume_mm3"]), ln["disposition"]),
        )
    for mv in ledger:
        conn.execute(
            """INSERT INTO backfill_ledger(op_id,batch_id,delta_available_mm3,
                                           delta_on_site_mm3,delta_scrapped_mm3,
                                           created_at)
               VALUES(?,?,?,?,?,?)""",
            (op_id, mv["batch_id"], mv["d_available"], mv["d_on_site"],
             mv["d_scrapped"], now),
        )


# ---- 料库批次登记 -----------------------------------------------------------

def action_register_bf_batch(conn: sqlite3.Connection, body: dict):
    batch_id = parse_id_field(
        body.get("batch_id") or body.get("batch") or body.get("lot_id"),
        "batch_id")
    purpose = bf_parse_purpose(body.get("purpose"))
    initial = bf_parse_volume(body.get("initial_volume_mm3",
                                       body.get("initial_volume")),
                              "initial_volume_mm3")
    reusable = bf_parse_reusable(body.get("reusable"))
    note = _bf_note(body)

    if get_bf_batch_row(conn, batch_id) is not None:
        raise ApiError(409, "backfill_batch_exists",
                       f"料库批号 {batch_id} 已登记；唯一批号不可复用",
                       details={"batch_id": batch_id})

    now = now_iso()
    req_id = body.get("req_id") or ""
    conn.execute(
        """INSERT INTO backfill_batches(batch_id,purpose,initial_volume_mm3,reusable,
                                        available_volume_mm3,on_site_volume_mm3,
                                        scrapped_volume_mm3,note,req_id,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (batch_id, purpose, initial, 1 if reusable else 0,
         initial, 0, 0, note, req_id, now),
    )
    row = get_bf_batch_row(conn, batch_id)
    return 201, {"batch": bf_batch_to_dict(row)}


# ---- 铺填 -------------------------------------------------------------------

def action_place_backfill(conn: sqlite3.Connection, body: dict):
    profile_id, rect, extractions, ops, batches = _bf_load_scope(conn, body)
    batch_id = parse_id_field(
        body.get("batch_id") or body.get("batch") or body.get("lot_id"),
        "batch_id")
    thick_raw = body.get("thickness_mm")
    if thick_raw is None:
        thick_raw = body.get("thickness")
    thickness = bf_parse_thickness(thick_raw, "thickness_mm")
    note = _bf_note(body)
    req_id = body.get("req_id") or ""

    batch = batches.get(batch_id)
    if batch is None:
        raise ApiError(404, "backfill_batch_not_found",
                       f"料库批次 {batch_id} 不存在；请先登记料库批号")
    purpose = batch["purpose"]

    cells = bf_build_cells(extractions, [o["rect"] for o in ops], extra_rects=[rect])
    bf_replay(cells, ops, batches)
    scope_cells = _bf_scope_cells(cells, rect)
    if sum(c["area"] for c in scope_cells) != rect_area(rect):
        raise ApiError(500, "geometry_partition_error",
                       "回填范围压缩分区面积之和与矩形面积不一致")

    receipt_ids = _bf_ensure_scope_extracted(profile_id, rect, scope_cells)

    # 铺设条件：隔离料只可铺在裸露原面（每处栈空）；填料只可铺在已有隔离层处。
    violating = []
    if purpose == BF_PURPOSE_ISOLATION:
        for c in scope_cells:
            if c["layers"]:
                violating.append(c)
        if violating:
            runs = merge_cells(
                violating, lambda c: bf_stack_sig(c["layers"]))
            vregions = []
            for run in runs:
                sig = run["label"]
                vregions.append({
                    "rect": run_rect(run),
                    "current_total_thickness_mm": sum(t for _, _, t in sig),
                    "current_layers": bf_layer_dicts(sig, batches),
                })
            raise ApiError(
                422, "isolation_requires_bare_face",
                "隔离料只可铺在裸露的原剥取面：范围内每处当前必须没有任何回填层；"
                "存在已有层的位置，整笔拒绝（不扣料、不铺填）",
                details={"profile_id": profile_id, "rect": rect,
                         "batch_id": batch_id, "purpose": purpose,
                         "violating_regions": vregions,
                         "rule": "隔离层是紧贴原剥取面的第一层；已有回填层处不得再铺隔离料"},
            )
    else:
        for c in scope_cells:
            layers = c["layers"]
            has_isolation = bool(layers) and \
                layers[0]["purpose"] == BF_PURPOSE_ISOLATION
            if not has_isolation:
                violating.append(c)
        if violating:
            runs = merge_cells(
                violating, lambda c: bf_stack_sig(c["layers"]))
            vregions = []
            for run in runs:
                sig = run["label"]
                vregions.append({
                    "rect": run_rect(run),
                    "current_total_thickness_mm": sum(t for _, _, t in sig),
                    "current_layers": bf_layer_dicts(sig, batches),
                })
            raise ApiError(
                422, "fill_requires_isolation_layer",
                "填料只可铺在已有隔离层的位置：范围内每处都必须存在完整隔离层；"
                "存在裸露原面或无隔离层位置，整笔拒绝（不扣料、不铺填）",
                details={"profile_id": profile_id, "rect": rect,
                         "batch_id": batch_id, "purpose": purpose,
                         "violating_regions": vregions,
                         "rule": "填料必须铺设在隔离料层之上；隔离料只能先铺在裸露原剥取面"},
            )

    # 所需体积 = 面积 × 厚度，一次扣足。
    area = rect_area(rect)
    volume = area * thickness
    if volume > MAX_VOLUME_MM3:
        raise ApiError(400, "volume_out_of_range",
                       f"本次铺填体积 {volume} mm³ 超出持久化整数上限 "
                       f"{MAX_VOLUME_MM3}；请减小矩形或厚度")
    available = int(batch["available_volume_mm3"])
    if volume > available:
        raise ApiError(
            409, "backfill_batch_volume_insufficient",
            f"批次 {batch_id} 可用体积不足：本次需扣 {volume} mm³"
            f"（面积 {area} mm² × 厚度 {thickness} mm），当前可用 {available} mm³；"
            "整笔拒绝，现场与料库均不变动",
            details={"batch_id": batch_id, "purpose": purpose,
                     "area_mm2": area, "thickness_mm": thickness,
                     "required_volume_mm3": volume,
                     "available_volume_mm3": available,
                     "shortfall_mm3": volume - available},
        )

    # ---- 全部校验通过：同事务落库（dispatch 另有 SAVEPOINT 兜底） ----
    now = now_iso()
    op_seq = conn.execute(
        "SELECT COALESCE(MAX(op_seq),0)+1 FROM backfill_ops WHERE profile_id=?",
        (profile_id,)).fetchone()[0]
    op_id = "BF-" + uuid.uuid4().hex

    for c in scope_cells:  # 内存栈追加，用于受理快照分区
        c["layers"].append({"batch_id": batch_id, "purpose": purpose,
                            "thickness_mm": thickness})
    regions = bf_regions(scope_cells, batches)

    conn.execute(
        "UPDATE backfill_batches SET available_volume_mm3=available_volume_mm3-?, "
        "on_site_volume_mm3=on_site_volume_mm3+? WHERE batch_id=?",
        (volume, volume, batch_id))
    if conn.execute("SELECT changes()").fetchone()[0] != 1:
        raise ApiError(409, "backfill_batch_not_available",
                       f"批次 {batch_id} 余额在受理时发生变化")

    document = {
        "op_id": op_id,
        "profile_id": profile_id,
        "op_seq": int(op_seq),
        "kind": BF_KIND_PLACE,
        "kind_cn": BF_KIND_CN[BF_KIND_PLACE],
        "rect": rect,
        "batch_id": batch_id,
        "purpose": purpose,
        "purpose_cn": BF_PURPOSE_CN[purpose],
        "thickness_mm": thickness,
        "area_mm2": area,
        "total_volume_mm3": volume,
        "crossed_receipt_ids": receipt_ids,
        "note": note,
        "req_id": req_id,
        "created_at": now,
        "lines": [{
            "seq": 1, "batch_id": batch_id, "purpose": purpose,
            "volume_mm3": volume, "disposition": BF_DISP_PLACED,
        }],
        "regions_after": regions,
        "balance_after": bf_batch_to_dict(get_bf_batch_row(conn, batch_id)),
    }
    _bf_insert_op(
        conn, op_id=op_id, profile_id=profile_id, op_seq=op_seq,
        kind=BF_KIND_PLACE, rect=rect, batch_id=batch_id,
        thickness_mm=thickness, retain_mm=None, total_volume=volume,
        receipt_ids=receipt_ids, document=document, note=note, req_id=req_id,
        now=now, lines=document["lines"],
        ledger=[{"batch_id": batch_id, "d_available": -volume,
                "d_on_site": volume, "d_scrapped": 0}],
    )
    return 201, {"operation": document,
                 "batch": bf_batch_to_dict(get_bf_batch_row(conn, batch_id))}


# ---- 揭开 -------------------------------------------------------------------

def action_uncover_backfill(conn: sqlite3.Connection, body: dict):
    profile_id, rect, extractions, ops, batches = _bf_load_scope(conn, body)
    retain_raw = None
    for _k in ("retain_thickness_mm", "retain_thickness", "retain",
               "target_thickness_mm", "target_thickness",
               "keep_thickness_mm", "keep_thickness", "keep",
               "final_thickness_mm", "final_thickness"):
        if body.get(_k) is not None:
            retain_raw = body[_k]
            break
    retain = bf_parse_thickness(retain_raw, "retain_thickness_mm",
                                allow_zero=True)
    note = _bf_note(body)
    req_id = body.get("req_id") or ""

    cells = bf_build_cells(extractions, [o["rect"] for o in ops], extra_rects=[rect])
    bf_replay(cells, ops, batches)
    scope_cells = _bf_scope_cells(cells, rect)
    if sum(c["area"] for c in scope_cells) != rect_area(rect):
        raise ApiError(500, "geometry_partition_error",
                       "揭开范围压缩分区面积之和与矩形面积不一致")

    receipt_ids = _bf_ensure_scope_extracted(profile_id, rect, scope_cells)

    # 逐单元判定原有厚度与隔离层完整性，同时按实际截切计算各批次揭出体积。
    too_thick_cells = []      # 原厚 < 保留值
    split_iso_cells = []      # 0 < T < 隔离层厚
    plans = []                # (cell, post_layers, removed_segments)
    removed_by_batch = {}
    total_removed = 0

    for c in scope_cells:
        layers = c["layers"]
        current_h = sum(int(s["thickness_mm"]) for s in layers)
        if current_h < retain:
            c["_violation"] = current_h
            too_thick_cells.append(c)
            continue
        iso_thickness = 0
        if layers and layers[0]["purpose"] == BF_PURPOSE_ISOLATION:
            iso_thickness = int(layers[0]["thickness_mm"])
        if 0 < retain < iso_thickness:
            c["_violation"] = iso_thickness
            split_iso_cells.append(c)
            continue

        kept = 0
        post = []
        removed_segs = []
        for seg in layers:
            seg_t = int(seg["thickness_mm"])
            keep = min(seg_t, max(0, retain - kept))
            removed_t = seg_t - keep
            if removed_t > 0:
                vol = removed_t * c["area"]
                removed_segs.append({
                    "batch_id": seg["batch_id"],
                    "purpose": seg["purpose"],
                    "thickness_removed_mm": removed_t,
                    "volume_mm3": vol,
                })
                removed_by_batch[seg["batch_id"]] = \
                    removed_by_batch.get(seg["batch_id"], 0) + vol
                total_removed += vol
            if keep > 0:
                post.append({"batch_id": seg["batch_id"],
                             "purpose": seg["purpose"], "thickness_mm": keep})
            kept += keep
        c["_removed_sig"] = (c["receipt_id"],
                             tuple((s["batch_id"], s["purpose"],
                                    s["thickness_removed_mm"]) for s in removed_segs))
        plans.append((c, post, removed_segs))

    if too_thick_cells:
        runs = merge_cells(too_thick_cells, lambda c: c["_violation"])
        vregions = [{
            "rect": run_rect(run),
            "current_total_thickness_mm": run["label"],
            "requested_retain_thickness_mm": retain,
        } for run in runs]
        raise ApiError(
            422, "uncover_retain_exceeds_thickness",
            "揭开要求作业后统一保留的总厚度不得超过范围内每处的原有厚度；"
            "存在原有厚度不足的位置，整笔拒绝（别处也不先揭开或入账）",
            details={"profile_id": profile_id, "rect": rect,
                     "retain_thickness_mm": retain,
                     "violating_regions": vregions},
        )

    if split_iso_cells:
        runs = merge_cells(split_iso_cells, lambda c: c["_violation"])
        vregions = [{
            "rect": run_rect(run),
            "isolation_layer_thickness_mm": run["label"],
            "requested_retain_thickness_mm": retain,
            "rule": "任一点只能保留完整隔离层（保留总厚 ≥ 隔离层厚）或把隔离层"
                    "一并取走（保留总厚 = 0）；不得把隔离层切薄",
        } for run in runs]
        raise ApiError(
            422, "isolation_layer_cannot_be_split",
            "揭开截切会把某点的完整隔离层切成不完整的内层：只允许揭掉部分填料，"
            "或在该点把隔离层一并取走（保留厚度降到 0）；整笔拒绝",
            details={"profile_id": profile_id, "rect": rect,
                     "retain_thickness_mm": retain,
                     "violating_regions": vregions},
        )

    if total_removed <= 0:
        raise ApiError(
            422, "nothing_to_uncover",
            "本次揭开没有实际揭出任何材料：范围内每处原有总厚度都等于要求保留的"
            "统一总厚度；请降低保留厚度后再办理",
            details={"profile_id": profile_id, "rect": rect,
                     "retain_thickness_mm": retain,
                     "current_total_thickness_mm": retain},
        )

    # 逐原批次明细：可复用记回原批次可用量，其余计报废。
    batch_details = []
    for seq, bid in enumerate(sorted(removed_by_batch), start=1):
        vol = int(removed_by_batch[bid])
        brow = batches[bid]
        reusable = bool(brow["reusable"])
        disposition = BF_DISP_RETURNED if reusable else BF_DISP_SCRAPPED
        batch_details.append({
            "seq": seq,
            "batch_id": bid,
            "purpose": brow["purpose"],
            "purpose_cn": BF_PURPOSE_CN[brow["purpose"]],
            "reusable": reusable,
            "removed_volume_mm3": vol,
            "disposition": disposition,
            "returned_volume_mm3": vol if reusable else 0,
            "scrapped_volume_mm3": 0 if reusable else vol,
        })

    # 应用揭后栈（快照区域）。
    for c, post, _removed in plans:
        c["layers"] = post
    post_regions = bf_regions(scope_cells, batches)

    removed_cells = [c for c, _post, rs in plans if rs]
    removed_regions = []
    for run in merge_cells(removed_cells, lambda c: c["_removed_sig"]):
        rid, sig = run["label"]
        rrect = run_rect(run)
        rarea = rect_area(rrect)
        rlayers = []
        by_batch = {}
        for i, (bid, purpose, removed_t) in enumerate(sig, start=1):
            vol = removed_t * rarea
            rlayers.append({
                "seq": i, "batch_id": bid, "purpose": purpose,
                "purpose_cn": BF_PURPOSE_CN.get(purpose, purpose),
                "thickness_removed_mm": removed_t, "volume_mm3": vol,
            })
            by_batch[bid] = by_batch.get(bid, 0) + vol
        removed_regions.append({
            "rect": rrect,
            "receipt_id": rid,
            "removed_layers": rlayers,
            "removed_volume_by_batch_mm3": by_batch,
            "removed_volume_mm3": sum(by_batch.values()),
        })
    removed_regions.sort(key=lambda g: (g["rect"]["y0"], g["rect"]["x0"]))

    # ---- 同事务更新料库余额、作业、明细与台账 ----
    now = now_iso()
    op_seq = conn.execute(
        "SELECT COALESCE(MAX(op_seq),0)+1 FROM backfill_ops WHERE profile_id=?",
        (profile_id,)).fetchone()[0]
    op_id = "BF-" + uuid.uuid4().hex

    ledger = []
    lines = []
    for d in batch_details:
        bid, vol = d["batch_id"], d["removed_volume_mm3"]
        if d["disposition"] == BF_DISP_RETURNED:
            conn.execute(
                "UPDATE backfill_batches SET on_site_volume_mm3=on_site_volume_mm3-?, "
                "available_volume_mm3=available_volume_mm3+? WHERE batch_id=?",
                (vol, vol, bid))
            ledger.append({"batch_id": bid, "d_available": vol,
                           "d_on_site": -vol, "d_scrapped": 0})
        else:
            conn.execute(
                "UPDATE backfill_batches SET on_site_volume_mm3=on_site_volume_mm3-?, "
                "scrapped_volume_mm3=scrapped_volume_mm3+? WHERE batch_id=?",
                (vol, vol, bid))
            ledger.append({"batch_id": bid, "d_available": 0,
                           "d_on_site": -vol, "d_scrapped": vol})
        if conn.execute("SELECT changes()").fetchone()[0] != 1:
            raise ApiError(409, "backfill_batch_not_available",
                           f"批次 {bid} 余额在受理时发生变化")
        lines.append({"seq": d["seq"], "batch_id": bid, "purpose": d["purpose"],
                      "volume_mm3": vol, "disposition": d["disposition"]})

    balances_after = {
        d["batch_id"]: bf_batch_to_dict(get_bf_batch_row(conn, d["batch_id"]))
        for d in batch_details
    }
    document = {
        "op_id": op_id,
        "profile_id": profile_id,
        "op_seq": int(op_seq),
        "kind": BF_KIND_UNCOVER,
        "kind_cn": BF_KIND_CN[BF_KIND_UNCOVER],
        "rect": rect,
        "retain_thickness_mm": retain,
        "area_mm2": rect_area(rect),
        "total_removed_volume_mm3": total_removed,
        "crossed_receipt_ids": receipt_ids,
        "note": note,
        "req_id": req_id,
        "created_at": now,
        "batch_details": batch_details,
        "lines": lines,
        "removed_regions": removed_regions,
        "regions_after": post_regions,
        "balances_after": balances_after,
        "accounting": {
            "rule": "按各层段实际揭除厚度×原子单元面积归集到原铺填批次；"
                    "可复用批次记回原批次可用量，不可复用计报废",
            "returned_volume_mm3": sum(d["returned_volume_mm3"] for d in batch_details),
            "scrapped_volume_mm3": sum(d["scrapped_volume_mm3"] for d in batch_details),
        },
    }
    _bf_insert_op(
        conn, op_id=op_id, profile_id=profile_id, op_seq=op_seq,
        kind=BF_KIND_UNCOVER, rect=rect, batch_id=None,
        thickness_mm=None, retain_mm=retain, total_volume=total_removed,
        receipt_ids=receipt_ids, document=document, note=note, req_id=req_id,
        now=now, lines=lines, ledger=ledger,
    )
    return 201, {"operation": document, "batches": balances_after}


# ---- 查询：领班按矩形查当前层状现场 ------------------------------------------

def build_bf_query(conn: sqlite3.Connection, profile_id: str, qrect):
    prof = get_profile_row(conn, profile_id)
    if prof is None:
        raise ApiError(404, "profile_not_found", f"剖面 {profile_id} 不存在")
    prof_rect = {"x0": prof["x0"], "y0": prof["y0"],
                 "x1": prof["x1"], "y1": prof["y1"]}
    if qrect is None:
        qrect = dict(prof_rect)
    elif not rect_contains(prof_rect, qrect):
        raise ApiError(400, "query_rect_outside_profile",
                       "查询范围必须位于剖面固定边界内（缺省查询整个剖面）",
                       details={"profile_bounds": prof_rect})

    ex_rows = conn.execute(
        "SELECT receipt_id,x0,y0,x1,y1 FROM extractions WHERE profile_id=? "
        "ORDER BY created_at, receipt_id", (profile_id,)).fetchall()
    extractions = [{"receipt_id": r["receipt_id"],
                    "rect": extraction_rect_from_row(r)} for r in ex_rows]
    op_rows = conn.execute(
        "SELECT * FROM backfill_ops WHERE profile_id=? ORDER BY op_seq",
        (profile_id,)).fetchall()
    ops = [bf_op_kernel_row(r) for r in op_rows]
    batch_rows = conn.execute("SELECT * FROM backfill_batches ORDER BY batch_id").fetchall()
    batches = {r["batch_id"]: r for r in batch_rows}

    cells = bf_build_cells(extractions, [o["rect"] for o in ops], extra_rects=[qrect])
    bf_replay(cells, ops, batches)
    scope_cells = _bf_scope_cells(cells, qrect)
    regions = bf_regions(scope_cells, batches)

    volume_by_batch = {}
    area_within = 0
    receipt_ids = set()
    for c in scope_cells:
        if c["receipt_id"] is not None:
            area_within += c["area"]
            receipt_ids.add(c["receipt_id"])
        for seg in c["layers"]:
            v = int(seg["thickness_mm"]) * c["area"]
            volume_by_batch[seg["batch_id"]] = \
                volume_by_batch.get(seg["batch_id"], 0) + v

    batch_volumes = []
    for bid in sorted(volume_by_batch):
        brow = batches.get(bid)
        batch_volumes.append({
            "batch_id": bid,
            "purpose": brow["purpose"] if brow is not None else None,
            "purpose_cn": BF_PURPOSE_CN.get(brow["purpose"]) if brow is not None else None,
            "reusable": bool(brow["reusable"]) if brow is not None else None,
            "on_site_volume_in_range_mm3": int(volume_by_batch[bid]),
        })

    range_area = rect_area(qrect)
    partition_area = sum(rect_area(r["rect"]) for r in regions)
    return {
        "service": SERVICE_NAME,
        "subsystem": "protective-backfill",
        "profile_id": profile_id,
        "range": qrect,
        "half_open": True,
        "thickness_origin": "原剥取面（剥取回执矩形并集）为厚度零点，向外量整数毫米",
        "generated_at": now_iso(),
        "rule": "regions 为坐标压缩后按「回执+从内到外层栈」合并的完整分区；"
                "layers 按从内到外顺序给出当前各层批次、用途与剩余厚度；"
                "体积按原子单元面积×层厚成块计算，不逐毫米展开。",
        "regions": regions,
        "crossed_receipt_ids": sorted(receipt_ids),
        "areas_mm2": {
            "range_mm2": range_area,
            "within_extraction_mm2": area_within,
            "outside_extraction_mm2": range_area - area_within,
            "partition_regions_sum_mm2": partition_area,
            "area_conserved": partition_area == range_area,
        },
        "volume_by_batch_mm3": batch_volumes,
        "volume_total_mm3": sum(volume_by_batch.values()),
    }


# ---- 查询：料库台账与作业单据 -----------------------------------------------

def list_bf_batches(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT * FROM backfill_batches ORDER BY created_at, batch_id").fetchall()
    batches = [bf_batch_to_dict(r) for r in rows]
    totals = {
        "batch_count": len(batches),
        "initial_volume_mm3": sum(b["initial_volume_mm3"] for b in batches),
        "available_volume_mm3": sum(b["available_volume_mm3"] for b in batches),
        "on_site_volume_mm3": sum(b["on_site_volume_mm3"] for b in batches),
        "scrapped_volume_mm3": sum(b["scrapped_volume_mm3"] for b in batches),
        "all_conservation_ok": all(b["conservation"]["ok"] for b in batches),
    }
    return {"batches": batches, "totals": totals}


def get_bf_batch_detail(conn: sqlite3.Connection, batch_id: str) -> dict:
    row = get_bf_batch_row(conn, batch_id)
    if row is None:
        raise ApiError(404, "backfill_batch_not_found", f"料库批次 {batch_id} 不存在")
    mv_rows = conn.execute(
        """SELECT l.ledger_id, l.op_id, l.delta_available_mm3,
                  l.delta_on_site_mm3, l.delta_scrapped_mm3, l.created_at,
                  o.kind AS op_kind, o.profile_id, o.op_seq,
                  o.x0 AS ox0, o.y0 AS oy0, o.x1 AS ox1, o.y1 AS oy1,
                  o.total_volume_mm3 AS op_total_volume
           FROM backfill_ledger l
           JOIN backfill_ops o ON o.op_id = l.op_id
           WHERE l.batch_id=? ORDER BY l.ledger_id DESC""",
        (batch_id,)).fetchall()
    movements = [{
        "ledger_id": r["ledger_id"],
        "op_id": r["op_id"],
        "kind": r["op_kind"],
        "kind_cn": BF_KIND_CN[r["op_kind"]],
        "profile_id": r["profile_id"],
        "op_seq": r["op_seq"],
        "rect": {"x0": r["ox0"], "y0": r["oy0"], "x1": r["ox1"], "y1": r["oy1"]},
        "op_total_volume_mm3": int(r["op_total_volume"]),
        "delta_available_mm3": int(r["delta_available_mm3"]),
        "delta_on_site_mm3": int(r["delta_on_site_mm3"]),
        "delta_scrapped_mm3": int(r["delta_scrapped_mm3"]),
        "created_at": r["created_at"],
    } for r in mv_rows]
    return {"batch": bf_batch_to_dict(row), "movements": movements}


def list_bf_operations(conn: sqlite3.Connection, profile_id: str = None) -> dict:
    if profile_id is not None:
        rows = conn.execute(
            "SELECT * FROM backfill_ops WHERE profile_id=? ORDER BY op_seq",
            (profile_id,)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM backfill_ops ORDER BY created_at, op_id").fetchall()
    operations = []
    for r in rows:
        operations.append({
            "op_id": r["op_id"],
            "profile_id": r["profile_id"],
            "op_seq": int(r["op_seq"]),
            "kind": r["kind"],
            "kind_cn": BF_KIND_CN[r["kind"]],
            "rect": {"x0": r["x0"], "y0": r["y0"], "x1": r["x1"], "y1": r["y1"]},
            "batch_id": r["batch_id"],
            "thickness_mm": r["thickness_mm"],
            "retain_thickness_mm": r["retain_thickness_mm"],
            "total_volume_mm3": int(r["total_volume_mm3"]),
            "crossed_receipt_ids": json.loads(r["crossed_receipts_json"]),
            "note": r["note"],
            "req_id": r["req_id"],
            "created_at": r["created_at"],
        })
    return {"operations": operations}


def get_bf_operation(conn: sqlite3.Connection, op_id: str) -> dict:
    row = conn.execute("SELECT * FROM backfill_ops WHERE op_id=?",
                       (op_id,)).fetchone()
    if row is None:
        raise ApiError(404, "backfill_operation_not_found",
                       f"回填作业 {op_id} 不存在")
    return {"operation": json.loads(row["document_json"])}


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
                            "POST /api/date-samples",
                            "GET  /api/date-samples?profile_id=<id>",
                            "GET  /api/date-samples/<sample_id>",
                            "POST /api/date-samples/<sample_id>/date-result",
                            "POST /api/date-catalogs",
                            "GET  /api/date-catalogs?profile_id=<id>",
                            "GET  /api/date-catalogs/<catalog_id>",
                            "GET  /api/profiles/<profile_id>/date-samples",
                            "GET  /api/profiles/<profile_id>/date-catalogs",
                            "POST /api/backfill/batches",
                            "GET  /api/backfill/batches",
                            "GET  /api/backfill/batches/<batch_id>",
                            "POST /api/backfill/placements (alias /place,/lay)",
                            "POST /api/backfill/uncovers (alias /uncover)",
                            "GET  /api/backfill/query?profile_id=<id>&x0=&y0=&x1=&y1=",
                            "GET  /api/backfill/operations?profile_id=<id>",
                            "GET  /api/backfill/operations/<op_id>",
                            "GET  /api/profiles/<profile_id>/backfill[ /query][?rect]",
                            "GET  /api/profiles/<profile_id>/backfill/operations/<op_id>",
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

                # ---- 剖面年代编目查询 ----
                if path == "/api/date-samples":
                    pid = qs.get("profile_id", [None])[0]
                    self.send_json(200, {"samples": load_date_samples(conn, pid)})
                    return

                if path.startswith("/api/date-samples/"):
                    sid = path[len("/api/date-samples/"):].strip("/")
                    if not sid or "/" in sid:
                        raise ApiError(404, "not_found", f"路径 {path} 不存在")
                    self.send_json(200, get_date_sample_detail(conn, sid))
                    return

                if path == "/api/date-catalogs":
                    pid = qs.get("profile_id", [None])[0]
                    self.send_json(200, {"catalogs": list_date_catalogs(conn, pid)})
                    return

                if path.startswith("/api/date-catalogs/"):
                    cid = path[len("/api/date-catalogs/"):].strip("/")
                    if not cid or "/" in cid:
                        raise ApiError(404, "not_found", f"路径 {path} 不存在")
                    doc = get_date_catalog_document(conn, cid)
                    self.send_json(200, {"catalog": doc})
                    return

                # ---- 保护性回填子系统查询 ----
                if path == "/api/backfill/batches":
                    self.send_json(200, list_bf_batches(conn))
                    return

                if path.startswith("/api/backfill/batches/"):
                    bid = path[len("/api/backfill/batches/"):].strip("/")
                    if not bid or "/" in bid:
                        raise ApiError(404, "not_found", f"路径 {path} 不存在")
                    self.send_json(200, get_bf_batch_detail(conn, bid))
                    return

                if path == "/api/backfill/operations":
                    pid = qs.get("profile_id", [None])[0]
                    self.send_json(200, list_bf_operations(conn, pid))
                    return

                if path.startswith("/api/backfill/operations/"):
                    oid = path[len("/api/backfill/operations/"):].strip("/")
                    if not oid or "/" in oid:
                        raise ApiError(404, "not_found", f"路径 {path} 不存在")
                    self.send_json(200, get_bf_operation(conn, oid))
                    return

                if path == "/api/backfill/query":
                    pid = qs.get("profile_id", [None])[0]
                    if not pid:
                        raise ApiError(400, "missing_field",
                                       "回填层状查询必须提供 profile_id 查询参数")
                    qrect = parse_rect_from_query(qs)
                    self.send_json(200, build_bf_query(conn, pid, qrect))
                    return

                if path.startswith("/api/backfill/"):
                    raise ApiError(404, "not_found", f"路径 {path} 不存在")

                # 剖面作用域别名，与 /api/profiles/<pid>/query 等既有风格一致：
                #   GET /api/profiles/<pid>/backfill[?rect...]
                #   GET /api/profiles/<pid>/backfill/operations
                #   GET /api/profiles/<pid>/backfill/operations/<op_id>
                if path.startswith("/api/profiles/") and "/backfill" in path:
                    rest = path[len("/api/profiles/"):].strip("/")
                    parts = [p for p in rest.split("/") if p != ""]
                    if len(parts) == 2 and parts[1] == "backfill":
                        qrect = parse_rect_from_query(qs)
                        self.send_json(200, build_bf_query(conn, parts[0], qrect))
                        return
                    if len(parts) == 3 and parts[1] == "backfill" \
                            and parts[2] == "query":
                        qrect = parse_rect_from_query(qs)
                        self.send_json(200, build_bf_query(conn, parts[0], qrect))
                        return
                    if len(parts) == 3 and parts[1] == "backfill" \
                            and parts[2] == "operations":
                        self.send_json(200, list_bf_operations(conn, parts[0]))
                        return
                    if len(parts) == 4 and parts[1] == "backfill" \
                            and parts[2] == "operations":
                        self.send_json(200, get_bf_operation(conn, parts[3]))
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
                    if len(parts) == 2 and parts[1] == "date-samples":
                        self.send_json(200, {"samples": load_date_samples(conn, parts[0])})
                        return
                    if len(parts) == 2 and parts[1] == "date-catalogs":
                        self.send_json(200, {"catalogs": list_date_catalogs(conn, parts[0])})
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

            # ---- 剖面年代编目写接口 ----
            if path == "/api/date-samples":
                self.dispatch_write(action_register_date_sample, body)
                return
            if path == "/api/date-catalogs":
                self.dispatch_write(action_issue_date_catalog, body)
                return

            date_sample_prefix = "/api/date-samples/"
            if path.startswith(date_sample_prefix):
                rest = path[len(date_sample_prefix):].strip("/")
                segs = rest.split("/")
                if len(segs) == 2 and segs[1] in (
                        "date-result", "measurement", "dating", "intervals"):
                    sample_id = segs[0]
                    self.dispatch_write(
                        lambda c, b: action_correct_date_result(c, sample_id, b), body)
                    return

            # ---- 保护性回填子系统写接口 ----
            if path == "/api/backfill/batches":
                self.dispatch_write(action_register_bf_batch, body)
                return
            if path in ("/api/backfill/placements", "/api/backfill/place",
                        "/api/backfill/lay"):
                self.dispatch_write(action_place_backfill, body)
                return
            if path in ("/api/backfill/uncovers", "/api/backfill/uncover"):
                self.dispatch_write(action_uncover_backfill, body)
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
