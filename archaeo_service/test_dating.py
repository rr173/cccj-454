#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
剖面年代编目（v1.2）自动化测试（标准库 unittest，亦可被 pytest 收集）。

运行：
    cd /workspace/archaeo_service
    python3 -m unittest test_dating -v
    # 或全部：
    python3 -m unittest discover -p "test_*.py" -v

测试分组：
  1. TestIntervalAlgebra        区间并交/合并/解析校验（含大整数）
  2. TestYearProjectionOracle   年份投影内核 vs 独立逐年穷举（随机 DAG + 区间并）
  3. TestCatalogEngineOracle    目录求解器端到端 vs 完整穷举 oracle
                                （绑定×联合来源分配×年份赋值，随机小世界）
  4. TestDateSampleApi          取样登记/质量台账/交接前置/编号唯一/更正版本/幂等
  5. TestCatalogIssuance        签发、区间合并与空档、顺序约束、个别界限、
                                混合歧义旗舰场景、拒绝明细、幂等、快照不可变、大数量
  6. TestDatingConcurrency      并发签发+更正下每份目录都是单一实验室状态快照
  7. TestDatingRestart          真实子进程重启后目录原样查询、更正后续办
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
import uuid
from concurrent.futures import ThreadPoolExecutor
from itertools import product

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server  # noqa: E402
from test_service import ServerHarness, http_call, new_req_id, rect  # noqa: E402
from test_samples import add_tile_receipt, intake, operate, lock_order  # noqa: E402

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")


# ---------------------------------------------------------------------------
# HTTP 场景辅助
# ---------------------------------------------------------------------------

def make_profile_with_receipts(h, pid, tiles):
    """建剖面并为每个 (tag,batch,tile) 造一张互不重叠 tile 的回执，返回 receipt_id 列表。"""
    x_max = max(t[2]["x1"] for t in tiles)
    y_max = max(t[2]["y1"] for t in tiles)
    st, b = h.call("POST", "/api/profiles",
                   {"req_id": new_req_id(), "profile_id": pid,
                    "bounds": rect(0, 0, x_max, y_max)})
    assert st == 201, b
    rids = []
    for tag, batch, tile in tiles:
        rids.append(add_tile_receipt(h, pid, tag, batch, tile))
    return rids


def hand_box(h, pid, box_id, req_id=None):
    """把一个 active 盒通过检测单锁定并确认交接（min_reserve=0 的入库场景）。"""
    st, b = lock_order(h, pid, [box_id], req_id=req_id)
    assert st == 201, b
    oid = b["order"]["order_id"]
    st, b = h.call("POST", f"/api/test-orders/{oid}/handover",
                   {"req_id": new_req_id()})
    assert st == 200, b
    return oid


def register_sample(h, sample_id, box_id, used_mg, intervals=None, *,
                    pid=None, status=None, req_id=None, extra=None):
    body = {"req_id": req_id or new_req_id(), "sample_id": sample_id,
            "box_id": box_id, "used_mg": used_mg}
    if intervals is not None:
        body["year_intervals"] = intervals
    if status is not None:
        body["date_status"] = status
    if pid is not None:
        body["profile_id"] = pid
    if extra:
        body.update(extra)
    return h.call("POST", "/api/date-samples", body)


def correct_result(h, sample_id, body_extra, req_id=None):
    body = {"req_id": req_id or new_req_id()}
    body.update(body_extra)
    return h.call("POST", f"/api/date-samples/{sample_id}/date-result", body)


def issue_catalog(h, pid, study, *, catalog_id=None, limits=None, ordering=None,
                  req_id=None, extra=None):
    body = {"req_id": req_id or new_req_id(), "profile_id": pid,
            "study_year_range": list(study)}
    if catalog_id is not None:
        body["catalog_id"] = catalog_id
    if limits is not None:
        body["receipt_limits"] = limits
    if ordering is not None:
        body["ordering"] = ordering
    if extra:
        body.update(extra)
    return h.call("POST", "/api/date-catalogs", body)


def intervals_of(catalog_doc, rid):
    for py in catalog_doc["possible_years"]:
        if py["receipt_id"] == rid:
            return py["year_intervals"]
    raise KeyError(rid)


# ---------------------------------------------------------------------------
# 独立穷举 oracle：引擎层端到端
# ---------------------------------------------------------------------------

def _row_compositions(total, caps):
    if len(caps) == 1:
        if 0 <= total <= caps[0]:
            yield (total,)
        return
    for x in range(min(total, caps[0]) + 1):
        for rest in _row_compositions(total - x, caps[1:]):
            yield (x,) + rest


def _transport(row_sums, col_sums):
    n = len(row_sums)

    def rec(i, cols):
        if i == n:
            if all(c == 0 for c in cols):
                yield []
            return
        for comp in _row_compositions(row_sums[i], cols):
            nc = [cols[r] - comp[r] for r in range(len(cols))]
            if any(c < 0 for c in nc):
                continue
            for tail in rec(i + 1, nc):
                yield [list(comp)] + tail

    yield from rec(0, list(col_sums))


