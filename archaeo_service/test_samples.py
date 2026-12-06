#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
土样检测送样子系统自动化测试（标准库 unittest，亦可被 pytest 收集）。

运行：
    cd /workspace/archaeo_service
    python3 -m unittest test_samples -v
    # 或连同既有服务测试一起：
    python3 -m unittest discover -v

测试分 9 组：
  1. TestMinCostFlowUnit      流内核小网络数值
  2. TestBruteForceOracle     用独立的整数分配穷举 oracle 交叉验证最小保证值
  3. TestIntakeApi            入库校验、回执唯一、盒号永不复用、幂等
  4. TestOperationApi         守恒、整笔拒绝无部分状态、剖面一致、锁定盒不可投入
  5. TestOrderLockRules       锁定判定（确定性分装/混合歧义/容量边界）、拒绝明细
  6. TestOrderLifecycle       撤回释放、交接离库、状态互斥、查询名单与状态
  7. TestSampleIdempotency    新接口的 req_id 回放/异内容冲突
  8. TestSampleConcurrency    锁单/混合分装并发按完整受理顺序生效
  9. TestSampleRestart        真实子进程重启后继续办理
"""

import json
import os
import random
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server  # noqa: E402
from test_service import ServerHarness, http_call, new_req_id, rect  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")


# ---------------------------------------------------------------------------
# 测试辅助：造一张「有证据 -> 可剥取」的回执
# ---------------------------------------------------------------------------

def make_receipt(h, pid="P1", bounds=(0, 0, 200, 200), cover=(0, 0, 200, 200),
                 batch="B1", tag=None):
    """建剖面 + 同批次左右影像并核验 + 剥取，返回 receipt_id。"""
    tag = tag or pid
    st, b = h.call("POST", "/api/profiles",
                   {"req_id": new_req_id(), "profile_id": pid, "bounds": rect(*bounds)})
    assert st == 201, b
    for iid, direction in ((f"L-{tag}", "L"), (f"R-{tag}", "R")):
        st, b = h.call("POST", "/api/images", {
            "req_id": new_req_id(), "image_id": iid, "profile_id": pid,
            "batch": batch, "direction": direction, "rect": rect(*cover)})
        assert st == 201, b
        st, b = h.call("POST", f"/api/images/{iid}/verify", {"req_id": new_req_id()})
        assert st == 200, b
    st, b = h.call("POST", "/api/extractions", {
        "req_id": new_req_id(), "profile_id": pid, "rect": rect(*cover)})
    assert st == 201, b
    return b["receipt"]["receipt_id"]


def intake(h, receipt_id, box_id, weight, min_reserve=0, pid=None, req_id=None):
    body = {"req_id": req_id or new_req_id(), "receipt_id": receipt_id,
            "box_id": box_id, "net_weight_mg": weight, "min_reserve_mg": min_reserve}
    return h.call("POST", "/api/sample-intakes", body)


def add_tile_receipt(h, pid, tag, batch, tile):
    """在已存在剖面上，于互不重叠的 tile 内登记同批次左右影像、核验并剥取，
    返回 receipt_id。多张回执共用同一剖面时必须使用互不重叠的 tile
    （既有服务规定影像登记覆盖不得与已取范围正面积重叠、剥取矩形互不重叠）。"""
    for iid, direction in ((f"L-{tag}", "L"), (f"R-{tag}", "R")):
        st, b = h.call("POST", "/api/images", {
            "req_id": new_req_id(), "image_id": iid, "profile_id": pid,
            "batch": batch, "direction": direction, "rect": tile})
        assert st == 201, b
        st, b = h.call("POST", f"/api/images/{iid}/verify", {"req_id": new_req_id()})
        assert st == 200, b
    st, b = h.call("POST", "/api/extractions", {
        "req_id": new_req_id(), "profile_id": pid, "rect": tile})
    assert st == 201, b
    return b["receipt"]["receipt_id"]


def operate(h, inputs, outputs, pid="P1", req_id=None, extra=None):
    body = {"req_id": req_id or new_req_id(), "inputs": list(inputs),
            "outputs": [{"box_id": bid, "weight_mg": w} for bid, w in outputs]}
    if pid is not None:
        body["profile_id"] = pid
    if extra:
        body.update(extra)
    return h.call("POST", "/api/sample-operations", body)


def lock_order(h, pid, box_ids, req_id=None, note=None):
    body = {"req_id": req_id or new_req_id(), "profile_id": pid, "box_ids": list(box_ids)}
    if note is not None:
        body["note"] = note
    return h.call("POST", "/api/test-orders", body)


def reserve_query(h, pid="P1"):
    return h.call("GET", f"/api/profiles/{pid}/sample-reserves")


def engine_guarantees(h, pid, free_ids):
    """直接调用服务端流引擎（独立于 HTTP 序列化），返回 receipt_id -> g。"""
    conn = server.connect_db(h.db_path)
    try:
        rows = server.compute_reserve_guarantees(conn, pid, list(free_ids))
        return {r["receipt_id"]: r["guaranteed_min_mg"] for r in rows}, rows
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 独立穷举 oracle：对极小历史枚举全部整数来源分配，求每张回执在 F 中的最小质量
# ---------------------------------------------------------------------------

def enum_row_compositions(total, caps):
    """所有和为 total、各分量 0<=x_r<=caps[r] 的整数元组。"""
    if len(caps) == 1:
        if 0 <= total <= caps[0]:
            yield (total,)
        return
    for x in range(min(total, caps[0]) + 1):
        for rest in enum_row_compositions(total - x, caps[1:]):
            yield (x,) + rest


def enum_transport(row_sums, col_sums):
    """枚举整数运输矩阵：行和=row_sums（产出盒净重），列和=col_sums（各回执投入总量）。"""
    n = len(row_sums)

    def rec(i, cols):
        if i == n:
            if all(c == 0 for c in cols):
                yield []
            return
        for comp in enum_row_compositions(row_sums[i], cols):
            new_cols = [cols[r] - comp[r] for r in range(len(cols))]
            if any(c < 0 for c in new_cols):
                continue
            for tail in rec(i + 1, new_cols):
                yield [list(comp)] + tail

    yield from rec(0, list(col_sums))


def brute_force_minima(intakes, ops_in_order, free_box_ids):
    """
    intakes: [{"receipt_id","box_id","weight_mg"}]
    ops_in_order: [{"inputs":[box_id...], "outputs":[{"box_id","weight_mg"}...]}]
    free_box_ids: 计入留样的终端盒集合
    返回 {receipt_id: 穷举得到的最小 R 在 F 中质量}。
    """
    receipt_ids = [it["receipt_id"] for it in intakes]
    ridx = {r: i for i, r in enumerate(receipt_ids)}
    nR = len(receipt_ids)
    free_set = set(free_box_ids)

    state = {}          # box_id -> 各回执质量元组
    alive = set()
    for it in intakes:
        vec = [0] * nR
        vec[ridx[it["receipt_id"]]] = int(it["weight_mg"])
        state[it["box_id"]] = tuple(vec)
        alive.add(it["box_id"])

    minima = {r: sum(it["weight_mg"] for it in intakes
                     if it["receipt_id"] == r) for r in receipt_ids}

    def walk(oi, state, alive):
        if oi == len(ops_in_order):
            totals = [0] * nR
            for bid in alive:
                if bid in free_set:
                    for r in range(nR):
                        totals[r] += state[bid][r]
            for r, rid in enumerate(receipt_ids):
                minima[rid] = min(minima[rid], totals[r])
            return
        op = ops_in_order[oi]
        in_ids = op["inputs"]
        out = [(o["box_id"], int(o["weight_mg"])) for o in op["outputs"]]
        col_totals = [sum(state[b][r] for b in in_ids) for r in range(nR)]
        row_sums = [w for _, w in out]
        for matrix in enum_transport(row_sums, col_totals):
            new_state = dict(state)
            for j, (bid, _w) in enumerate(out):
                new_state[bid] = tuple(matrix[j])
            new_alive = set(alive)
            for b in in_ids:
                new_alive.discard(b)
            for bid, _w in out:
                new_alive.add(bid)
            walk(oi + 1, new_state, new_alive)

    walk(0, state, alive)
    return minima


# ---------------------------------------------------------------------------
# 1. 流内核单元测试
# ---------------------------------------------------------------------------

class TestMinCostFlowUnit(unittest.TestCase):
    def test_simple_two_terminal_choice(self):
        # 来源 10 在盒 B；经操作节点 O 后两个终端 C(cap4,cost0) 与 F(cap6,cost1)。
        # 最小费用流送 10：先走 C 4 单位费用 0，再走 F 6 单位费用 1 -> cost 6。
        S, T, B, O, C, F = 0, 1, 2, 3, 4, 5
        mcf = server.MinCostFlow(6)
        mcf.add_edge(S, B, 10, 0)
        mcf.add_edge(B, O, 10, 0)
        mcf.add_edge(O, C, 4, 0)
        mcf.add_edge(O, F, 6, 0)
        mcf.add_edge(C, T, 4, 0)   # 已承诺盒费用 0
        mcf.add_edge(F, T, 6, 1)   # 自由盒每 mg 费用 1
        cost, flowed = mcf.min_cost_flow(S, T, 10)
        self.assertEqual(flowed, 10)
        self.assertEqual(cost, 6)

    def test_large_capacities_augment_in_chunks(self):
        # 大毫克数也只按瓶颈成块增广，结果与逐毫克无关。
        mcf = server.MinCostFlow(4)
        S, T, B, F = 0, 1, 2, 3
        mcf.add_edge(S, B, 10 ** 12, 0)
        mcf.add_edge(B, F, 10 ** 12, 0)
        mcf.add_edge(F, T, 10 ** 12, 1)
        cost, flowed = mcf.min_cost_flow(S, T, 10 ** 12)
        self.assertEqual(flowed, 10 ** 12)
        self.assertEqual(cost, 10 ** 12)


# ---------------------------------------------------------------------------
# 2. 穷举 oracle 交叉验证（真实 HTTP 历史 + 直接调引擎）
# ---------------------------------------------------------------------------

class TestBruteForceOracle(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()

    def tearDown(self):
        self.h.stop()

    def _build_scenario_a(self):
        """单回执纯来源分装：R W=6, B0 -> N1=2, N2=4。"""
        rid = make_receipt(self.h, pid="PA", tag="A")
        st, b = intake(self.h, rid, "A0", 6, min_reserve=0)
        self.assertEqual(st, 201, b)
        st, b = operate(self.h, ["A0"], [("AN1", 2), ("AN2", 4)], pid="PA")
        self.assertEqual(st, 201, b)
        intakes = [{"receipt_id": rid, "box_id": "A0", "weight_mg": 6}]
        ops = [{"inputs": ["A0"], "outputs": [{"box_id": "AN1", "weight_mg": 2},
                                              {"box_id": "AN2", "weight_mg": 4}]}]
        return rid, intakes, ops

    def _build_scenario_b(self):
        """两回执混合 + 二次分装（来源分配真正不确定）：
        R1 W=4 (BB1) 取自 tile (0,0,100,100)，R2 W=4 (BB2) 取自 tile (100,0,200,100)；
        Op1 混合 -> BX=3, BY=5；Op2 分装 BX -> BP=1, BQ=2。终端 BP,BQ,BY。
        """
        pid = "PB"
        self.assertEqual(self.h.call("POST", "/api/profiles", {
            "req_id": new_req_id(), "profile_id": pid,
            "bounds": rect(0, 0, 400, 100)})[0], 201)
        r1 = add_tile_receipt(self.h, pid, "B1", "B1", rect(0, 0, 100, 100))
        r2 = add_tile_receipt(self.h, pid, "B2", "B2", rect(100, 0, 200, 100))
        st, b = intake(self.h, r1, "BB1", 4, 0)
        self.assertEqual(st, 201, b)
        st, b = intake(self.h, r2, "BB2", 4, 0)
        self.assertEqual(st, 201, b)
        st, b = operate(self.h, ["BB1", "BB2"], [("BX", 3), ("BY", 5)], pid="PB")
        self.assertEqual(st, 201, b)
        st, b = operate(self.h, ["BX"], [("BP", 1), ("BQ", 2)], pid="PB")
        self.assertEqual(st, 201, b)
        intakes = [
            {"receipt_id": r1, "box_id": "BB1", "weight_mg": 4},
            {"receipt_id": r2, "box_id": "BB2", "weight_mg": 4},
        ]
        ops = [
            {"inputs": ["BB1", "BB2"],
             "outputs": [{"box_id": "BX", "weight_mg": 3}, {"box_id": "BY", "weight_mg": 5}]},
            {"inputs": ["BX"],
             "outputs": [{"box_id": "BP", "weight_mg": 1}, {"box_id": "BQ", "weight_mg": 2}]},
        ]
        return [r1, r2], intakes, ops

    def _build_scenario_c(self):
        """三回执两阶段混合：R1=3(C1B), R2=3(C2B), R3=2(C3B)；
        Op1 C1B+C2B -> CX=2,CY=4；Op2 CY+C3B -> CD=5,CE=1。终端 CX,CD,CE。
        三张回执各占互不重叠的 200x200 tile。"""
        pid = "PC"
        self.assertEqual(self.h.call("POST", "/api/profiles",
                                     {"req_id": new_req_id(), "profile_id": pid,
                                      "bounds": rect(0, 0, 600, 200)})[0], 201)
        rids = []
        specs = [("C1", "C1", 3, rect(0, 0, 200, 200)),
                 ("C2", "C2", 3, rect(200, 0, 400, 200)),
                 ("C3", "C3", 2, rect(400, 0, 600, 200))]
        for tag, batch, w, tile in specs:
            rid = add_tile_receipt(self.h, pid, tag, batch, tile)
            rids.append(rid)
            self.assertEqual(intake(self.h, rid, f"{tag}B", w)[0], 201)
        self.assertEqual(operate(self.h, ["C1B", "C2B"], [("CX", 2), ("CY", 4)], pid=pid)[0], 201)
        self.assertEqual(operate(self.h, ["CY", "C3B"], [("CD", 5), ("CE", 1)], pid=pid)[0], 201)
        intakes = [{"receipt_id": rids[i], "box_id": f"{t}B", "weight_mg": w}
                   for i, (t, _b, w, _tile) in enumerate(specs)]
        ops = [
            {"inputs": ["C1B", "C2B"],
             "outputs": [{"box_id": "CX", "weight_mg": 2}, {"box_id": "CY", "weight_mg": 4}]},
            {"inputs": ["CY", "C3B"],
             "outputs": [{"box_id": "CD", "weight_mg": 5}, {"box_id": "CE", "weight_mg": 1}]},
        ]
        return rids, intakes, ops

    def _assert_engine_matches_oracle(self, pid, intakes, ops, free_sets):
        for free in free_sets:
            oracle = brute_force_minima(intakes, ops, free)
            engine, rows = engine_guarantees(self.h, pid, free)
            self.assertEqual(set(engine), set(oracle), (free, engine, oracle))
            for rid in oracle:
                self.assertEqual(engine[rid], oracle[rid],
                                 f"free={free} receipt={rid[:8]} engine={engine[rid]} "
                                 f"oracle={oracle[rid]} rows={rows}")

    def test_scenario_a_matches_exhaustive(self):
        rid, intakes, ops = self._build_scenario_a()
        self._assert_engine_matches_oracle("PA", intakes, ops, [
            ["AN1", "AN2"], ["AN2"], ["AN1"], []])
        # 手工确定性结论：纯来源分装，各盒质量固定
        g, _ = engine_guarantees(self.h, "PA", ["AN2"])
        self.assertEqual(g[rid], 4)
        g, _ = engine_guarantees(self.h, "PA", ["AN1"])
        self.assertEqual(g[rid], 2)

    def test_scenario_b_matches_exhaustive_and_hand_values(self):
        rids, intakes, ops = self._build_scenario_b()
        self._assert_engine_matches_oracle("PB", intakes, ops, [
            ["BP", "BQ", "BY"], ["BY"], ["BP", "BQ"], ["BP"], ["BQ"], []])
        # 手工推导（见模块注释）：锁 P,Q 后自由盒只有 Y -> 两回执保证量均为 1
        g, _ = engine_guarantees(self.h, "PB", ["BY"])
        self.assertEqual(g[rids[0]], 1)
        self.assertEqual(g[rids[1]], 1)
        # 锁 Y 后自由盒 P,Q（=X 的全部产出）-> 两回执都可被完全挪走，保证 0
        g, _ = engine_guarantees(self.h, "PB", ["BP", "BQ"])
        self.assertEqual(g[rids[0]], 0)
        self.assertEqual(g[rids[1]], 0)
        # 全部终端盒自由 -> 每个回执 W 全部可保证
        g, _ = engine_guarantees(self.h, "PB", ["BP", "BQ", "BY"])
        self.assertEqual(g[rids[0]], 4)
        self.assertEqual(g[rids[1]], 4)

    def test_scenario_c_matches_exhaustive(self):
        rids, intakes, ops = self._build_scenario_c()
        self._assert_engine_matches_oracle("PC", intakes, ops, [
            ["CX", "CD", "CE"], ["CD"], ["CE"], ["CX"], ["CX", "CE"], ["CD", "CE"], []])


# ---------------------------------------------------------------------------
# 3. 入库接口
# ---------------------------------------------------------------------------

class TestIntakeApi(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.rid = make_receipt(self.h, pid="P1")

    def tearDown(self):
        self.h.stop()

    def test_intake_success_and_listing(self):
        st, b = intake(self.h, self.rid, "BOX-001", 100, 30)
        self.assertEqual(st, 201, b)
        self.assertEqual(b["intake"]["net_weight_mg"], 100)
        self.assertEqual(b["intake"]["min_reserve_mg"], 30)
        self.assertEqual(b["box"]["status"], "active")
        self.assertEqual(b["box"]["origin"], "intake")
        st, b = self.h.call("GET", "/api/sample-intakes?profile_id=P1")
        self.assertEqual(st, 200)
        self.assertEqual(len(b["intakes"]), 1)
        self.assertEqual(b["intakes"][0]["box_id"], "BOX-001")
        st, b = self.h.call("GET", "/api/boxes/BOX-001")
        self.assertEqual(st, 200)
        self.assertEqual(b["box"]["source_receipt_id"], self.rid)

    def test_intake_validation(self):
        for bad_w in [0, -5, 1.5, "10", True, None]:
            st, b = intake(self.h, self.rid, f"BAD-W-{bad_w!r}", bad_w, 0)
            self.assertEqual(st, 400, (bad_w, b))
            self.assertIn(b["error"]["code"], ("invalid_weight", "invalid_json"))
        # 留样为负 / 超过净重
        st, b = intake(self.h, self.rid, "BAD-MIN", 10, -1)
        self.assertEqual(st, 400)
        st, b = intake(self.h, self.rid, "BAD-MIN2", 10, 11)
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "min_reserve_exceeds_weight")
        # 不存在的回执
        st, b = intake(self.h, "RCP-GHOST", "GHOST-BOX", 10, 0)
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "receipt_not_found")
        # 坏盒编号
        st, b = self.h.call("POST", "/api/sample-intakes",
                            {"req_id": new_req_id(), "receipt_id": self.rid,
                             "box_id": "A/B", "net_weight_mg": 1, "min_reserve_mg": 0})
        self.assertEqual(st, 400)

    def test_receipt_can_intake_only_once(self):
        st, b = intake(self.h, self.rid, "B1", 10, 0)
        self.assertEqual(st, 201, b)
        st, b = intake(self.h, self.rid, "B2", 10, 0)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "receipt_already_intaked")

    def test_box_id_never_reused_even_after_retire_or_handover(self):
        # 回执 1 -> B0；分装退役 B0 产出 N1
        st, b = intake(self.h, self.rid, "B0", 10, 0)
        self.assertEqual(st, 201, b)
        st, b = operate(self.h, ["B0"], [("N1", 4), ("N2", 6)])
        self.assertEqual(st, 201, b)
        # 用第二个回执再入库，却复用已退役的 B0 / 在库的 N1 编号 -> 409
        rid2 = make_receipt(self.h, pid="P2", tag="P2")
        st, b = intake(self.h, rid2, "B0", 5, 0)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_id_reused")
        st, b = intake(self.h, rid2, "N1", 5, 0)
        self.assertEqual(st, 409)
        # 检测单锁定 N1（留样 0）并交接 -> N1 离库；编号仍不可复用
        st, b = lock_order(self.h, "P1", ["N1"])
        self.assertEqual(st, 201, b)
        oid = b["order"]["order_id"]
        st, b = self.h.call("POST", f"/api/test-orders/{oid}/handover",
                           {"req_id": new_req_id()})
        self.assertEqual(st, 200, b)
        st, b = intake(self.h, rid2, "N1", 5, 0)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_id_reused")
        # 产出盒复用已离库编号同样拒绝
        st, b = operate(self.h, ["N2"], [("N1", 6)])
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_id_reused")

    def test_intake_idempotent_replay(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "receipt_id": self.rid, "box_id": "IDEM-B",
                "net_weight_mg": 7, "min_reserve_mg": 2}
        st1, b1 = self.h.call("POST", "/api/sample-intakes", body)
        self.assertEqual(st1, 201, b1)
        st2, b2 = self.h.call("POST", "/api/sample-intakes", body)
        self.assertEqual((st2, b2), (201, b1))
        # 同号异内容
        body2 = dict(body, box_id="IDEM-B2")
        st, b = self.h.call("POST", "/api/sample-intakes", body2)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "request_id_content_mismatch")


# ---------------------------------------------------------------------------
# 4. 混合/分装操作
# ---------------------------------------------------------------------------

class TestOperationApi(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.rid = make_receipt(self.h, pid="P1")
        self.assertEqual(intake(self.h, self.rid, "B0", 10, 4)[0], 201)

    def tearDown(self):
        self.h.stop()

    def test_split_then_merge_lineage(self):
        st, b = operate(self.h, ["B0"], [("N1", 4), ("N2", 6)])
        self.assertEqual(st, 201, b)
        op = b["operation"]
        self.assertEqual(op["total_input_mg"], 10)
        self.assertEqual(op["total_output_mg"], 10)
        self.assertEqual([o["box_id"] for o in op["outputs"]], ["N1", "N2"])
        # B0 退役；新盒在库
        self.assertEqual(self.h.call("GET", "/api/boxes/B0")[1]["box"]["status"], "retired")
        self.assertEqual(self.h.call("GET", "/api/boxes/N1")[1]["box"]["status"], "active")
        self.assertEqual(self.h.call("GET", "/api/boxes/N2")[1]["box"]["weight_mg"], 6)
        # 再合并
        st, b = operate(self.h, ["N1", "N2"], [("M1", 10)])
        self.assertEqual(st, 201, b)
        self.assertEqual(self.h.call("GET", "/api/boxes/N1")[1]["box"]["status"], "retired")
        self.assertEqual(self.h.call("GET", "/api/boxes/N2")[1]["box"]["status"], "retired")
        self.assertEqual(self.h.call("GET", "/api/boxes/M1")[1]["box"]["status"], "active")
        # 操作列表按 op_seq 排序，含两条
        st, b = self.h.call("GET", "/api/sample-operations?profile_id=P1")
        self.assertEqual(st, 200)
        self.assertEqual([o["op_seq"] for o in b["operations"]], [1, 2])

    def test_conservation_mismatch_rejects_without_partial_state(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "P1", "inputs": ["B0"],
                "outputs": [{"box_id": "X1", "weight_mg": 6},
                             {"box_id": "X2", "weight_mg": 3}]}  # 9 != 10
        st, b = self.h.call("POST", "/api/sample-operations", body)
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "weight_conservation_mismatch")
        self.assertEqual(b["error"]["details"]["total_input_mg"], 10)
        self.assertEqual(b["error"]["details"]["total_output_mg"], 9)
        rejected_body = b
        # 无部分业务状态：B0 仍 active；X1/X2 不存在；无操作记录
        self.assertEqual(self.h.call("GET", "/api/boxes/B0")[1]["box"]["status"], "active")
        self.assertEqual(self.h.call("GET", "/api/boxes/X1")[0], 404)
        self.assertEqual(self.h.call("GET", "/api/boxes/X2")[0], 404)
        st, lst = self.h.call("GET", "/api/sample-operations?profile_id=P1")
        self.assertEqual(len(lst["operations"]), 0)
        # 数据库层核对
        conn = sqlite3.connect(self.h.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sample_operations").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sample_boxes").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT status FROM sample_boxes WHERE box_id='B0'")
                             .fetchone()[0], "active")
        finally:
            conn.close()
        # 同号重试回放同一拒绝
        st2, b2 = self.h.call("POST", "/api/sample-operations", body)
        self.assertEqual((st2, b2), (400, rejected_body))

    def test_validation_errors(self):
        # 未知投入盒
        st, b = operate(self.h, ["GHOST"], [("X", 1)])
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "box_not_found")
        # 投入名单重复
        st, b = operate(self.h, ["B0", "B0"], [("X", 10)])
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "duplicate_box_in_list")
        # 产出为空 / 产出重量非法 / 产出编号重复
        st, b = self.h.call("POST", "/api/sample-operations",
                            {"req_id": new_req_id(), "inputs": ["B0"], "outputs": []})
        self.assertEqual(st, 400)
        st, b = operate(self.h, ["B0"], [("X", 0)])
        self.assertEqual(st, 400)
        st, b = operate(self.h, ["B0"], [("X", 5), ("X", 5)])
        self.assertEqual(st, 400)
        # 产出编号与已存在盒相同
        st, b = operate(self.h, ["B0"], [("B0", 10)])
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_id_reused")

    def test_cross_profile_inputs_rejected(self):
        rid2 = make_receipt(self.h, pid="P2", tag="P2")
        self.assertEqual(intake(self.h, rid2, "C0", 3, 0)[0], 201)
        st, b = operate(self.h, ["B0", "C0"], [("MIX", 13)])
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "box_profile_mismatch")
        # 显式 profile_id 与投入不符
        st, b = operate(self.h, ["B0"], [("X", 10)], pid="P2")
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "box_profile_mismatch")
        # 拒绝后两盒仍 active
        self.assertEqual(self.h.call("GET", "/api/boxes/B0")[1]["box"]["status"], "active")
        self.assertEqual(self.h.call("GET", "/api/boxes/C0")[1]["box"]["status"], "active")

    def test_locked_box_cannot_be_input(self):
        st, b = lock_order(self.h, "P1", ["B0"])  # min_reserve=4，锁 B0 后自由空 -> g=0 <4?
        # 注意：B0 是单回执纯来源且最低留样 4；锁走 B0 后无自由盒，必然留样不足 -> 422。
        self.assertEqual(st, 422, b)
        # 改成留样要求 0 的盒再锁
        rid2 = make_receipt(self.h, pid="P3", tag="P3")
        st, b = intake(self.h, rid2, "D0", 10, 0)
        self.assertEqual(st, 201, b)
        st, b = lock_order(self.h, "P3", ["D0"])
        self.assertEqual(st, 201, b)
        oid = b["order"]["order_id"]
        st, b = operate(self.h, ["D0"], [("D1", 10)], pid="P3")
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_not_available")
        # 撤回后可投入
        st, b = self.h.call("POST", f"/api/test-orders/{oid}/withdraw",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 200, b)
        st, b = operate(self.h, ["D0"], [("D1", 10)], pid="P3")
        self.assertEqual(st, 201, b)

    def test_operation_idempotent_replay(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "P1", "inputs": ["B0"],
                "outputs": [{"box_id": "IDX", "weight_mg": 10}]}
        st1, b1 = self.h.call("POST", "/api/sample-operations", body)
        self.assertEqual(st1, 201, b1)
        st2, b2 = self.h.call("POST", "/api/sample-operations", body)
        self.assertEqual((st2, b2), (201, b1))
        self.assertEqual(self.h.call("GET", "/api/boxes/IDX")[0], 200)


# ---------------------------------------------------------------------------
# 5. 检测单锁定规则与拒绝明细
# ---------------------------------------------------------------------------

class TestOrderLockRules(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()

    def tearDown(self):
        self.h.stop()

    def _split_scenario(self, min_reserve):
        rid = make_receipt(self.h, pid="P1", tag="T")
        self.assertEqual(intake(self.h, rid, "B0", 6, min_reserve)[0], 201)
        self.assertEqual(operate(self.h, ["B0"], [("N1", 2), ("N2", 4)])[0], 201)
        return rid

    def test_deterministic_split_boundary_lock_success_and_query(self):
        rid = self._split_scenario(min_reserve=4)
        st, q = reserve_query(self.h)
        self.assertEqual(st, 200)
        self.assertEqual(q["receipts"][0]["guaranteed_min_mg"], 6)
        self.assertTrue(q["receipts"][0]["sufficient"])
        # 锁 N1(2)：自由盒 N2(4)，纯来源 -> 保证 4，恰好满足 m=4
        st, b = lock_order(self.h, "P1", ["N1"])
        self.assertEqual(st, 201, b)
        self.assertEqual(b["order"]["status"], "pending")
        self.assertEqual(b["order"]["total_weight_mg"], 2)
        self.assertEqual(b["reserve_check"]["receipts"][0]["guaranteed_min_mg"], 4)
        # 锁定后查询口径一致：active 只剩 N2
        st, q = reserve_query(self.h)
        self.assertEqual(q["free_boxes"], ["N2"])
        self.assertEqual(q["receipts"][0]["guaranteed_min_mg"], 4)
        self.assertTrue(q["receipts"][0]["sufficient"])
        self.assertEqual(q["committed_boxes"]["locked_pending"], ["N1"])
        # N1 状态 locked，且不能被别单占用
        self.assertEqual(self.h.call("GET", "/api/boxes/N1")[1]["box"]["status"], "locked")
        st, b = lock_order(self.h, "P1", ["N1"])
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "box_not_available")

    def test_insufficient_reserve_rejection_details_and_atomicity(self):
        self._split_scenario(min_reserve=5)
        # 锁 N1(2) -> 自由 N2(4) -> g=4 < 5
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "P1", "box_ids": ["N1"]}
        st, b = self.h.call("POST", "/api/test-orders", body)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "sample_reserve_insufficient")
        details = b["error"]["details"]
        self.assertEqual(details["free_boxes_after_lock"], ["N2"])
        deficient = details["deficient"]
        self.assertEqual(len(deficient), 1)
        d = deficient[0]
        self.assertEqual(d["min_reserve_mg"], 5)
        self.assertEqual(d["guaranteed_min_mg"], 4)
        self.assertEqual(d["shortfall_mg"], 1)
        self.assertEqual(d["receipt_id"], details["receipts"][0]["receipt_id"])
        # 整单拒绝：无检测单、N1 仍 active、幂等回放同一拒绝
        st, lst = self.h.call("GET", "/api/test-orders?profile_id=P1")
        self.assertEqual(len(lst["orders"]), 0)
        self.assertEqual(self.h.call("GET", "/api/boxes/N1")[1]["box"]["status"], "active")
        st2, b2 = self.h.call("POST", "/api/test-orders", body)
        self.assertEqual((st2, b2), (422, b))
        # 改为锁 N2(4)：自由 N1(2) -> g=2 更不足
        st, b = lock_order(self.h, "P1", ["N2"])
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["details"]["deficient"][0]["guaranteed_min_mg"], 2)
        # 同时锁 N1+N2：自由空 -> g=0
        st, b = lock_order(self.h, "P1", ["N1", "N2"])
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["details"]["deficient"][0]["guaranteed_min_mg"], 0)

    def test_ambiguous_mix_capacity_caps_guarantee(self):
        # R1 W=10 与 R2 W=10 混合 -> MC=4(将送) MD=16(留)。
        # 锁 MC 时 R1 最多 4 进 MC -> MD 中至少 6；m=6 恰好可锁。
        pid = "PM"
        self.assertEqual(self.h.call("POST", "/api/profiles", {
            "req_id": new_req_id(), "profile_id": pid,
            "bounds": rect(0, 0, 200, 100)})[0], 201)
        r1 = add_tile_receipt(self.h, pid, "M1", "B1", rect(0, 0, 100, 100))
        r2 = add_tile_receipt(self.h, pid, "M2", "B2", rect(100, 0, 200, 100))
        self.assertEqual(intake(self.h, r1, "MA", 10, 6)[0], 201)
        self.assertEqual(intake(self.h, r2, "MB", 10, 0)[0], 201)
        self.assertEqual(operate(self.h, ["MA", "MB"], [("MC", 4), ("MD", 16)], pid=pid)[0], 201)

        # 未锁时两盒皆自由 -> 每张回执保证全部 10
        st, q = reserve_query(self.h, pid)
        g = {x["receipt_id"]: x["guaranteed_min_mg"] for x in q["receipts"]}
        self.assertEqual(g[r1], 10)
        self.assertEqual(g[r2], 10)

        # m_R1=6：锁 MC(4) 后自由 MD(16)，g_R1=10-4=6 -> 成功
        st, b = lock_order(self.h, pid, ["MC"])
        self.assertEqual(st, 201, b)
        g_after = {x["receipt_id"]: x["guaranteed_min_mg"]
                   for x in b["reserve_check"]["receipts"]}
        self.assertEqual(g_after[r1], 6)
        self.assertEqual(g_after[r2], 6)  # R2 最坏同样可被挪 4 进 MC
        # 再试图锁 MD（此时 MC 已被第一单锁定）：锁 MD 后自由空 -> g=0，R1 m=6 拒绝
        st, b = lock_order(self.h, pid, ["MD"])
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "sample_reserve_insufficient")
        self.assertEqual(b["error"]["details"]["deficient"][0]["guaranteed_min_mg"], 0)

    def test_lock_request_validation(self):
        rid = make_receipt(self.h, pid="P1")
        self.assertEqual(intake(self.h, rid, "B0", 10, 0)[0], 201)
        # 空名单 / 非数组 / 重复
        st, b = lock_order(self.h, "P1", [])
        self.assertEqual(st, 400)
        st, b = self.h.call("POST", "/api/test-orders",
                            {"req_id": new_req_id(), "profile_id": "P1", "box_ids": "B0"})
        self.assertEqual(st, 400)
        st, b = lock_order(self.h, "P1", ["B0", "B0"])
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "duplicate_box_in_list")
        # 未知盒
        st, b = lock_order(self.h, "P1", ["NOPE"])
        self.assertEqual(st, 404)
        # 未知剖面
        st, b = lock_order(self.h, "GHOST", ["B0"])
        self.assertEqual(st, 404)
        # 跨剖面
        rid2 = make_receipt(self.h, pid="P2", tag="P2")
        self.assertEqual(intake(self.h, rid2, "C0", 1, 0)[0], 201)
        st, b = lock_order(self.h, "P1", ["B0", "C0"])
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "box_profile_mismatch")

    def test_zero_reserve_always_lockable_but_empty_free_yields_zero(self):
        rid = make_receipt(self.h, pid="P1")
        self.assertEqual(intake(self.h, rid, "B0", 1, 0)[0], 201)
        st, b = lock_order(self.h, "P1", ["B0"])
        self.assertEqual(st, 201, b)
        self.assertEqual(b["reserve_check"]["receipts"][0]["guaranteed_min_mg"], 0)
        self.assertTrue(b["reserve_check"]["receipts"][0]["sufficient"])


# ---------------------------------------------------------------------------
# 6. 检测单生命周期：查询名单/状态、撤回、交接
# ---------------------------------------------------------------------------

class TestOrderLifecycle(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.rid = make_receipt(self.h, pid="P1")
        # B0=10 纯 R，最低留样 4；分装 N1=4 / N2=6
        self.assertEqual(intake(self.h, self.rid, "B0", 10, 4)[0], 201)
        self.assertEqual(operate(self.h, ["B0"], [("N1", 4), ("N2", 6)])[0], 201)
        # 锁 N2(6)：自由 N1(4) -> g=4 恰好满足
        st, b = lock_order(self.h, "P1", ["N2"], note="送实验室 A 批")
        self.assertEqual(st, 201, b)
        self.oid = b["order"]["order_id"]

    def tearDown(self):
        self.h.stop()

    def test_order_detail_list_and_status(self):
        st, b = self.h.call("GET", f"/api/test-orders/{self.oid}")
        self.assertEqual(st, 200)
        o = b["order"]
        self.assertEqual(o["status"], "pending")
        self.assertEqual(o["profile_id"], "P1")
        self.assertEqual(o["note"], "送实验室 A 批")
        self.assertEqual([(x["seq"], x["box_id"], x["weight_mg"]) for x in o["boxes"]],
                         [(1, "N2", 6)])
        self.assertEqual(o["box_count"], 1)
        self.assertEqual(o["total_weight_mg"], 6)
        st, b = self.h.call("GET", "/api/test-orders?profile_id=P1&status=pending")
        self.assertEqual(st, 200)
        self.assertEqual([o["order_id"] for o in b["orders"]], [self.oid])
        st, b = self.h.call("GET", "/api/test-orders?status=handed")
        self.assertEqual(b["orders"], [])
        st, b = self.h.call("GET", "/api/test-orders/NO-SUCH")
        self.assertEqual(st, 404)

    def test_withdraw_releases_boxes_and_allows_reuse_in_new_order(self):
        st, b = self.h.call("POST", f"/api/test-orders/{self.oid}/withdraw",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 200, b)
        self.assertTrue(b["changed"])
        self.assertEqual(b["released_boxes"], 1)
        self.assertEqual(b["order"]["status"], "withdrawn")
        self.assertIsNotNone(b["order"]["withdrawn_at"])
        # 盒释放回 active
        self.assertEqual(self.h.call("GET", "/api/boxes/N2")[1]["box"]["status"], "active")
        # 重复撤回（新请求编号）幂等
        st, b2 = self.h.call("POST", f"/api/test-orders/{self.oid}/withdraw",
                             {"req_id": new_req_id()})
        self.assertEqual(st, 200)
        self.assertFalse(b2["changed"])
        # 已撤回单不能交接
        st, b = self.h.call("POST", f"/api/test-orders/{self.oid}/handover",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "order_withdrawn_cannot_handover")
        # 释放的盒可重新锁定（这次锁 N1+N2 会因留样不足失败；只锁 N2 可行）
        st, b = lock_order(self.h, "P1", ["N2"])
        self.assertEqual(st, 201, b)
        self.assertEqual(b["order"]["status"], "pending")

    def test_handover_leaves_library_and_cannot_withdraw(self):
        # 锁定时口径：自由盒 N1(4)，g=4
        st, q_before = reserve_query(self.h)
        self.assertEqual(q_before["free_boxes"], ["N1"])
        self.assertEqual(q_before["receipts"][0]["guaranteed_min_mg"], 4)
        st, b = self.h.call("POST", f"/api/test-orders/{self.oid}/handover",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 200, b)
        self.assertTrue(b["changed"])
        self.assertEqual(b["handed_boxes"], 1)
        self.assertEqual(b["order"]["status"], "handed")
        self.assertIsNotNone(b["order"]["handed_at"])
        # 盒离库
        box = self.h.call("GET", "/api/boxes/N2")[1]["box"]
        self.assertEqual(box["status"], "handed")
        self.assertEqual(box["handed_by_order_id"], self.oid)
        # 交接后留样口径不变（锁定时已扣除，不重复扣减）
        st, q_after = reserve_query(self.h)
        self.assertEqual(st, 200)
        self.assertEqual(q_after["free_boxes"], ["N1"])
        self.assertEqual(q_after["receipts"][0]["guaranteed_min_mg"], 4)
        self.assertEqual(q_after["committed_boxes"]["handed"], ["N2"])
        self.assertEqual(q_after["committed_boxes"]["locked_pending"], [])
        # 已交接单不能撤回
        st, b = self.h.call("POST", f"/api/test-orders/{self.oid}/withdraw",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "order_handed_cannot_withdraw")
        # 重复交接幂等
        st, b2 = self.h.call("POST", f"/api/test-orders/{self.oid}/handover",
                             {"req_id": new_req_id()})
        self.assertEqual(st, 200)
        self.assertFalse(b2["changed"])
        # 已交接盒不能再投入操作或被新单占用
        st, b = operate(self.h, ["N2"], [("Z1", 6)])
        self.assertEqual(st, 409)
        st, b = lock_order(self.h, "P1", ["N2"])
        self.assertEqual(st, 409)
        # confirm 别名同样可用（用一个新单验证别名路由）
        st, b = lock_order(self.h, "P1", ["N1"])  # 锁 N1：自由空 -> g=0 < m=4 -> 422
        self.assertEqual(st, 422)

    def test_handover_alias_route(self):
        # m=4 下只能锁 N2；先撤回原单，再用 confirm 别名交接新单
        self.assertEqual(self.h.call("POST", f"/api/test-orders/{self.oid}/withdraw",
                                     {"req_id": new_req_id()})[0], 200)
        st, b = lock_order(self.h, "P1", ["N2"])
        self.assertEqual(st, 201, b)
        oid2 = b["order"]["order_id"]
        st, b = self.h.call("POST", f"/api/test-orders/{oid2}/confirm",
                            {"req_id": new_req_id()})
        self.assertEqual(st, 200, b)
        self.assertEqual(b["order"]["status"], "handed")


# ---------------------------------------------------------------------------
# 7. 新接口幂等
# ---------------------------------------------------------------------------

class TestSampleIdempotency(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.rid = make_receipt(self.h, pid="P1")
        self.assertEqual(intake(self.h, self.rid, "B0", 10, 0)[0], 201)

    def tearDown(self):
        self.h.stop()

    def test_lock_retry_returns_same_order(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "P1", "box_ids": ["B0"]}
        st1, b1 = self.h.call("POST", "/api/test-orders", body)
        self.assertEqual(st1, 201, b1)
        oid = b1["order"]["order_id"]
        st2, b2 = self.h.call("POST", "/api/test-orders", body)
        self.assertEqual(st2, 201)
        self.assertEqual(b2, b1)
        self.assertEqual(b2["order"]["order_id"], oid)
        # 只产生一张单、盒只锁定一次
        st, lst = self.h.call("GET", "/api/test-orders?profile_id=P1")
        self.assertEqual(len(lst["orders"]), 1)

    def test_withdraw_retry_same_req_replays(self):
        st, b = lock_order(self.h, "P1", ["B0"])
        oid = b["order"]["order_id"]
        req_id = new_req_id()
        body = {"req_id": req_id}
        p = f"/api/test-orders/{oid}/withdraw"
        st1, b1 = self.h.call("POST", p, body)
        st2, b2 = self.h.call("POST", p, body)
        self.assertEqual((st1, b1), (200, b2))
        self.assertTrue(b1["changed"])


# ---------------------------------------------------------------------------
# 8. 并发：锁单与混合分装按完整受理顺序生效
# ---------------------------------------------------------------------------

class TestSampleConcurrency(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()

    def tearDown(self):
        self.h.stop()

    def test_concurrent_locks_same_box_exactly_one_wins(self):
        rid = make_receipt(self.h, pid="P1")
        self.assertEqual(intake(self.h, rid, "B0", 10, 0)[0], 201)
        bodies = [{"req_id": new_req_id(), "profile_id": "P1", "box_ids": ["B0"]}
                  for _ in range(12)]
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda bd: self.h.call("POST", "/api/test-orders", bd), bodies))
        wins = [r for r in results if r[0] == 201]
        losses = [r for r in results if r[0] == 409]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(losses), 11)
        self.assertTrue(all(b["error"]["code"] == "box_not_available" for _, b in losses))
        st, lst = self.h.call("GET", "/api/test-orders?profile_id=P1&status=pending")
        self.assertEqual(len(lst["orders"]), 1)
        self.assertEqual(self.h.call("GET", "/api/boxes/B0")[1]["box"]["status"], "locked")

    def test_concurrent_lock_vs_merge_per_pair_exactly_one_outcome(self):
        # 6 对互不相交的盒；每对并发「锁单 [Ai,Bi]」与「合并 Ai+Bi -> Mi」。
        pid = "PC"
        self.assertEqual(self.h.call("POST", "/api/profiles",
                                     {"req_id": new_req_id(), "profile_id": pid,
                                      "bounds": rect(0, 0, 1200, 100)})[0], 201)
        # 12 张回执各占宽 100 的互不重叠 tile；第 i 对使用 tile 2i 与 2i+1。
        for i in range(6):
            tile_a = rect((2 * i) * 100, 0, (2 * i + 1) * 100, 100)
            tile_b = rect((2 * i + 1) * 100, 0, (2 * i + 2) * 100, 100)
            rid_a = add_tile_receipt(self.h, pid, f"X{i}", f"B{i}", tile_a)
            rid_b = add_tile_receipt(self.h, pid, f"Y{i}", f"Y{i}", tile_b)
            self.assertEqual(intake(self.h, rid_a, f"A{i}", 5, 0)[0], 201)
            self.assertEqual(intake(self.h, rid_b, f"B{i}", 5, 0)[0], 201)

        jobs = []
        for i in range(6):
            jobs.append(("lock", i, {"req_id": new_req_id(), "profile_id": pid,
                                     "box_ids": [f"A{i}", f"B{i}"]}))
            jobs.append(("merge", i, {"req_id": new_req_id(), "profile_id": pid,
                                      "inputs": [f"A{i}", f"B{i}"],
                                      "outputs": [{"box_id": f"M{i}", "weight_mg": 10}]}))

        def run(job):
            kind, i, body = job
            path = "/api/test-orders" if kind == "lock" else "/api/sample-operations"
            return kind, i, self.h.call("POST", path, body)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(run, jobs))

        self.assertTrue(all(st < 500 for _, _, (st, _) in results), results)
        for i in range(6):
            pair = [(k, st, b) for k, ii, (st, b) in results if ii == i]
            self.assertEqual(len(pair), 2)
            wins = [p for p in pair if p[1] == 201]
            losses = [p for p in pair if p[1] == 409]
            self.assertEqual(len(wins), 1, (i, pair))
            self.assertEqual(len(losses), 1, (i, pair))
            # 数据库不变量：每对要么合并完成（A/B retired, M active），
            # 要么锁单完成（A/B locked 且属于同一 pending 单）。
            conn = sqlite3.connect(self.h.db_path)
            try:
                st_a = conn.execute("SELECT status FROM sample_boxes WHERE box_id='A%d'" % i).fetchone()[0]
                st_b = conn.execute("SELECT status FROM sample_boxes WHERE box_id='B%d'" % i).fetchone()[0]
                st_m = conn.execute("SELECT status FROM sample_boxes WHERE box_id='M%d'" % i).fetchone()
                if wins[0][0] == "merge":
                    self.assertEqual((st_a, st_b), ("retired", "retired"))
                    self.assertIsNotNone(st_m)
                    self.assertEqual(st_m[0], "active")
                    self.assertEqual(conn.execute(
                        "SELECT COUNT(*) FROM sample_operations WHERE op_id IN "
                        "(SELECT op_id FROM sample_op_outputs WHERE box_id='M%d')" % i
                    ).fetchone()[0], 1)
                else:
                    self.assertEqual((st_a, st_b), ("locked", "locked"))
                    self.assertIsNone(st_m)
                    n_order = conn.execute(
                        "SELECT COUNT(DISTINCT order_id) FROM test_order_boxes WHERE box_id IN ('A%d','B%d')" % (i, i)
                    ).fetchone()[0]
                    self.assertEqual(n_order, 1)
            finally:
                conn.close()

    def test_concurrent_intake_same_receipt_one_effect(self):
        rid = make_receipt(self.h, pid="P1")
        bodies = [{"req_id": new_req_id(), "receipt_id": rid, "box_id": f"C{i}",
                   "net_weight_mg": 1, "min_reserve_mg": 0} for i in range(8)]
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda bd: self.h.call("POST", "/api/sample-intakes", bd), bodies))
        wins = [r for r in results if r[0] == 201]
        self.assertEqual(len(wins), 1, results)
        st, b = self.h.call("GET", "/api/sample-intakes?profile_id=P1")
        self.assertEqual(len(b["intakes"]), 1)


# ---------------------------------------------------------------------------
# 9. 重启持久化（真实子进程）
# ---------------------------------------------------------------------------

class TestSampleRestart(unittest.TestCase):
    def _start(self, db_path, port_file):
        if os.path.exists(port_file):
            os.remove(port_file)
        log_path = os.path.join(os.path.dirname(db_path), "sample-server.log")
        log_f = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, "-I", SERVER_PATH, "--db", db_path,
             "--host", "127.0.0.1", "--port", "0", "--port-file", port_file, "--quiet"],
            stdout=log_f, stderr=subprocess.STDOUT)
        proc._log = log_f  # type: ignore[attr-defined]
        deadline = time.time() + 20
        while time.time() < deadline and not os.path.exists(port_file):
            if proc.poll() is not None:
                log_f.close()
                with open(log_path, "rb") as f:
                    raise RuntimeError(f"server exited early:\n{f.read().decode(errors='replace')}")
            time.sleep(0.05)
        with open(port_file) as f:
            base = f"http://127.0.0.1:{int(f.read().strip())}"
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                if http_call(base, "GET", "/health", timeout=2)[0] == 200:
                    return proc, base
            except Exception:
                time.sleep(0.1)
        self._stop(proc)
        raise RuntimeError("server not healthy")

    def _stop(self, proc):
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_f = getattr(proc, "_log", None)
        if log_f:
            try:
                log_f.close()
            except Exception:
                pass

    def test_sample_state_survives_restart_and_work_continues(self):
        tmpdir = tempfile.mkdtemp(prefix="archaeo-sample-restart-")
        db_path = os.path.join(tmpdir, "s.db")
        pf1, pf2 = os.path.join(tmpdir, "p1"), os.path.join(tmpdir, "p2")
        proc = None
        try:
            proc, base = self._start(db_path, pf1)

            def call(method, path, body=None):
                return http_call(base, method, path, body)

            # 建剖面/影像/回执
            self.assertEqual(call("POST", "/api/profiles",
                                   {"req_id": new_req_id(), "profile_id": "P1",
                                    "bounds": rect(0, 0, 100, 100)})[0], 201)
            for iid, d in (("L1", "L"), ("R1", "R")):
                self.assertEqual(call("POST", "/api/images", {
                    "req_id": new_req_id(), "image_id": iid, "profile_id": "P1",
                    "batch": "B1", "direction": d, "rect": rect(0, 0, 100, 100)})[0], 201)
                self.assertEqual(call("POST", f"/api/images/{iid}/verify",
                                      {"req_id": new_req_id()})[0], 200)
            st, b = call("POST", "/api/extractions",
                         {"req_id": new_req_id(), "profile_id": "P1", "rect": rect(0, 0, 100, 100)})
            self.assertEqual(st, 201, b)
            rid = b["receipt"]["receipt_id"]
            # 入库 B0=100 留样 60；分装 N1=40 N2=60；锁 N1（自由 N2 g=60 恰好）
            self.assertEqual(call("POST", "/api/sample-intakes", {
                "req_id": new_req_id(), "receipt_id": rid, "box_id": "B0",
                "net_weight_mg": 100, "min_reserve_mg": 60})[0], 201)
            self.assertEqual(call("POST", "/api/sample-operations", {
                "req_id": new_req_id(), "profile_id": "P1", "inputs": ["B0"],
                "outputs": [{"box_id": "N1", "weight_mg": 40},
                            {"box_id": "N2", "weight_mg": 60}]})[0], 201)
            st, b = call("POST", "/api/test-orders",
                         {"req_id": new_req_id(), "profile_id": "P1", "box_ids": ["N1"]})
            self.assertEqual(st, 201, b)
            oid = b["order"]["order_id"]

            self._stop(proc)
            proc = None

            # 直接查库确认新表持久化
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM box_intakes").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sample_boxes").fetchone()[0], 3)
                self.assertEqual(conn.execute("SELECT status FROM test_orders WHERE order_id=?",
                                              (oid,)).fetchone()[0], "pending")
            finally:
                conn.close()

            # 重启后查询保证值与锁定状态仍在
            proc, base2 = self._start(db_path, pf2)

            def call2(method, path, body=None):
                return http_call(base2, method, path, body)

            st, q = call2("GET", "/api/profiles/P1/sample-reserves")
            self.assertEqual(st, 200, q)
            self.assertEqual(q["free_boxes"], ["N2"])
            self.assertEqual(q["receipts"][0]["guaranteed_min_mg"], 60)
            self.assertTrue(q["receipts"][0]["sufficient"])
            st, b = call2("GET", f"/api/test-orders/{oid}")
            self.assertEqual(st, 200)
            self.assertEqual(b["order"]["status"], "pending")
            self.assertEqual(b["order"]["boxes"][0]["box_id"], "N1")
            # 重启后继续办理：撤回 -> 盒释放 -> 重新混合
            st, b = call2("POST", f"/api/test-orders/{oid}/withdraw",
                          {"req_id": new_req_id()})
            self.assertEqual(st, 200, b)
            self.assertTrue(b["changed"])
            st, b = call2("POST", "/api/sample-operations", {
                "req_id": new_req_id(), "profile_id": "P1", "inputs": ["N1", "N2"],
                "outputs": [{"box_id": "M1", "weight_mg": 100}]})
            self.assertEqual(st, 201, b)
            st, b = call2("GET", "/api/boxes/M1")
            self.assertEqual(st, 200)
            self.assertEqual(b["box"]["status"], "active")
        finally:
            if proc is not None:
                self._stop(proc)
            shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 10. 随机历史性质测试：直接在 SQLite 中构造随机守恒历史，引擎 vs 穷举 oracle
# ---------------------------------------------------------------------------

class TestRandomFlowAgainstOracle(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="archaeo-random-flow-")
        self.db_path = os.path.join(self.tmpdir, "random.db")
        server.init_db(self.db_path)
        self.conn = server.connect_db(self.db_path)
        self.seed = 20261206

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _positive_partition(self, total, n, rng):
        if n == 1:
            return [total]
        cuts = sorted(rng.sample(range(1, total), n - 1))
        parts, prev = [], 0
        for c in cuts + [total]:
            parts.append(c - prev)
            prev = c
        return parts

    def _build_random_history(self, pidx, rng):
        pid = f"RP{pidx}"
        self.conn.execute(
            "INSERT INTO profiles(profile_id,name,x0,y0,x1,y1,created_at) "
            "VALUES(?,?,0,0,100,100,?)", (pid, pid, "2026-01-01T00:00:00Z"))
        n_receipts = rng.randint(1, 3)
        intakes = []
        alive = {}   # box_id -> weight（当前终端/在库盒）
        for r in range(n_receipts):
            rid = f"RCP-R{pidx}-{r}"
            bid = f"IB{pidx}-{r}"
            w = rng.randint(1, 5)
            self.conn.execute(
                "INSERT INTO extractions(receipt_id,profile_id,x0,y0,x1,y1,note,created_at) "
                "VALUES(?,?,0,0,10,10,NULL,?)", (rid, pid, "2026-01-01T00:00:00Z"))
            self.conn.execute(
                "INSERT INTO box_intakes(receipt_id,profile_id,box_id,net_weight_mg,"
                "min_reserve_mg,note,req_id,created_at) VALUES(?,?,?,?,0,NULL,?,?)",
                (rid, pid, bid, w, f"req-{rid}", "2026-01-01T00:00:00Z"))
            self.conn.execute(
                "INSERT INTO sample_boxes(box_id,profile_id,weight_mg,origin,source_receipt_id,"
                "status,intake_receipt_id,created_at) VALUES(?,?,?,'intake',?,'active',?,?)",
                (bid, pid, w, rid, rid, "2026-01-01T00:00:00Z"))
            intakes.append({"receipt_id": rid, "box_id": bid, "weight_mg": w})
            alive[bid] = w

        ops = []
        n_ops = rng.randint(1, 4)
        for seq in range(1, n_ops + 1):
            in_ids = rng.sample(sorted(alive), rng.randint(1, len(alive)))
            total_in = sum(alive[b] for b in in_ids)
            n_out = rng.randint(1, min(3, total_in))
            out_weights = self._positive_partition(total_in, n_out, rng)
            op_id = f"OP-R{pidx}-{seq}"
            out_specs = []
            self.conn.execute(
                "INSERT INTO sample_operations(op_id,profile_id,op_seq,note,req_id,"
                "total_input_mg,total_output_mg,created_at) VALUES(?,?,?,NULL,?,?,?,?)",
                (op_id, pid, seq, f"req-{op_id}", total_in, total_in,
                 "2026-01-01T00:00:00Z"))
            for j, bid in enumerate(in_ids, start=1):
                w = alive.pop(bid)
                self.conn.execute(
                    "INSERT INTO sample_op_inputs(op_id,box_id,seq,weight_mg) VALUES(?,?,?,?)",
                    (op_id, bid, j, w))
                self.conn.execute(
                    "UPDATE sample_boxes SET status='retired',retired_by_op_id=? WHERE box_id=?",
                    (op_id, bid))
            for j, w in enumerate(out_weights, start=1):
                obid = f"OB{pidx}-{seq}-{j}"
                self.conn.execute(
                    "INSERT INTO sample_boxes(box_id,profile_id,weight_mg,origin,status,created_at) "
                    "VALUES(?,?,?,'operation','active',?)",
                    (obid, pid, w, "2026-01-01T00:00:00Z"))
                self.conn.execute(
                    "INSERT INTO sample_op_outputs(op_id,box_id,seq,weight_mg) VALUES(?,?,?,?)",
                    (op_id, obid, j, w))
                out_specs.append({"box_id": obid, "weight_mg": w})
                alive[obid] = w
            ops.append({"inputs": in_ids, "outputs": out_specs})
        self.conn.commit()
        return pid, intakes, ops, sorted(alive)

    def test_many_random_histories_engine_matches_oracle(self):
        rng = random.Random(self.seed)
        for pidx in range(60):
            pid, intakes, ops, alive = self._build_random_history(pidx, rng)
            # 随机自由盒集合：全选 / 空 / 随机子集
            choice = rng.randint(0, 2)
            if choice == 0:
                free = list(alive)
            elif choice == 1:
                free = []
            else:
                free = [b for b in alive if rng.random() < 0.5]
            oracle = brute_force_minima(intakes, ops, free)
            rows = server.compute_reserve_guarantees(self.conn, pid, free)
            engine = {r["receipt_id"]: r["guaranteed_min_mg"] for r in rows}
            self.assertEqual(engine, oracle,
                             f"history {pidx} free={free}\nintakes={intakes}\nops={ops}\n"
                             f"engine={engine}\noracle={oracle}")
            # 守恒旁证：每张回执保证量介于 0 与入库质量之间
            w_by_rid = {it["receipt_id"]: it["weight_mg"] for it in intakes}
            for rid, g in engine.items():
                self.assertGreaterEqual(g, 0)
                self.assertLessEqual(g, w_by_rid[rid])


if __name__ == "__main__":
    unittest.main(verbosity=2)