def brute_catalog_engine(receipt_ids, intakes, box_weights, operations,
                         samplings, study, limits, ordering):
    """与 server.solve_date_catalog 同输入的完整穷举 ground truth（小世界）。

    枚举：取样→入库回执绑定 × 联合整数来源运输分配 × 逐年年份赋值。
    返回 (any_feasible, {rid: 合并区间并})。
    """
    n_r = len(intakes)
    ridx = {it["receipt_id"]: i for i, it in enumerate(intakes)}
    all_r = receipt_ids
    possible = {r: set() for r in all_r}
    bind_choices = list(product(range(n_r), repeat=len(samplings))) if samplings else [()]

    for bind_tup in bind_choices:
        bind = {s["sample_id"]: intakes[bind_tup[k]]["receipt_id"]
                for k, s in enumerate(samplings)}
        demand = {}
        for s in samplings:
            key = (s["box_id"], bind[s["sample_id"]])
            demand[key] = demand.get(key, 0) + int(s["used_mg"])

        # 联合来源分配的递归运输枚举
        state = {}
        for it in intakes:
            vec = [0] * n_r
            vec[ridx[it["receipt_id"]]] = int(it["weight_mg"])
            state[it["intake_box_id"]] = tuple(vec)

        def material_walk(oi, st):
            if oi == len(operations):
                for bid, vec in st.items():
                    for (bb, rid), d in demand.items():
                        if bb == bid and vec[ridx[rid]] < d:
                            return False
                return True
            op = operations[oi]
            in_ids = op["inputs"]
            outs = op["outputs"]
            col = [sum(st[b][r] for b in in_ids) for r in range(n_r)]
            rows = [int(o["weight_mg"]) for o in outs]
            for matrix in _transport(rows, col):
                ns = dict(st)
                for j, o in enumerate(outs):
                    ns[o["box_id"]] = tuple(matrix[j])
                if material_walk(oi + 1, ns):
                    return True
            return False

        if not material_walk(0, state):
            continue

        # 年份域（逐年）
        domains = {}
        for r in all_r:
            lo, hi = study
            if r in limits:
                lo = max(lo, limits[r][0])
                hi = min(hi, limits[r][1])
            domains[r] = set(range(lo, hi + 1))
        for s in samplings:
            if s.get("intervals"):
                r = bind[s["sample_id"]]
                allowed = {y for a, b in s["intervals"] for y in range(a, b + 1)}
                domains[r] &= allowed
        lists = [sorted(domains[r]) for r in all_r]
        if any(len(x) == 0 for x in lists):
            continue
        for yass in product(*lists):
            ya = {r: yass[i] for i, r in enumerate(all_r)}
            if all(ya[a] < ya[b] for a, b in ordering):
                for r in all_r:
                    possible[r].add(ya[r])

    merged = {r: server.merge_year_intervals([(y, y) for y in sorted(ys)])
              for r, ys in possible.items()}
    return any(merged[r] for r in all_r if True) or (not all_r), merged


def random_engine_world(rng):
    n_r = rng.randint(1, 3)
    receipt_ids = [f"R{i}" for i in range(n_r)]
    intakes, box_weights, alive = [], {}, {}
    for i in range(n_r):
        w = rng.randint(1, 5)
        bid = f"IB{i}"
        intakes.append({"receipt_id": f"R{i}", "intake_box_id": bid, "weight_mg": w})
        box_weights[bid] = w
        alive[bid] = w
    operations = []
    for oi in range(rng.randint(0, 3)):
        in_ids = rng.sample(sorted(alive), rng.randint(1, len(alive)))
        total_in = sum(alive[b] for b in in_ids)
        n_out = rng.randint(1, min(3, total_in))
        cuts = sorted(rng.sample(range(1, total_in), n_out - 1)) if n_out > 1 else []
        weights, prev = [], 0
        for c in cuts + [total_in]:
            weights.append(c - prev)
            prev = c
        outs = []
        for j, w in enumerate(weights):
            ob = f"OB{oi}-{j}"
            outs.append({"box_id": ob, "weight_mg": w})
            box_weights[ob] = w
            alive[ob] = w
        for b in in_ids:
            alive.pop(b)
        operations.append({"op_id": f"O{oi}", "inputs": in_ids, "outputs": outs})
    terminals = sorted(alive)
    samplings = []
    for k in range(rng.randint(0, 4)):
        bid = rng.choice(terminals)
        mg = rng.randint(1, max(1, box_weights[bid] // 2))
        if rng.random() < 0.75:
            ylo = rng.randint(-3, 1)
            yhi = rng.randint(ylo, 5)
            if rng.random() < 0.6 or yhi == ylo:
                ivs = server.merge_year_intervals([(ylo, yhi)])
            else:
                a = rng.randint(ylo, yhi)
                b = rng.randint(a, yhi)
                ivs = server.merge_year_intervals([(ylo, a), (b, yhi)])
        else:
            ivs = None
        samplings.append({"sample_id": f"S{k}", "box_id": bid,
                          "used_mg": mg, "intervals": ivs})
    totals = {}
    for s in samplings:
        totals[s["box_id"]] = totals.get(s["box_id"], 0) + s["used_mg"]
    if any(totals[b] > box_weights[b] for b in totals):
        return None
    study = (-4, 7)
    limits = {}
    for r in receipt_ids:
        if rng.random() < 0.4:
            a = rng.randint(study[0], study[1] - 1)
            b = rng.randint(a, study[1])
            limits[r] = (a, b)
    ordering = []
    if n_r >= 2 and rng.random() < 0.7:
        for _ in range(rng.randint(1, 3)):
            a, b = rng.sample(receipt_ids, 2)
            ordering.append((a, b) if rng.random() < 0.5 else (b, a))
        ordering = list(dict.fromkeys(ordering))
    return receipt_ids, intakes, box_weights, operations, samplings, study, limits, ordering


# ---------------------------------------------------------------------------
# 1. 区间代数
# ---------------------------------------------------------------------------

class TestIntervalAlgebra(unittest.TestCase):
    def test_merge_adjacent_and_gaps(self):
        self.assertEqual(server.merge_year_intervals([(1900, 1950), (1951, 1980)]),
                         [(1900, 1980)])
        self.assertEqual(server.merge_year_intervals([(1940, 1960), (1900, 1920)]),
                         [(1900, 1920), (1940, 1960)])  # 空档保留
        self.assertEqual(server.merge_year_intervals([(1, 3), (2, 5), (10, 12)]),
                         [(1, 5), (10, 12)])

    def test_intersect_unions(self):
        self.assertEqual(
            server.intersect_year_unions([(1900, 1920), (1940, 1960)],
                                         [(1915, 1945), (1955, 1970)]),
            [(1915, 1920), (1940, 1945), (1955, 1960)])
        self.assertEqual(server.intersect_year_unions([(1, 10)], [(20, 30)]), [])

    def test_parse_intervals_and_bad_values(self):
        self.assertEqual(server.parse_year_intervals([[1900, 1950], [1960, 1980]], "x"),
                         [(1900, 1950), (1960, 1980)])
        for bad in [[], "1900-1950", [[1950, 1900]], [[1.5, 1900]],
                    [[True, 1900]], [["1900", 1950]], [[10 ** 13, 10 ** 13 + 1]]]:
            with self.assertRaises(server.ApiError) as cm:
                server.parse_year_intervals(bad, "x")
            self.assertEqual(cm.exception.status, 400, bad)

    def test_large_years_are_integers_not_enumerated(self):
        ivs = server.parse_year_intervals([[-10 ** 9, 10 ** 9]], "x")
        self.assertEqual(ivs, [(-10 ** 9, 10 ** 9)])
        merged = server.merge_year_intervals([(-10 ** 9, 0), (1, 10 ** 9)])
        self.assertEqual(merged, [(-10 ** 9, 10 ** 9)])


# ---------------------------------------------------------------------------
# 2. 年份投影内核 vs 逐年穷举
# ---------------------------------------------------------------------------

class TestYearProjectionOracle(unittest.TestCase):
    def _brute_projection(self, domains, edges, lo, hi):
        vals = [[y for a, b in d for y in range(a, b + 1)] for d in domains]
        proj = [set() for _ in domains]
        for assign in product(*vals):
            if all(assign[u] < assign[v] for u, v in edges):
                for i, y in enumerate(assign):
                    proj[i].add(y)
        return [server.merge_year_intervals([(y, y) for y in sorted(s)]) for s in proj]

    def test_random_domains_match_exhaustive(self):
        rng = random.Random(20261206)
        for _ in range(400):
            n = rng.randint(1, 5)
            lo = rng.randint(-3, 0)
            hi = rng.randint(lo + 1, 8)
            domains = []
            for _ in range(n):
                ys = [y for y in range(lo, hi + 1) if rng.random() < 0.55]
                domains.append(server.merge_year_intervals([(y, y) for y in ys]))
            order = list(range(n))
            rng.shuffle(order)
            edges = set()
            for _ in range(rng.randint(0, min(6, n * (n - 1) // 2))):
                i, j = rng.sample(range(n), 2)
                edges.add((i, j) if order.index(i) < order.index(j) else (j, i))
            edges = list(edges)
            proj, witness = server.year_projection(domains, edges)
            brute = self._brute_projection(domains, edges, lo, hi)
            self.assertEqual(proj, brute, (domains, edges, proj, brute))
            if any(proj):
                self.assertIsNotNone(witness)
                for u, v in edges:
                    self.assertLess(witness[u], witness[v])
                for i, y in witness.items():
                    self.assertTrue(any(a <= y <= b for a, b in domains[i]))

    def test_chain_strict_shifts_bounds(self):
        # A < B < C，三者域均为 [1800,1900]：投影 A=[1800,1898]、B=[1801,1899]、C=[1802,1900]
        domains = [[(1800, 1900)] for _ in range(3)]
        proj, w = server.year_projection(domains, [(0, 1), (1, 2)])
        self.assertEqual(proj, [[(1800, 1898)], [(1801, 1899)], [(1802, 1900)]])
        self.assertTrue(w[0] < w[1] < w[2])

    def test_cycle_has_no_projection(self):
        proj, witness = server.year_projection([[(1, 9)] for _ in range(2)], [(0, 1), (1, 0)])
        self.assertEqual(proj, [[], []])
        self.assertIsNone(witness)


# ---------------------------------------------------------------------------
# 3. 目录求解器端到端 vs 完整穷举 oracle
# ---------------------------------------------------------------------------

class TestCatalogEngineOracle(unittest.TestCase):
    def test_random_worlds_match_brute_force(self):
        rng = random.Random(424242)
        checked = 0
        for _ in range(120):
            world = random_engine_world(rng)
            if world is None:
                continue
            (receipt_ids, intakes, box_weights, operations, samplings,
             study, limits, ordering) = world
            got = server.solve_date_catalog(
                receipt_ids=receipt_ids, intakes=intakes, box_weights=box_weights,
                operations=operations, samplings=samplings, study_range=study,
                receipt_limits=limits, ordering=ordering)
            any_feasible, brute = brute_catalog_engine(*world)
            checked += 1
            if got["ok"]:
                self.assertTrue(any(brute[r] for r in receipt_ids),
                                ("engine says ok but oracle empty", world, got["possible"], brute))
                for r in receipt_ids:
                    self.assertEqual(got["possible"][r], brute[r],
                                     (r, world, got["possible"][r], brute[r]))
                w = got["witness"]
                self.assertIsNotNone(w)
                for a, b in ordering:
                    self.assertLess(w["years"][a], w["years"][b])
                for s in samplings:
                    rid = w["binding"][s["sample_id"]]
                    if s["intervals"]:
                        y = w["years"][rid]
                        self.assertTrue(any(a <= y <= b for a, b in s["intervals"]),
                                        (s, rid, y))
            else:
                self.assertFalse(any(brute[r] for r in receipt_ids),
                                 ("engine rejected but oracle feasible", got["reason"], world, brute))
                self.assertIn(got["reason"], ("ordering_cycle", "material_infeasible",
                                              "year_infeasible"))
        self.assertGreaterEqual(checked, 60)

    def test_flagship_mix_ambiguity_exact_intervals(self):
        # R1=10(IA) 与 R2=10(IB) 混合 -> MC=4（交接给实验室）、MD=16；
        # SMP 在 MC 取 4mg，测量 [1900,1910]；限制 R2∈[1850,1950]；R1 严格早于 R2。
        receipt_ids = ["R1", "R2"]
        intakes = [
            {"receipt_id": "R1", "intake_box_id": "IA", "weight_mg": 10},
            {"receipt_id": "R2", "intake_box_id": "IB", "weight_mg": 10},
        ]
        box_weights = {"IA": 10, "IB": 10, "MC": 4, "MD": 16}
        operations = [{"op_id": "O1", "inputs": ["IA", "IB"],
                       "outputs": [{"box_id": "MC", "weight_mg": 4},
                                   {"box_id": "MD", "weight_mg": 16}]}]
        samplings = [{"sample_id": "S1", "box_id": "MC", "used_mg": 4,
                       "intervals": [(1900, 1910)]}]
        got = server.solve_date_catalog(
            receipt_ids=receipt_ids, intakes=intakes, box_weights=box_weights,
            operations=operations, samplings=samplings, study_range=(1800, 2026),
            receipt_limits={"R2": (1850, 1950)}, ordering=[("R1", "R2")])
        self.assertTrue(got["ok"], got)
        # 手工推导（见模块/ README）：R1 并集=[1800,1910]，R2 并集=[1900,1950]
        self.assertEqual(got["possible"]["R1"], [(1800, 1910)])
        self.assertEqual(got["possible"]["R2"], [(1900, 1950)])

    def test_ordering_only_no_sampling(self):
        got = server.solve_date_catalog(
            receipt_ids=["A", "B"], intakes=[], box_weights={}, operations=[],
            samplings=[], study_range=(1800, 1900), receipt_limits={},
            ordering=[("A", "B")])
        self.assertTrue(got["ok"])
        self.assertEqual(got["possible"]["A"], [(1800, 1899)])
        self.assertEqual(got["possible"]["B"], [(1801, 1900)])

    def test_disjoint_measurement_rejects(self):
        got = server.solve_date_catalog(
            receipt_ids=["R1"],
            intakes=[{"receipt_id": "R1", "intake_box_id": "B0", "weight_mg": 10}],
            box_weights={"B0": 10}, operations=[],
            samplings=[{"sample_id": "S1", "box_id": "B0", "used_mg": 10,
                          "intervals": [(1900, 1950)]}],
            study_range=(2000, 2030), receipt_limits={}, ordering=[])
        self.assertFalse(got["ok"])
        self.assertEqual(got["reason"], "year_infeasible")


# ---------------------------------------------------------------------------
# 4. 取样登记 / 更正 API
# ---------------------------------------------------------------------------

class TestDateSampleApi(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.pid = "P1"
        rids = make_profile_with_receipts(
            self.h, self.pid, [("A", "B1", rect(0, 0, 200, 200))])
        self.rid = rids[0]
        self.assertEqual(intake(self.h, self.rid, "BOX0", 100, 0)[0], 201)
        hand_box(self.h, self.pid, "BOX0")

    def tearDown(self):
        self.h.stop()

    def test_register_success_list_and_detail(self):
        st, b = register_sample(self.h, "SMP-1", "BOX0", 12,
                                [[1900, 1950], [1960, 1980]])
        self.assertEqual(st, 201, b)
        s = b["sample"]
        self.assertEqual(s["sample_id"], "SMP-1")
        self.assertEqual(s["box_id"], "BOX0")
        self.assertEqual(s["used_mg"], 12)
        self.assertEqual(s["date_status"], "measured")
        self.assertEqual(s["version"], 1)
        self.assertEqual(s["year_intervals"], [[1900, 1950], [1960, 1980]])
        st, b = self.h.call("GET", "/api/date-samples?profile_id=P1")
        self.assertEqual(st, 200)
        self.assertEqual([x["sample_id"] for x in b["samples"]], ["SMP-1"])
        st, b = self.h.call("GET", "/api/date-samples/SMP-1")
        self.assertEqual(st, 200)
        self.assertEqual(len(b["versions"]), 1)
        self.assertEqual(b["versions"][0]["year_intervals"],
                         [[1900, 1950], [1960, 1980]])
        # 剖面作用域别名
        st, b = self.h.call("GET", "/api/profiles/P1/date-samples")
        self.assertEqual(st, 200)
        self.assertEqual(len(b["samples"]), 1)

    def test_register_without_date_defaults_none(self):
        st, b = register_sample(self.h, "SMP-N", "BOX0", 5)
        self.assertEqual(st, 201, b)
        self.assertEqual(b["sample"]["date_status"], "none")
        self.assertEqual(b["sample"]["year_intervals"], [])

    def test_only_handed_box_accepts_sampling(self):
        # 新回执 + 在库盒（未锁定）
        rid2 = make_profile_with_receipts(self.h, "P2",
                                          [("C", "B2", rect(0, 0, 100, 100))])[0]
        self.assertEqual(intake(self.h, rid2, "ACTIVE-BOX", 10, 0, pid="P2")[0], 201)
        st, b = register_sample(self.h, "SX-ACTIVE", "ACTIVE-BOX", 1, pid="P2")
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "date_sample_box_not_handed")
        self.assertEqual(b["error"]["details"]["status"], "active")
        # 锁定待交接（pending）仍不算确认交接
        st, b = lock_order(self.h, "P2", ["ACTIVE-BOX"])
        self.assertEqual(st, 201, b)
        st, b = register_sample(self.h, "SX-LOCKED", "ACTIVE-BOX", 1, pid="P2")
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "date_sample_box_not_handed")
        self.assertEqual(b["error"]["details"]["status"], "locked")
        # 未知盒 404
        st, b = register_sample(self.h, "SX-GHOST", "GHOST-BOX", 1)
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "box_not_found")

    def test_same_box_mass_ledger_and_validation(self):
        self.assertEqual(register_sample(self.h, "SA", "BOX0", 60)[0], 201)
        self.assertEqual(register_sample(self.h, "SB", "BOX0", 40)[0], 201)
        st, b = register_sample(self.h, "SC", "BOX0", 1)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "date_sample_mass_exceeds_box")
        d = b["error"]["details"]
        self.assertEqual(d["box_weight_mg"], 100)
        self.assertEqual(d["already_sampled_mg"], 100)
        self.assertEqual(d["total_after_mg"], 101)
        # 拒绝后没有写入 SC
        st, lst = self.h.call("GET", "/api/date-samples?profile_id=P1")
        self.assertEqual({x["sample_id"] for x in lst["samples"]}, {"SA", "SB"})
        # 质量参数校验
        for bad in [0, -3, 1.5, "10", True, None]:
            st, b = register_sample(self.h, f"BAD-{bad!r}", "BOX0", bad)
            self.assertEqual(st, 400, (bad, b))
        # 坏编号 / 重复编号
        st, b = register_sample(self.h, "A/B", "BOX0", 1)
        self.assertEqual(st, 400)
        st, b = register_sample(self.h, "SA", "BOX0", 1)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "date_sample_exists")

    def test_cross_profile_box_mismatch(self):
        rid2 = make_profile_with_receipts(self.h, "P2",
                                          [("D", "B2", rect(0, 0, 100, 100))])[0]
        self.assertEqual(intake(self.h, rid2, "P2BOX", 10, 0, pid="P2")[0], 201)
        hand_box(self.h, "P2", "P2BOX")
        st, b = register_sample(self.h, "SX-X", "P2BOX", 1, pid="P1")
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "box_profile_mismatch")

    def test_correction_append_versions_and_replay(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "sample_id": "SMP-C", "box_id": "BOX0",
                "used_mg": 8, "year_intervals": [[1900, 1950]]}
        st1, b1 = self.h.call("POST", "/api/date-samples", body)
        self.assertEqual(st1, 201, b1)
        # 同号同内容回放
        st2, b2 = self.h.call("POST", "/api/date-samples", body)
        self.assertEqual((st2, b2), (201, b1))
        # 更正为新区间（v2）
        st, b = correct_result(self.h, "SMP-C",
                               {"year_intervals": [[1960, 1990], [2001, 2010]]})
        self.assertEqual(st, 200, b)
        self.assertTrue(b["changed"])
        self.assertEqual(b["version"], 2)
        self.assertEqual(b["sample"]["year_intervals"],
                         [[1960, 1990], [2001, 2010]])
        # 撤销年代结果（v3 = none），材料仍占用
        st, b = correct_result(self.h, "SMP-C", {"date_status": "none"})
        self.assertEqual(st, 200, b)
        self.assertEqual(b["sample"]["date_status"], "none")
        self.assertEqual(b["sample"]["version"], 3)
        self.assertEqual(b["sample"]["used_mg"], 8)
        st, detail = self.h.call("GET", "/api/date-samples/SMP-C")
        self.assertEqual([v["version"] for v in detail["versions"]], [1, 2, 3])
        self.assertEqual(detail["versions"][0]["year_intervals"], [[1900, 1950]])
        self.assertEqual(detail["versions"][2]["date_status"], "none")
        # 更正缺少结果内容 -> 400
        st, b = correct_result(self.h, "SMP-C", {"note": "啥也不改"})
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "missing_date_result")
        # 更正不存在取样 -> 404
        st, b = correct_result(self.h, "NOPE", {"date_status": "none"})
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "date_sample_not_found")
        # 更正同号异内容冲突
        cid = new_req_id()
        cb = {"req_id": cid, "year_intervals": [[1, 2]]}
        self.assertEqual(correct_result(self.h, "SMP-C",
                                        {"year_intervals": [[1, 2]]}, req_id=cid)[0], 200)
        st, b = correct_result(self.h, "SMP-C", {"year_intervals": [[3, 4]]}, req_id=cid)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "request_id_content_mismatch")


# ---------------------------------------------------------------------------
# 5. 目录签发
# ---------------------------------------------------------------------------

class TestCatalogIssuance(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.pid = "P1"
        self.rid = make_profile_with_receipts(
            self.h, self.pid, [("A", "B1", rect(0, 0, 200, 200))])[0]
        self.assertEqual(intake(self.h, self.rid, "BOX0", 100, 0)[0], 201)
        hand_box(self.h, self.pid, "BOX0")

    def tearDown(self):
        self.h.stop()

    def test_simple_catalog_intervals_snapshot_and_query(self):
        st, b = register_sample(self.h, "S1", "BOX0", 10,
                                [[1900, 1920], [1940, 1960]])
        self.assertEqual(st, 201, b)
        st, b = issue_catalog(self.h, self.pid, (1800, 2026),
                              catalog_id="CAT-1")
        self.assertEqual(st, 201, b)
        doc = b["catalog"]
        self.assertEqual(doc["catalog_id"], "CAT-1")
        self.assertEqual(doc["status"], "issued")
        self.assertEqual(intervals_of(doc, self.rid),
                         [[1900, 1920], [1940, 1960]])
        self.assertEqual(doc["summary"]["receipt_count"], 1)
        self.assertEqual(doc["summary"]["sampling_count"], 1)
        self.assertEqual(doc["summary"]["measured_sampling_count"], 1)
        # 采用的实验室依据快照
        adopted = doc["adopted_samplings"][0]
        self.assertEqual(adopted["sample_id"], "S1")
        self.assertEqual(adopted["version"], 1)
        self.assertEqual(adopted["year_intervals"],
                         [[1900, 1920], [1940, 1960]])
        # 见证解释自洽
        w = doc["complete_interpretation_witness"]
        self.assertEqual(w["binding"]["S1"], self.rid)
        y = w["years"][self.rid]
        self.assertTrue(1900 <= y <= 1920 or 1940 <= y <= 1960)
        # 原样查询（顶层与列表、剖面作用域）
        st, b2 = self.h.call("GET", "/api/date-catalogs/CAT-1")
        self.assertEqual(st, 200)
        self.assertEqual(b2["catalog"], doc)
        st, lst = self.h.call("GET", "/api/date-catalogs?profile_id=P1")
        self.assertEqual(st, 200)
        self.assertEqual([c["catalog_id"] for c in lst["catalogs"]], ["CAT-1"])
        self.assertEqual(lst["catalogs"][0]["study_year_range"], [1800, 2026])
        st, lst2 = self.h.call("GET", "/api/profiles/P1/date-catalogs")
        self.assertEqual(st, 200)
        self.assertEqual(len(lst2["catalogs"]), 1)
        st, _ = self.h.call("GET", "/api/date-catalogs/NO-SUCH")
        self.assertEqual(st, 404)

    def test_none_date_sample_leaves_study_range(self):
        self.assertEqual(register_sample(self.h, "SN", "BOX0", 5,
                                          status="none")[0], 201)
        st, b = issue_catalog(self.h, self.pid, (1800, 2026), catalog_id="CAT-N")
        self.assertEqual(st, 201, b)
        self.assertEqual(intervals_of(b["catalog"], self.rid), [[1800, 2026]])

    def test_ordering_only_two_receipts_no_samples(self):
        rA, rB = make_profile_with_receipts(
            self.h, "PO2",
            [("OA2", "BOA2", rect(0, 0, 100, 100)),
             ("OB2", "BOB2", rect(100, 0, 200, 100))])
        st, b = issue_catalog(self.h, "PO2", (1800, 1900), catalog_id="CAT-ORD",
                              ordering=[{"earlier_receipt_id": rA,
                                         "later_receipt_id": rB}])
        self.assertEqual(st, 201, b)
        self.assertEqual(intervals_of(b["catalog"], rA), [[1800, 1899]])
        self.assertEqual(intervals_of(b["catalog"], rB), [[1801, 1900]])

    def test_flagship_mix_ambiguity_full_coupling(self):
        pid = "PM"
        r1, r2 = make_profile_with_receipts(
            self.h, pid,
            [("M1", "B1", rect(0, 0, 200, 100)),
             ("M2", "B2", rect(200, 0, 400, 100))])
        self.assertEqual(intake(self.h, r1, "IA", 10, 0, pid=pid)[0], 201)
        self.assertEqual(intake(self.h, r2, "IB", 10, 0, pid=pid)[0], 201)
        self.assertEqual(operate(self.h, ["IA", "IB"],
                                [("MC", 4), ("MD", 16)], pid=pid)[0], 201)
        hand_box(self.h, pid, "MC")
        self.assertEqual(register_sample(self.h, "SMP-M", "MC", 4,
                                         [[1900, 1910]], pid=pid)[0], 201)
        st, b = issue_catalog(
            self.h, pid, (1800, 2026), catalog_id="CAT-MIX",
            limits=[{"receipt_id": r2, "year_range": [1850, 1950]}],
            ordering=[{"earlier_receipt_id": r1, "later_receipt_id": r2}])
        self.assertEqual(st, 201, b)
        doc = b["catalog"]
        # 手工推导：SMP 可绑 R1 或 R2；合并所有完整解释后的投影
        self.assertEqual(intervals_of(doc, r1), [[1800, 1910]])
        self.assertEqual(intervals_of(doc, r2), [[1900, 1950]])
        # 见证确实是一份完整解释（绑定到可行回执、年份满足全部约束）
        w = doc["complete_interpretation_witness"]
        self.assertIn(w["binding"]["SMP-M"], (r1, r2))
        ya, yb = w["years"][r1], w["years"][r2]
        self.assertLess(ya, yb)
        if w["binding"]["SMP-M"] == r2:
            self.assertTrue(1900 <= yb <= 1910)
            self.assertTrue(1850 <= yb <= 1950)
        else:
            self.assertTrue(1900 <= ya <= 1910)
            self.assertTrue(1850 <= yb <= 1950)

    def test_rejection_disjoint_and_replay(self):
        self.assertEqual(register_sample(self.h, "S1", "BOX0", 10,
                                         [[1900, 1950]])[0], 201)
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": self.pid,
                "study_year_range": [2000, 2030]}
        st, b = self.h.call("POST", "/api/date-catalogs", body)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "date_catalog_infeasible")
        self.assertEqual(b["error"]["details"]["reason"], "year_infeasible")
        # 没有目录落库
        st, lst = self.h.call("GET", "/api/date-catalogs?profile_id=P1")
        self.assertEqual(lst["catalogs"], [])
        # 同号重试逐字回放拒绝
        st2, b2 = self.h.call("POST", "/api/date-catalogs", body)
        self.assertEqual((st2, b2), (422, b))

    def test_ordering_cycle_rejected(self):
        rA, rB = make_profile_with_receipts(
            self.h, "PCY",
            [("CY1", "BCY1", rect(0, 0, 100, 100)),
             ("CY2", "BCY2", rect(100, 0, 200, 100))])
        st, b = issue_catalog(self.h, "PCY", (1800, 2026),
                              ordering=[{"earlier_receipt_id": rA, "later_receipt_id": rB},
                                        {"earlier_receipt_id": rB, "later_receipt_id": rA}])
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "date_catalog_infeasible")
        self.assertEqual(b["error"]["details"]["reason"], "ordering_cycle")
        self.assertEqual(set(b["error"]["details"]["ordering_cycle"]), {rA, rB})

    def test_request_validation(self):
        # 缺研究范围
        st, b = self.h.call("POST", "/api/date-catalogs",
                            {"req_id": new_req_id(), "profile_id": "P1"})
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "missing_study_year_range")
        # 坏年份
        for bad_study in [[1800], [2000, 1900], [1800.5, 2000], [True, 2000],
                          ["1800", "2000"], [10 ** 13, 10 ** 13 + 1]]:
            st, b = issue_catalog(self.h, "P1", bad_study)
            self.assertEqual(st, 400, (bad_study, b))
        # 未知剖面
        st, b = issue_catalog(self.h, "GHOST", (1800, 2000))
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "profile_not_found")
        # 界限引用未知回执
        st, b = issue_catalog(self.h, "P1", (1800, 2000),
                              limits=[{"receipt_id": "RCP-GHOST",
                                       "year_range": [1900, 1950]}])
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "receipt_not_found")
        # 顺序引用未知回执
        st, b = issue_catalog(self.h, "P1", (1800, 2000),
                              ordering=[["RCP-GHOST", self.rid]])
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "receipt_not_found")
        # 坏顺序结构
        st, b = issue_catalog(self.h, "P1", (1800, 2000), ordering=[["ONLY-ONE"]])
        self.assertEqual(st, 400)
        # 目录编号复用
        self.assertEqual(issue_catalog(self.h, "P1", (1800, 2026),
                                       catalog_id="DUP")[0], 201)
        st, b = issue_catalog(self.h, "P1", (1800, 2026), catalog_id="DUP")
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "catalog_id_exists")

    def test_catalog_idempotent_replay_and_mismatch(self):
        req_id = new_req_id()
        body = {"req_id": req_id, "catalog_id": "CAT-IDEM", "profile_id": "P1",
                "study_year_range": [1800, 2026]}
        st1, b1 = self.h.call("POST", "/api/date-catalogs", body)
        self.assertEqual(st1, 201, b1)
        st2, b2 = self.h.call("POST", "/api/date-catalogs", body)
        self.assertEqual((st2, b2), (201, b1))
        st, b = self.h.call("POST", "/api/date-catalogs",
                            dict(body, study_year_range=[1900, 2000]))
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "request_id_content_mismatch")

    def test_correction_never_rewrites_issued_catalog(self):
        self.assertEqual(register_sample(self.h, "S1", "BOX0", 10,
                                         [[1900, 1950]])[0], 201)
        st, c1 = issue_catalog(self.h, "P1", (1800, 2026), catalog_id="CAT-C1")
        self.assertEqual(st, 201, c1)
        self.assertEqual(intervals_of(c1["catalog"], self.rid), [[1900, 1950]])
        # 更正测量结果
        st, b = correct_result(self.h, "S1", {"year_intervals": [[1960, 1990]]})
        self.assertEqual(st, 200, b)
        self.assertEqual(b["sample"]["version"], 2)
        # 新目录采用新版本
        st, c2 = issue_catalog(self.h, "P1", (1800, 2026), catalog_id="CAT-C2")
        self.assertEqual(st, 201, c2)
        self.assertEqual(intervals_of(c2["catalog"], self.rid), [[1960, 1990]])
        self.assertEqual(c2["catalog"]["adopted_samplings"][0]["version"], 2)
        # 旧目录原样不变（仍采用 v1 依据）
        st, old = self.h.call("GET", "/api/date-catalogs/CAT-C1")
        self.assertEqual(st, 200)
        self.assertEqual(old["catalog"], c1["catalog"])
        self.assertEqual(intervals_of(old["catalog"], self.rid), [[1900, 1950]])
        self.assertEqual(old["catalog"]["adopted_samplings"][0]["version"], 1)
        # 撤销后再签发：无约束
        self.assertEqual(correct_result(self.h, "S1",
                                        {"date_status": "none"})[0], 200)
        st, c3 = issue_catalog(self.h, "P1", (1800, 2026), catalog_id="CAT-C3")
        self.assertEqual(st, 201, c3)
        self.assertEqual(intervals_of(c3["catalog"], self.rid), [[1800, 2026]])

    def test_large_mass_and_year_spans(self):
        # 独立大盒：10^12 mg（SQLite 64 位内），取样用满；年份跨度 2×10^9
        rid = make_profile_with_receipts(self.h, "PL",
                                         [("L", "BL", rect(0, 0, 100, 100))])[0]
        self.assertEqual(intake(self.h, rid, "BIG", 10 ** 12, 0, pid="PL")[0], 201)
        hand_box(self.h, "PL", "BIG")
        st, b = register_sample(self.h, "BIG-S", "BIG", 10 ** 12,
                                [[-10 ** 9, 10 ** 9]], pid="PL")
        self.assertEqual(st, 201, b)
        t0 = time.time()
        st, c = issue_catalog(self.h, "PL", (-2 * 10 ** 9, 2 * 10 ** 9),
                              catalog_id="CAT-BIG")
        self.assertEqual(st, 201, c)
        self.assertLess(time.time() - t0, 5.0)
        self.assertEqual(intervals_of(c["catalog"], rid), [[-10 ** 9, 10 ** 9]])


# ---------------------------------------------------------------------------
# 6. 并发：签发与更正交错，每份目录是单一完整实验室状态快照
# ---------------------------------------------------------------------------

class TestDatingConcurrency(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.pid = "PC"
        r1, r2 = make_profile_with_receipts(
            self.h, self.pid,
            [("C1", "BC1", rect(0, 0, 200, 100)),
             ("C2", "BC2", rect(200, 0, 400, 100))])
        self.r1, self.r2 = r1, r2
        self.assertEqual(intake(self.h, r1, "IA", 10, 0, pid=self.pid)[0], 201)
        self.assertEqual(intake(self.h, r2, "IB", 10, 0, pid=self.pid)[0], 201)
        self.assertEqual(operate(self.h, ["IA", "IB"],
                                [("MC", 4), ("MD", 16)], pid=self.pid)[0], 201)
        hand_box(self.h, self.pid, "MC")
        self.assertEqual(register_sample(self.h, "SMP", "MC", 4,
                                         [[1900, 1910]], pid=self.pid)[0], 201)
        st, c0 = issue_catalog(self.h, self.pid, (1800, 2026), catalog_id="CAT-C0")
        self.assertEqual(st, 201, c0)
        self.c0_doc = c0["catalog"]

    def tearDown(self):
        self.h.stop()

    def test_concurrent_issues_and_corrections_keep_snapshots_consistent(self):
        # 8 个并发更正，各自写入不同区间版本；12 个并发签发（不同编号/req）。
        # 全部任务一次性提交到线程池，使更正与签发真正交错受理。
        jobs = []
        for i in range(8):
            jobs.append(("correction", new_req_id(), {
                "year_intervals": [[1900 + i, 1920 + i]]}))
        for i in range(12):
            jobs.append(("issue", new_req_id(), {
                "catalog_id": f"CAT-RACE-{i:02d}",
                "profile_id": self.pid,
                "study_year_range": [1800, 2026]}))

        def run(job):
            kind, req_id, fields = job
            body = dict(fields)
            body["req_id"] = req_id
            if kind == "correction":
                return kind, self.h.call(
                    "POST", "/api/date-samples/SMP/date-result", body)
            return kind, self.h.call("POST", "/api/date-catalogs", body)

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(run, jobs))

        corr_results = [r for kind, r in results if kind == "correction"]
        issue_results = [r for kind, r in results if kind == "issue"]
        self.assertTrue(all(st == 200 for st, _ in corr_results), corr_results)
        self.assertTrue(all(st == 201 for st, _ in issue_results),
                        [r[0] for r in issue_results])
        # 每个签发响应都带回其请求的固定目录编号
        issued_ids = {b["catalog"]["catalog_id"] for _, b in issue_results}
        self.assertEqual(issued_ids, {f"CAT-RACE-{i:02d}" for i in range(12)})

        # 所有签发目录都能原样查到；其 adopted 快照版本与库内该版本区间完全一致
        conn = sqlite3.connect(self.h.db_path)
        try:
            for i in range(12):
                cid = f"CAT-RACE-{i:02d}"
                st, b = self.h.call("GET", f"/api/date-catalogs/{cid}")
                self.assertEqual(st, 200, b)
                doc = b["catalog"]
                adopted = doc["adopted_samplings"][0]
                db_ivs = conn.execute(
                    "SELECT year_lo,year_hi FROM date_sample_intervals "
                    "WHERE sample_id='SMP' AND version=? ORDER BY seq",
                    (adopted["version"],)).fetchall()
                db_pairs = [[a, b2] for a, b2 in db_ivs]
                self.assertEqual(adopted["year_intervals"], db_pairs,
                                 (cid, adopted["version"], adopted["year_intervals"], db_pairs))
                # 该目录的可能年份必须与其快照测量一致（单一状态求解）
                if adopted["date_status"] == "measured":
                    flat = [iv for pair in adopted["year_intervals"] for iv in pair]
                    for py in doc["possible_years"]:
                        for lo, hi in py["year_intervals"]:
                            self.assertGreaterEqual(hi, 1800)
                            self.assertLessEqual(lo, 2026)
            # 初始目录 CAT-C0 仍逐字不变（v1 依据 [1900,1910]）。
            # 注意：C0 未给先后/界限，MC 中取样可归属 r1 或 r2，故两张回执的
            # 可能年份并集都是整个研究范围；但快照采用的实验室依据仍是 v1 区间。
            row = conn.execute("SELECT document_json FROM date_catalogs WHERE catalog_id='CAT-C0'").fetchone()
            self.assertEqual(json.loads(row[0]), self.c0_doc)
            self.assertEqual(self.c0_doc["adopted_samplings"][0]["version"], 1)
            self.assertEqual(self.c0_doc["adopted_samplings"][0]["year_intervals"],
                             [[1900, 1910]])
            self.assertEqual(intervals_of(self.c0_doc, self.r1), [[1800, 2026]])
            self.assertEqual(intervals_of(self.c0_doc, self.r2), [[1800, 2026]])
            # 版本链完整：v1 + 8 个更正版本
            versions = [r[0] for r in conn.execute(
                "SELECT version FROM date_sample_versions WHERE sample_id='SMP' ORDER BY version")]
            self.assertEqual(versions, list(range(1, 10)))
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 7. 重启持久化（真实子进程）
# ---------------------------------------------------------------------------

class TestDatingRestart(unittest.TestCase):
    def _start(self, db_path, port_file):
        if os.path.exists(port_file):
            os.remove(port_file)
        log_path = os.path.join(os.path.dirname(db_path), "dating-server.log")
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

    def test_dating_state_survives_restart_and_work_continues(self):
        tmpdir = tempfile.mkdtemp(prefix="archaeo-dating-restart-")
        db_path = os.path.join(tmpdir, "d.db")
        pf1, pf2 = os.path.join(tmpdir, "p1"), os.path.join(tmpdir, "p2")
        proc = None
        try:
            proc, base = self._start(db_path, pf1)

            def call(method, path, body=None):
                return http_call(base, method, path, body)

            st, b = call("POST", "/api/profiles",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "bounds": rect(0, 0, 100, 100)})
            self.assertEqual(st, 201, b)
            for iid, d in (("DL1", "L"), ("DR1", "R")):
                self.assertEqual(call("POST", "/api/images", {
                    "req_id": new_req_id(), "image_id": iid, "profile_id": "P1",
                    "batch": "DB1", "direction": d, "rect": rect(0, 0, 100, 100)})[0], 201)
                self.assertEqual(call("POST", f"/api/images/{iid}/verify",
                                      {"req_id": new_req_id()})[0], 200)
            st, b = call("POST", "/api/extractions",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "rect": rect(0, 0, 100, 100)})
            self.assertEqual(st, 201, b)
            rid = b["receipt"]["receipt_id"]
            self.assertEqual(call("POST", "/api/sample-intakes", {
                "req_id": new_req_id(), "receipt_id": rid, "box_id": "B0",
                "net_weight_mg": 50, "min_reserve_mg": 0})[0], 201)
            st, b = call("POST", "/api/test-orders",
                         {"req_id": new_req_id(), "profile_id": "P1", "box_ids": ["B0"]})
            self.assertEqual(st, 201, b)
            oid = b["order"]["order_id"]
            self.assertEqual(call("POST", f"/api/test-orders/{oid}/handover",
                                 {"req_id": new_req_id()})[0], 200)
            st, b = call("POST", "/api/date-samples", {
                "req_id": new_req_id(), "sample_id": "DS1", "box_id": "B0",
                "used_mg": 7, "year_intervals": [[1900, 1950]]})
            self.assertEqual(st, 201, b)
            st, c = call("POST", "/api/date-catalogs", {
                "req_id": new_req_id(), "catalog_id": "CAT-R1", "profile_id": "P1",
                "study_year_range": [1800, 2026]})
            self.assertEqual(st, 201, c)
            doc1 = c["catalog"]
            self.assertEqual(intervals_of(doc1, rid), [[1900, 1950]])

            self._stop(proc)
            proc = None

            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM date_samples").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM date_catalogs").fetchone()[0], 1)
                self.assertEqual(conn.execute(
                    "SELECT year_hi FROM date_sample_intervals WHERE sample_id='DS1'").fetchone()[0], 1950)
            finally:
                conn.close()

            proc, base2 = self._start(db_path, pf2)

            def call2(method, path, body=None):
                return http_call(base2, method, path, body)

            st, b = call2("GET", "/api/date-catalogs/CAT-R1")
            self.assertEqual(st, 200, b)
            self.assertEqual(b["catalog"], doc1)  # 原样
            st, b = call2("GET", "/api/date-samples/DS1")
            self.assertEqual(st, 200)
            self.assertEqual(b["sample"]["year_intervals"], [[1900, 1950]])
            # 重启后继续办理：更正测量并签发新目录
            st, b = call2("POST", "/api/date-samples/DS1/date-result",
                          {"req_id": new_req_id(), "year_intervals": [[1970, 1999]]})
            self.assertEqual(st, 200, b)
            self.assertEqual(b["version"], 2)
            st, c2 = call2("POST", "/api/date-catalogs", {
                "req_id": new_req_id(), "catalog_id": "CAT-R2", "profile_id": "P1",
                "study_year_range": [1800, 2026]})
            self.assertEqual(st, 201, c2)
            self.assertEqual(intervals_of(c2["catalog"], rid), [[1970, 1999]])
            st, old = call2("GET", "/api/date-catalogs/CAT-R1")
            self.assertEqual(old["catalog"], doc1)  # 旧目录仍未改写
        finally:
            if proc is not None:
                self._stop(proc)
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
