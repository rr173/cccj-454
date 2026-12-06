#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
保护性回填（铺填 / 揭开）子系统自动化测试（标准库 unittest，亦可被 pytest 收集）。

运行：
    cd /workspace/archaeo_service
    python3 -m unittest test_backfill -v
    python3 test_backfill.py

覆盖：
  1. 坐标压缩层状内核 + 与独立逐毫米朴素 oracle 的 250 组随机序列对拍；
  2. 料库批次登记/校验/守恒；
  3. 铺填规则（裸面隔离、隔离上填料、跨回执、越界、余量、整笔拒绝、幂等）；
  4. 揭开规则（统一保留厚度、部分填料揭除、隔离层完整/一并取走、
     切隔离拒绝、超厚拒绝、空揭拒绝、异构范围、局部失败整笔回滚）；
  5. 领班矩形层状查询、作业单据、库管台账明细；
  6. 并发串行化（20 笔互不相交铺填、12 笔争用同一体积仅 1 笔成功、
     10 笔同块隔离铺填仅 1 笔成功、同 req_id 并发单效、混合压测守恒）；
  7. 真实子进程杀进程后同库重启续办；
  8. 10^7 mm 坐标 / 10^18 mm³ 精确整数大范围用例。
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

SERVER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")


# ---------------------------------------------------------------------------
# HTTP 客户端与测试夹具
# ---------------------------------------------------------------------------

def http_call(base: str, method: str, path: str, body=None, timeout: int = 20):
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"raw": raw}


def new_req_id() -> str:
    return uuid.uuid4().hex


def R(x0, y0, x1, y1):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


class BFServerHarness:
    """后台线程真实 HTTP 服务 + 临时 SQLite（端口系统分配）。"""

    def __init__(self):
        self.tmpdir = tempfile.mkdtemp(prefix="archaeo-bf-test-")
        self.db_path = os.path.join(self.tmpdir, "test.db")
        server.init_db(self.db_path)
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.ArchaeoHandler)
        self.httpd.db_path = os.path.abspath(self.db_path)
        self.httpd.quiet = True
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def call(self, method, path, body=None):
        return http_call(self.base, method, path, body)

    def stop(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.thread.join(timeout=10)
        finally:
            shutil.rmtree(self.tmpdir, ignore_errors=True)


class BFCase(unittest.TestCase):
    def setUp(self):
        self.h = BFServerHarness()
        self.base = self.h.base

    def tearDown(self):
        self.h.stop()

    def call(self, method, path, body=None):
        return self.h.call(method, path, body)

    # -- 现场准备：剖面 + 同批次左右核验影像 + 剥取回执 ----------------------

    def prepare_site(self, pid="P1", bounds=(0, 0, 400, 400),
                     ext_rects=((0, 0, 200, 400), (200, 0, 400, 400)),
                     image_rect=None, ev_batch="EV1"):
        st, b = self.call("POST", "/api/profiles", {
            "req_id": new_req_id(), "profile_id": pid, "bounds": R(*bounds)})
        self.assertEqual(st, 201, b)
        ir = image_rect if image_rect is not None else bounds
        for iid, direction in ((f"L-{pid}", "L"), (f"R-{pid}", "R")):
            st, b = self.call("POST", "/api/images", {
                "req_id": new_req_id(), "image_id": iid, "profile_id": pid,
                "batch": ev_batch, "direction": direction, "rect": R(*ir)})
            self.assertEqual(st, 201, b)
            st, b = self.call("POST", f"/api/images/{iid}/verify",
                              {"req_id": new_req_id()})
            self.assertEqual(st, 200, b)
        rids = []
        for er in ext_rects:
            st, b = self.call("POST", "/api/extractions", {
                "req_id": new_req_id(), "profile_id": pid, "rect": R(*er)})
            self.assertEqual(st, 201, b)
            rids.append(b["receipt"]["receipt_id"])
        return rids

    # -- 回填快捷操作 --------------------------------------------------------

    def add_batch(self, bid, purpose="isolation", volume=10 ** 12, reusable=True,
                  req_id=None, **extra):
        body = {"req_id": req_id or new_req_id(), "batch_id": bid,
                "purpose": purpose, "initial_volume_mm3": volume,
                "reusable": reusable}
        body.update(extra)
        return self.call("POST", "/api/backfill/batches", body)

    def place(self, pid, bid, rect, thickness, req_id=None, path="/api/backfill/placements",
              **extra):
        body = {"req_id": req_id or new_req_id(), "profile_id": pid,
                "batch_id": bid, "rect": R(*rect) if isinstance(rect, tuple) else rect,
                "thickness_mm": thickness}
        body.update(extra)
        return self.call("POST", path, body)

    def uncover(self, pid, rect, retain, req_id=None,
                path="/api/backfill/uncovers", **extra):
        body = {"req_id": req_id or new_req_id(), "profile_id": pid,
                "rect": R(*rect) if isinstance(rect, tuple) else rect,
                "retain_thickness_mm": retain}
        body.update(extra)
        return self.call("POST", path, body)

    def bf_query(self, pid="P1", q=None):
        path = f"/api/backfill/query?profile_id={pid}"
        if q is not None:
            path += f"&x0={q[0]}&y0={q[1]}&x1={q[2]}&y1={q[3]}"
        return self.call("GET", path)

    def get_batches(self):
        return self.call("GET", "/api/backfill/batches")

    def get_batch(self, bid):
        return self.call("GET", f"/api/backfill/batches/{bid}")

    def get_op(self, oid):
        return self.call("GET", f"/api/backfill/operations/{oid}")

    def list_ops(self, pid=None):
        path = "/api/backfill/operations" + (f"?profile_id={pid}" if pid else "")
        return self.call("GET", path)

    def batch_balance(self, bid):
        st, b = self.get_batch(bid)
        self.assertEqual(st, 200, b)
        return b["batch"]

    def db_scalar(self, sql, params=()):
        conn = sqlite3.connect(self.h.db_path)
        try:
            return conn.execute(sql, params).fetchone()[0]
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 1. 层状内核纯单元测试 + 朴素 oracle 随机对拍
# ---------------------------------------------------------------------------

class TestBackfillKernel(unittest.TestCase):
    def test_compressed_grid_cell_count_independent_of_scale(self):
        # 10^7 mm 尺度与小坐标产生同量级单元数；面积为精确整数。
        W, H = 10_000_000, 8_000_000
        extractions = [{"receipt_id": "R1", "rect": R(0, 0, W, H)}]
        ops_rects = [R(1_000_000, 1_000_000, 2_000_000, 2_000_000),
                     R(5_000_000, 3_000_000, 7_000_000, 6_000_000)]
        cells = server.bf_build_cells(extractions, ops_rects)
        self.assertLessEqual(len(cells), (2 + 4) ** 2)
        self.assertEqual(sum(c["area"] for c in cells), W * H)
        # ±10^12 坐标同样不展开
        big = server.bf_build_cells(
            [{"receipt_id": "R1", "rect": R(-10 ** 12, -10 ** 12, 10 ** 12, 10 ** 12)}],
            [R(-1, -1, 1, 1)])
        self.assertEqual(sum(c["area"] for c in big), (2 * 10 ** 12) ** 2)

    def test_inner_keep_truncation_hand_math(self):
        batches = {"ISO": {"purpose": "isolation"}, "F1": {"purpose": "fill"},
                    "F2": {"purpose": "fill"}}
        ex = [{"receipt_id": "R1", "rect": R(0, 0, 10, 10)}]
        ops = [
            {"kind": "place", "rect": R(0, 0, 10, 10), "batch_id": "ISO",
             "thickness_mm": 10},
            {"kind": "place", "rect": R(0, 0, 10, 10), "batch_id": "F1",
             "thickness_mm": 3},
            {"kind": "place", "rect": R(0, 0, 10, 10), "batch_id": "F2",
             "thickness_mm": 7},
            {"kind": "uncover", "rect": R(0, 0, 10, 10),
             "retain_thickness_mm": 12},
        ]
        cells = server.bf_build_cells(ex, [o["rect"] for o in ops])
        server.bf_replay(cells, ops, batches)
        self.assertEqual(len(cells), 1)
        self.assertEqual(server.bf_stack_sig(cells[0]["layers"]),
                         (("ISO", "isolation", 10), ("F1", "fill", 2)))

    def test_random_sequences_against_naive_unit_oracle(self):
        for seed in range(250):
            with self.subTest(seed=seed):
                self._run_oracle(seed)

    def _run_oracle(self, seed):
        rnd = random.Random(seed * 7919 + 13)
        W = H = rnd.choice([4, 5, 6, 8])
        batches = {
            "ISO-R": {"purpose": "isolation", "reusable": True},
            "ISO-X": {"purpose": "isolation", "reusable": False},
            "FILL-R": {"purpose": "fill", "reusable": True},
            "FILL-X": {"purpose": "fill", "reusable": False},
        }
        iso_ids = ["ISO-R", "ISO-X"]
        fill_ids = ["FILL-R", "FILL-X"]
        naive = {(x, y): [] for x in range(W) for y in range(H)}
        ops = []

        def rand_rect():
            x0 = rnd.randrange(0, W)
            x1 = rnd.randrange(x0 + 1, W + 1)
            y0 = rnd.randrange(0, H)
            y1 = rnd.randrange(y0 + 1, H + 1)
            return R(x0, y0, x1, y1)

        def unit_cells(r):
            return [(x, y) for x in range(r["x0"], r["x1"])
                    for y in range(r["y0"], r["y1"])]

        for _ in range(rnd.randint(20, 45)):
            kind = rnd.choices(["iso", "fill", "uncover", "clear"],
                               weights=[3, 3, 3, 1])[0]
            r = rand_rect()
            cs = unit_cells(r)
            if kind == "iso":
                if all(not naive[p] for p in cs):
                    bid = rnd.choice(iso_ids)
                    t = rnd.randint(1, 4)
                    ops.append({"kind": server.BF_KIND_PLACE, "rect": r,
                                "batch_id": bid, "thickness_mm": t})
                    for p in cs:
                        naive[p].append([bid, "isolation", t])
            elif kind == "fill":
                if all(naive[p] and naive[p][0][1] == "isolation" for p in cs):
                    bid = rnd.choice(fill_ids)
                    t = rnd.randint(1, 4)
                    ops.append({"kind": server.BF_KIND_PLACE, "rect": r,
                                "batch_id": bid, "thickness_mm": t})
                    for p in cs:
                        naive[p].append([bid, "fill", t])
            elif kind == "uncover":
                heights = {p: sum(s[2] for s in naive[p]) for p in cs}
                iso_t = {p: (naive[p][0][2]
                             if naive[p] and naive[p][0][1] == "isolation" else 0)
                         for p in cs}
                allowed = []
                for target in range(0, max(heights.values()) + 1):
                    if all(heights[p] >= target and not (0 < target < iso_t[p])
                           for p in cs) and any(heights[p] > target for p in cs):
                        allowed.append(target)
                if allowed:
                    target = rnd.choice(allowed)
                    ops.append({"kind": server.BF_KIND_UNCOVER, "rect": r,
                                "retain_thickness_mm": target})
                    for p in cs:
                        kept = 0
                        new_stack = []
                        for bid, pur, th in naive[p]:
                            keep = min(th, max(0, target - kept))
                            if keep > 0:
                                new_stack.append([bid, pur, keep])
                            kept += keep
                        naive[p] = new_stack
            else:  # clear：该矩形内有材料时整段降到 0
                if any(naive[p] for p in cs):
                    ops.append({"kind": server.BF_KIND_UNCOVER, "rect": r,
                                "retain_thickness_mm": 0})
                    for p in cs:
                        naive[p] = []

        extractions = [{"receipt_id": "R1", "rect": R(0, 0, W, H)}]
        cells = server.bf_build_cells(extractions, [o["rect"] for o in ops])
        server.bf_replay(cells, ops, batches)

        kernel_vol = {}
        for c in cells:
            sig = server.bf_stack_sig(c["layers"])
            # 压缩单元覆盖的每个朴素单位格必须与内核栈完全一致
            for x in range(c["x0"], c["x1"]):
                for y in range(c["y0"], c["y1"]):
                    naive_sig = tuple((b, p, t) for b, p, t in naive[(x, y)])
                    self.assertEqual(
                        sig, naive_sig,
                        msg=f"seed={seed} cell=({c['x0']},{c['y0']},{c['x1']},{c['y1']}) "
                            f"kernel={sig} naive={naive_sig} ops={ops}")
            for seg in c["layers"]:
                v = int(seg["thickness_mm"]) * c["area"]
                kernel_vol[seg["batch_id"]] = kernel_vol.get(seg["batch_id"], 0) + v

        naive_vol = {}
        for stack in naive.values():
            for bid, _pur, t in stack:
                naive_vol[bid] = naive_vol.get(bid, 0) + t  # 单位格面积=1 mm²
        self.assertEqual(kernel_vol, naive_vol, msg=f"seed={seed} volume mismatch")


# ---------------------------------------------------------------------------
# 2. 料库批次登记与校验
# ---------------------------------------------------------------------------

class TestBackfillBatchApi(BFCase):
    def test_register_list_detail_and_conservation(self):
        st, b = self.add_batch("ISO-01", "isolation", 1_000_000, True)
        self.assertEqual(st, 201, b)
        batch = b["batch"]
        self.assertEqual(batch["batch_id"], "ISO-01")
        self.assertEqual(batch["purpose"], "isolation")
        self.assertEqual(batch["purpose_cn"], "隔离料")
        self.assertTrue(batch["reusable"])
        self.assertEqual(batch["available_volume_mm3"], 1_000_000)
        self.assertEqual(batch["on_site_volume_mm3"], 0)
        self.assertEqual(batch["scrapped_volume_mm3"], 0)
        self.assertTrue(batch["conservation"]["ok"])

        st, b = self.add_batch("FILL-02", "填料", 500_000, False)
        self.assertEqual(st, 201, b)
        self.assertEqual(b["batch"]["purpose"], "fill")
        self.assertEqual(b["batch"]["purpose_cn"], "填料")
        self.assertFalse(b["batch"]["reusable"])

        st, b = self.get_batches()
        self.assertEqual(st, 200)
        self.assertEqual({x["batch_id"] for x in b["batches"]}, {"ISO-01", "FILL-02"})
        self.assertTrue(b["totals"]["all_conservation_ok"])
        self.assertEqual(b["totals"]["initial_volume_mm3"], 1_500_000)

        st, b = self.get_batch("ISO-01")
        self.assertEqual(st, 200)
        self.assertEqual(b["batch"]["batch_id"], "ISO-01")
        self.assertEqual(b["movements"], [])

    def test_batch_validation_errors(self):
        self.prepare_site()
        # 缺批号
        st, b = self.call("POST", "/api/backfill/batches",
                          {"req_id": new_req_id(), "purpose": "isolation",
                           "initial_volume_mm3": 100, "reusable": True})
        self.assertEqual(st, 400)
        # 非法用途
        st, b = self.add_batch("B1", "gravel", 100, True)
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "invalid_purpose")
        # 体积：0 / 负数 / 浮点 / 字符串 / 布尔 / 超 64 位
        for bad in (0, -1, 1.5, "100", True, 2 ** 63):
            st, b = self.add_batch(f"B-{uuid.uuid4().hex[:8]}", "isolation", bad, True)
            self.assertEqual(st, 400, (bad, st, b))
        # reusable 非法
        st, b = self.add_batch("B-R", "fill", 100, "maybe")
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "invalid_reusable")
        # 批号含 '/'
        st, b = self.add_batch("A/B", "fill", 100, True)
        self.assertEqual(st, 400)

    def test_duplicate_batch_id_rejected_even_after_use(self):
        self.prepare_site()
        self.assertEqual(self.add_batch("DUP", "isolation", 10 ** 9, True)[0], 201)
        # 同号再登记 -> 409
        st, b = self.add_batch("DUP", "fill", 1000, False)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "backfill_batch_exists")
        # 铺填使用后批号仍不可复用
        st, b = self.place("P1", "DUP", (0, 0, 100, 100), 2)
        self.assertEqual(st, 201, b)
        st, b = self.add_batch("DUP", "isolation", 1000, True)
        self.assertEqual(st, 409)

    def test_unknown_batch_place_404(self):
        self.prepare_site(ext_rects=((0, 0, 400, 400),))
        st, b = self.place("P1", "GHOST", (0, 0, 10, 10), 1)
        self.assertEqual(st, 404)
        self.assertEqual(b["error"]["code"], "backfill_batch_not_found")

    def test_unknown_batch_and_op_queries_404(self):
        self.assertEqual(self.get_batch("NOPE")[0], 404)
        self.assertEqual(self.get_op("BF-NOPE")[0], 404)


# ---------------------------------------------------------------------------
# 3. 铺填规则
# ---------------------------------------------------------------------------

class TestBackfillPlaceRules(BFCase):
    def setUp(self):
        super().setUp()
        self.rids = self.prepare_site()
        self.assertEqual(self.add_batch("ISO", "isolation", 10 ** 12, True)[0], 201)
        self.assertEqual(self.add_batch("FILL-R", "fill", 10 ** 12, True)[0], 201)
        self.assertEqual(self.add_batch("FILL-X", "fill", 10 ** 12, False)[0], 201)

    def test_place_isolation_success_shape_and_balances(self):
        st, b = self.place("P1", "ISO", (0, 0, 200, 200), 10)
        self.assertEqual(st, 201, b)
        op = b["operation"]
        self.assertEqual(op["kind"], "place")
        self.assertEqual(op["kind_cn"], "铺填")
        self.assertEqual(op["total_volume_mm3"], 200 * 200 * 10)
        self.assertEqual(op["area_mm2"], 40000)
        self.assertEqual(op["crossed_receipt_ids"], [self.rids[0]])
        self.assertEqual(op["lines"][0]["disposition"], "placed")
        self.assertEqual(op["lines"][0]["volume_mm3"], 400000)
        self.assertEqual(b["batch"]["available_volume_mm3"], 10 ** 12 - 400000)
        self.assertEqual(b["batch"]["on_site_volume_mm3"], 400000)
        # 作业编号可查
        st, d = self.get_op(op["op_id"])
        self.assertEqual(st, 200)
        self.assertEqual(d["operation"]["op_id"], op["op_id"])
        # 领班矩形查询：从内到外
        st, q = self.bf_query(q=(0, 0, 200, 200))
        self.assertEqual(st, 200, q)
        self.assertTrue(q["areas_mm2"]["area_conserved"])
        regions = [r for r in q["regions"]
                   if r["rect"] == R(0, 0, 200, 200)]
        self.assertEqual(len(regions), 1)
        reg = regions[0]
        self.assertEqual(reg["total_thickness_mm"], 10)
        self.assertEqual([l["batch_id"] for l in reg["layers"]], ["ISO"])
        self.assertEqual(reg["layers"][0]["purpose_cn"], "隔离料")
        self.assertTrue(reg["layers"][0]["reusable"])
        self.assertEqual(q["volume_by_batch_mm3"],
                         [{"batch_id": "ISO", "purpose": "isolation",
                           "purpose_cn": "隔离料", "reusable": True,
                           "on_site_volume_in_range_mm3": 400000}])

    def test_isolation_on_existing_layer_rejected_atomically(self):
        st, b = self.place("P1", "ISO", (0, 0, 200, 200), 10)
        self.assertEqual(st, 201, b)
        before = self.batch_balance("ISO")
        ops_before = self.list_ops("P1")[1]["operations"]
        # 与已有隔离区正面积交的矩形
        st, b = self.place("P1", "ISO", (100, 100, 300, 300), 5)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "isolation_requires_bare_face")
        self.assertIn("violating_regions", b["error"]["details"])
        # 余额与作业数不变
        after = self.batch_balance("ISO")
        self.assertEqual(after["available_volume_mm3"], before["available_volume_mm3"])
        self.assertEqual(after["on_site_volume_mm3"], before["on_site_volume_mm3"])
        ops_after = self.list_ops("P1")[1]["operations"]
        self.assertEqual(len(ops_after), len(ops_before))
        # 同 req_id 重试逐字回放拒绝
        req = new_req_id()
        body = {"req_id": req, "profile_id": "P1", "batch_id": "ISO",
                "rect": R(100, 100, 300, 300), "thickness_mm": 5}
        st1, b1 = self.call("POST", "/api/backfill/placements", body)
        st2, b2 = self.call("POST", "/api/backfill/placements", body)
        self.assertEqual((st1, st2), (422, 422))
        self.assertEqual(b1, b2)

    def test_fill_without_isolation_rejected(self):
        # R2 上半 [200,0,400,200] 从未铺料
        st, b = self.place("P1", "FILL-R", (200, 0, 400, 200), 3)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "fill_requires_isolation_layer")
        bal = self.batch_balance("FILL-R")
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12)
        self.assertEqual(bal["on_site_volume_mm3"], 0)

    def test_fill_on_isolation_stacks_inner_to_outer(self):
        self.assertEqual(self.place("P1", "ISO", (0, 0, 200, 200), 10)[0], 201)
        self.assertEqual(self.place("P1", "FILL-R", (0, 0, 200, 200), 3)[0], 201)
        st, b = self.place("P1", "FILL-X", (0, 0, 200, 200), 7)
        self.assertEqual(st, 201, b)
        st, q = self.bf_query(q=(0, 0, 200, 200))
        reg = [r for r in q["regions"] if r["rect"] == R(0, 0, 200, 200)][0]
        self.assertEqual(reg["total_thickness_mm"], 20)
        self.assertEqual(
            [(l["batch_id"], l["thickness_mm"], l["purpose"]) for l in reg["layers"]],
            [("ISO", 10, "isolation"), ("FILL-R", 3, "fill"), ("FILL-X", 7, "fill")])
        # 各批次现场量
        bals = {x["batch_id"]: x for x in self.get_batches()[1]["batches"]}
        self.assertEqual(bals["ISO"]["on_site_volume_mm3"], 400000)
        self.assertEqual(bals["FILL-R"]["on_site_volume_mm3"], 120000)
        self.assertEqual(bals["FILL-X"]["on_site_volume_mm3"], 280000)

    def test_place_rect_crosses_multiple_receipts(self):
        # 下半条带 [0,200,400,400] 横跨 R1/R2 两张回执
        st, b = self.place("P1", "ISO", (0, 200, 400, 400), 5)
        self.assertEqual(st, 201, b)
        self.assertEqual(set(b["operation"]["crossed_receipt_ids"]), set(self.rids))
        self.assertEqual(b["operation"]["total_volume_mm3"], 400 * 200 * 5)
        st, q = self.bf_query(q=(0, 200, 400, 400))
        self.assertEqual(st, 200)
        self.assertEqual(set(q["crossed_receipt_ids"]), set(self.rids))
        # 合并分区按回执分开（两条同栈区域，各属一张回执）
        receipt_regions = [r for r in q["regions"] if r["receipt_id"] is not None]
        self.assertEqual(len(receipt_regions), 2)
        self.assertTrue(all(r["total_thickness_mm"] == 5 for r in receipt_regions))

    def test_scope_outside_extraction_rejected_with_regions(self):
        # 准备第三个只剥了一小块的剖面
        rids3 = self.prepare_site(pid="P3", bounds=(0, 0, 100, 100),
                                   ext_rects=((10, 10, 60, 60),))
        st, b = self.place("P3", "ISO", (0, 0, 100, 100), 1)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "backfill_scope_not_extracted")
        outside = b["error"]["details"]["outside_regions"]
        # 越界部分合并后面积 = 10000 - 50*50 = 7500
        self.assertEqual(sum(server.rect_area(x["rect"]) for x in outside), 7500)
        # 整块落在剥取区内但跨边界一点也不行
        st, b = self.place("P3", "ISO", (10, 10, 61, 60), 1)
        self.assertEqual(st, 422)
        # 恰好等于剥取矩形 -> 成功
        st, b = self.place("P3", "ISO", (10, 10, 60, 60), 2)
        self.assertEqual(st, 201, b)
        self.assertEqual(b["operation"]["crossed_receipt_ids"], rids3)

    def test_rect_outside_profile_400(self):
        st, b = self.place("P1", "ISO", (-10, 0, 100, 100), 1)
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "rect_outside_profile")

    def test_insufficient_volume_409_and_no_partial_deduction(self):
        self.assertEqual(self.add_batch("TINY", "isolation", 1000, True)[0], 201)
        # 需要 100*100*2 = 20000 > 1000
        st, b = self.place("P1", "TINY", (0, 0, 100, 100), 2)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "backfill_batch_volume_insufficient")
        d = b["error"]["details"]
        self.assertEqual(d["required_volume_mm3"], 20000)
        self.assertEqual(d["available_volume_mm3"], 1000)
        self.assertEqual(d["shortfall_mm3"], 19000)
        bal = self.batch_balance("TINY")
        self.assertEqual(bal["available_volume_mm3"], 1000)
        self.assertEqual(bal["on_site_volume_mm3"], 0)
        self.assertEqual(self.list_ops("P1")[1]["operations"], [])

    def test_bad_thickness_rejected(self):
        for bad in (0, -3, 1.0, "5", True):
            st, b = self.place("P1", "ISO", (0, 0, 10, 10), bad)
            self.assertEqual(st, 400, (bad, st, b))
            self.assertIn(b["error"]["code"],
                           ("invalid_thickness", "invalid_json"))

    def test_place_idempotent_replay_and_content_mismatch(self):
        body = {"req_id": "bf-place-req-1", "profile_id": "P1", "batch_id": "ISO",
                "rect": R(0, 0, 50, 50), "thickness_mm": 4}
        st1, b1 = self.call("POST", "/api/backfill/placements", body)
        st2, b2 = self.call("POST", "/api/backfill/placements", dict(body))
        self.assertEqual((st1, st2), (201, 201))
        self.assertEqual(b1["operation"]["op_id"], b2["operation"]["op_id"])
        self.assertEqual(b1, b2)
        # 同号不同内容
        body2 = dict(body, thickness_mm=9)
        st, b = self.call("POST", "/api/backfill/placements", body2)
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "request_id_content_mismatch")
        # 只产生一笔作业、只扣一次
        ops = self.list_ops("P1")[1]["operations"]
        self.assertEqual(len(ops), 1)
        bal = self.batch_balance("ISO")
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12 - 50 * 50 * 4)

    def test_batch_shared_across_profiles(self):
        rids2 = self.prepare_site(pid="P2", bounds=(0, 0, 100, 100),
                                  ext_rects=((0, 0, 100, 100),))
        st, b1 = self.place("P1", "ISO", (0, 0, 100, 100), 1)
        self.assertEqual(st, 201, b1)
        st, b2 = self.place("P2", "ISO", (0, 0, 100, 100), 2)
        self.assertEqual(st, 201, b2)
        bal = self.batch_balance("ISO")
        # 同一料库：两剖面现场留存合计 10000*1 + 10000*2 = 30000
        self.assertEqual(bal["on_site_volume_mm3"], 30000)
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12 - 30000)
        st, q1 = self.bf_query(pid="P1", q=(0, 0, 100, 100))
        st, q2 = self.bf_query(pid="P2", q=(0, 0, 100, 100))
        self.assertEqual(q1["volume_total_mm3"], 10000)
        self.assertEqual(q2["volume_total_mm3"], 20000)

    def test_large_scale_exact_integer_volume(self):
        # 10^7 mm 坐标、10^4 mm 厚度 -> 10^18 mm³，全程整数成块
        self.h.stop()  # 重建一个大尺度夹具
        self.h = BFServerHarness()
        self.base = self.h.base
        bounds = (0, 0, 10_000_000, 10_000_000)
        rids = self.prepare_site(pid="BIG", bounds=bounds, ext_rects=(bounds,),
                                  image_rect=bounds)
        self.assertEqual(self.add_batch("BIGISO", "isolation", 10 ** 18, True)[0], 201)
        st, b = self.place("BIG", "BIGISO", bounds, 10_000)
        self.assertEqual(st, 201, b)
        self.assertEqual(b["operation"]["total_volume_mm3"], 10 ** 18)
        bal = self.batch_balance("BIGISO")
        self.assertEqual(bal["available_volume_mm3"], 0)
        self.assertEqual(bal["on_site_volume_mm3"], 10 ** 18)
        st, q = self.bf_query(pid="BIG", q=bounds)
        self.assertEqual(st, 200, q)
        self.assertEqual(q["volume_total_mm3"], 10 ** 18)
        self.assertTrue(q["areas_mm2"]["area_conserved"])
        self.assertEqual(len(q["regions"]), 1)
        self.assertEqual(q["regions"][0]["layers"][0]["thickness_mm"], 10_000)


# ---------------------------------------------------------------------------
# 4. 揭开规则与退库/报废
# ---------------------------------------------------------------------------

class TestBackfillUncoverRules(BFCase):
    def setUp(self):
        super().setUp()
        # 整张 400×400 都已剥取（单一回执），各子矩形测试都落在已剥取区内。
        self.rids = self.prepare_site(bounds=(0, 0, 400, 400),
                                      ext_rects=((0, 0, 400, 400),))
        self.assertEqual(self.add_batch("ISO-RE", "isolation", 10 ** 12, True)[0], 201)
        self.assertEqual(self.add_batch("ISO-X", "isolation", 10 ** 12, False)[0], 201)
        self.assertEqual(self.add_batch("FILL-RE", "fill", 10 ** 12, True)[0], 201)
        self.assertEqual(self.add_batch("FILL-X", "fill", 10 ** 12, False)[0], 201)
        # 标准栈：ISO 10 + 可复用填料 3 + 报废填料 7（矩形 200×200）
        self.assertEqual(self.place("P1", "ISO-RE", (0, 0, 200, 200), 10)[0], 201)
        self.assertEqual(self.place("P1", "FILL-RE", (0, 0, 200, 200), 3)[0], 201)
        self.assertEqual(self.place("P1", "FILL-X", (0, 0, 200, 200), 7)[0], 201)

    def _stack(self, q=(0, 0, 200, 200)):
        st, qr = self.bf_query(q=q)
        self.assertEqual(st, 200, qr)
        regs = [r for r in qr["regions"] if r["rect"] == R(*q)]
        self.assertEqual(len(regs), 1, qr["regions"])
        return regs[0]

    def test_partial_fill_removal_returns_and_scraps_by_actual_volume(self):
        st, u = self.uncover("P1", (0, 0, 200, 200), 12)
        self.assertEqual(st, 201, u)
        doc = u["operation"]
        self.assertEqual(doc["kind"], "uncover")
        self.assertEqual(doc["kind_cn"], "揭开")
        # 揭除：FILL-RE 1mm=40000 退回；FILL-X 7mm=280000 报废；共 320000
        details = {d["batch_id"]: d for d in doc["batch_details"]}
        self.assertEqual(details["FILL-RE"]["removed_volume_mm3"], 40000)
        self.assertEqual(details["FILL-RE"]["disposition"], "returned_reusable")
        self.assertEqual(details["FILL-RE"]["returned_volume_mm3"], 40000)
        self.assertEqual(details["FILL-X"]["removed_volume_mm3"], 280000)
        self.assertEqual(details["FILL-X"]["disposition"], "scrapped")
        self.assertEqual(details["FILL-X"]["scrapped_volume_mm3"], 280000)
        self.assertEqual(doc["total_removed_volume_mm3"], 320000)
        self.assertEqual(doc["accounting"]["returned_volume_mm3"], 40000)
        self.assertEqual(doc["accounting"]["scrapped_volume_mm3"], 280000)
        # 揭后栈：ISO10 + FILL-RE 剩 2，总厚 12（隔离完整保留）
        reg = self._stack()
        self.assertEqual(reg["total_thickness_mm"], 12)
        self.assertEqual(
            [(l["batch_id"], l["thickness_mm"]) for l in reg["layers"]],
            [("ISO-RE", 10), ("FILL-RE", 2)])
        # 料库余额
        bals = {b["batch_id"]: b for b in self.get_batches()[1]["batches"]}
        self.assertEqual(bals["FILL-RE"]["available_volume_mm3"],
                         10 ** 12 - 120000 + 40000)
        self.assertEqual(bals["FILL-RE"]["on_site_volume_mm3"], 80000)
        self.assertEqual(bals["FILL-X"]["available_volume_mm3"], 10 ** 12 - 280000)
        self.assertEqual(bals["FILL-X"]["scrapped_volume_mm3"], 280000)
        self.assertEqual(bals["FILL-X"]["on_site_volume_mm3"], 0)
        self.assertTrue(all(b["conservation"]["ok"] for b in bals.values()))
        # 单据中的 removed_regions 可对账
        rr = doc["removed_regions"][0]
        self.assertEqual(rr["removed_volume_mm3"], 320000)
        self.assertEqual(rr["removed_volume_by_batch_mm3"],
                         {"FILL-RE": 40000, "FILL-X": 280000})

    def test_retain_at_isolation_boundary_keeps_full_isolation(self):
        # 保留 T=10（=隔离层厚）：全部填料揭掉，隔离层完整
        st, u = self.uncover("P1", (0, 0, 200, 200), 10)
        self.assertEqual(st, 201, u)
        details = {d["batch_id"]: d for d in u["operation"]["batch_details"]}
        self.assertEqual(details["FILL-RE"]["removed_volume_mm3"], 120000)
        self.assertEqual(details["FILL-X"]["removed_volume_mm3"], 280000)
        reg = self._stack()
        self.assertEqual([(l["batch_id"], l["thickness_mm"]) for l in reg["layers"]],
                         [("ISO-RE", 10)])

    def test_remove_isolation_together_reusable_returns(self):
        # 先把填料揭净到 10，再降到 0 取走可复用隔离层
        self.assertEqual(self.uncover("P1", (0, 0, 200, 200), 10)[0], 201)
        st, u = self.uncover("P1", (0, 0, 200, 200), 0)
        self.assertEqual(st, 201, u)
        d = u["operation"]["batch_details"][0]
        self.assertEqual(d["batch_id"], "ISO-RE")
        self.assertEqual(d["removed_volume_mm3"], 400000)
        self.assertEqual(d["disposition"], "returned_reusable")
        reg = self._stack()
        self.assertEqual(reg["layers"], [])
        self.assertEqual(reg["total_thickness_mm"], 0)
        bal = self.batch_balance("ISO-RE")
        self.assertEqual(bal["on_site_volume_mm3"], 0)
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12 - 400000 + 400000)

    def test_remove_non_reusable_isolation_is_scrapped(self):
        # 另一块区域用不可复用隔离料
        self.assertEqual(self.place("P1", "ISO-X", (0, 200, 200, 400), 6)[0], 201)
        st, u = self.uncover("P1", (0, 200, 200, 400), 0)
        self.assertEqual(st, 201, u)
        d = u["operation"]["batch_details"][0]
        self.assertEqual(d["batch_id"], "ISO-X")
        self.assertEqual(d["removed_volume_mm3"], 200 * 200 * 6)
        self.assertEqual(d["disposition"], "scrapped")
        bal = self.batch_balance("ISO-X")
        self.assertEqual(bal["scrapped_volume_mm3"], 240000)
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12 - 240000)
        self.assertEqual(bal["on_site_volume_mm3"], 0)

    def test_split_isolation_rejected_and_nothing_changes(self):
        before_q = self.bf_query()[1]
        before_bals = {b["batch_id"]: b for b in self.get_batches()[1]["batches"]}
        ops_before = len(self.list_ops("P1")[1]["operations"])
        # 当前栈厚 20，隔离厚 10；保留 5 会切薄隔离层
        st, b = self.uncover("P1", (0, 0, 200, 200), 5)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "isolation_layer_cannot_be_split")
        self.assertIn("violating_regions", b["error"]["details"])
        after_q = self.bf_query()[1]
        self.assertEqual(after_q["regions"], before_q["regions"])
        after_bals = {b["batch_id"]: b for b in self.get_batches()[1]["batches"]}
        for bid, bb in before_bals.items():
            self.assertEqual(after_bals[bid], bb)
        self.assertEqual(len(self.list_ops("P1")[1]["operations"]), ops_before)
        # 同 req 重试回放同一拒绝
        req = new_req_id()
        body = {"req_id": req, "profile_id": "P1",
                "rect": R(0, 0, 200, 200), "retain_thickness_mm": 5}
        r1 = self.call("POST", "/api/backfill/uncovers", body)
        r2 = self.call("POST", "/api/backfill/uncovers", body)
        self.assertEqual(r1, r2)
        self.assertEqual(r1[0], 422)

    def test_retain_exceeds_current_thickness_rejected(self):
        st, b = self.uncover("P1", (0, 0, 200, 200), 21)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "uncover_retain_exceeds_thickness")
        v = b["error"]["details"]["violating_regions"][0]
        self.assertEqual(v["current_total_thickness_mm"], 20)
        self.assertEqual(v["requested_retain_thickness_mm"], 21)
        # 状态不变
        reg = self._stack()
        self.assertEqual(reg["total_thickness_mm"], 20)

    def test_nothing_to_uncover_rejected(self):
        # 保留值恰为当前总厚 20
        st, b = self.uncover("P1", (0, 0, 200, 200), 20)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "nothing_to_uncover")
        # 裸区域降到 0 也属于空揭
        st, b = self.uncover("P1", (200, 200, 400, 400), 0)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "nothing_to_uncover")

    def test_heterogeneous_stacks_uniform_retain(self):
        # 同一大矩形 [0,0,400,200) 内左右两块历史不同：
        # 左 [0,0,200,200]：ISO10 + FILL-R3 + FILL-X7 = 20（标准栈）
        # 右 [200,0,400,200]：ISO10 + FILL-RE 5 = 15（先铺隔离再铺 5mm 可复用填料）
        self.assertEqual(self.place("P1", "ISO-RE", (200, 0, 400, 200), 10)[0], 201)
        self.assertEqual(self.place("P1", "FILL-RE", (200, 0, 400, 200), 5)[0], 201)
        # 统一保留 T=10：两处都完整保留隔离层，只揭填料
        st, u = self.uncover("P1", (0, 0, 400, 200), 10)
        self.assertEqual(st, 201, u)
        doc = u["operation"]
        # FILL-RE 总揭除：左 3mm=120000 + 右 5mm=200*200*5=200000 => 320000 退回
        # FILL-X 揭除 7mm=280000 报废
        bd = {d["batch_id"]: d for d in doc["batch_details"]}
        self.assertEqual(bd["FILL-RE"]["removed_volume_mm3"], 320000)
        self.assertEqual(bd["FILL-X"]["removed_volume_mm3"], 280000)
        self.assertEqual(doc["total_removed_volume_mm3"], 600000)
        # 查询大矩形：左右两块揭后栈相同（均只剩 ISO-RE 10），按合并规则
        # 合成一个覆盖整个查询矩形的区域；面积守恒。
        st, q = self.bf_query(q=(0, 0, 400, 200))
        self.assertEqual(st, 200)
        iso_regs = [r for r in q["regions"]
                    if [l["batch_id"] for l in r["layers"]] == ["ISO-RE"]]
        self.assertEqual(len(iso_regs), 1)
        self.assertEqual(iso_regs[0]["rect"], R(0, 0, 400, 200))
        self.assertEqual(iso_regs[0]["total_thickness_mm"], 10)
        self.assertTrue(q["areas_mm2"]["area_conserved"])
        self.assertEqual(q["areas_mm2"]["partition_regions_sum_mm2"], 80000)

    def test_partial_failure_anywhere_rolls_back_whole_job(self):
        # 矩形横跨标准栈区 [0,0,200,200]（厚20）与裸区 [200,200,400,400]（厚0）；
        # 保留 T=5 对标准区会切隔离（422），且即使只看厚度也... 这里用 T=0? 不行。
        # 构造「一处厚度不足」：T=15 对标准区可行（20≥15，且 15≥I=10 不切隔离），
        # 但对裸区 H=0 < 15 -> 整笔拒绝；标准区不得被先揭开。
        before = self._stack()
        st, b = self.uncover("P1", (0, 0, 400, 400), 15)
        self.assertEqual(st, 422)
        self.assertEqual(b["error"]["code"], "uncover_retain_exceeds_thickness")
        # 标准区栈原样（仍 20）
        after = self._stack()
        self.assertEqual(after["total_thickness_mm"], 20)
        self.assertEqual([(l["batch_id"], l["thickness_mm"]) for l in after["layers"]],
                         [("ISO-RE", 10), ("FILL-RE", 3), ("FILL-X", 7)])
        # 料库无任何退库/报废增量
        bals = {x["batch_id"]: x for x in self.get_batches()[1]["batches"]}
        self.assertEqual(bals["FILL-RE"]["on_site_volume_mm3"], 120000)
        self.assertEqual(bals["FILL-X"]["on_site_volume_mm3"], 280000)
        self.assertEqual(bals["FILL-X"]["scrapped_volume_mm3"], 0)
        self.assertEqual(len(self.list_ops("P1")[1]["operations"]), 3)

    def test_uncover_idempotent_replay_and_mismatch(self):
        body = {"req_id": "bf-uncover-req-1", "profile_id": "P1",
                "rect": R(0, 0, 200, 200), "retain_thickness_mm": 12}
        s1, b1 = self.call("POST", "/api/backfill/uncovers", body)
        s2, b2 = self.call("POST", "/api/backfill/uncovers", dict(body))
        self.assertEqual((s1, s2), (201, 201))
        self.assertEqual(b1["operation"]["op_id"], b2["operation"]["op_id"])
        self.assertEqual(b1, b2)
        s, b = self.call("POST", "/api/backfill/uncovers",
                         dict(body, retain_thickness_mm=10))
        self.assertEqual(s, 409)
        self.assertEqual(b["error"]["code"], "request_id_content_mismatch")
        # 只有一笔揭开、只发生一次退库
        ops = self.list_ops("P1")[1]["operations"]
        self.assertEqual(len([o for o in ops if o["kind"] == "uncover"]), 1)
        bal = self.batch_balance("FILL-RE")
        self.assertEqual(bal["available_volume_mm3"], 10 ** 12 - 120000 + 40000)

    def test_full_lifecycle_reuse_and_replace(self):
        # 铺 -> 部分揭（可复用退回）-> 用退回的料再次铺填 -> 全部揭开报废/退回
        self.assertEqual(self.uncover("P1", (0, 0, 200, 200), 12)[0], 201)  # 退 FILL-RE 40000
        # 当前 FILL-RE 栈剩 2mm=80000；再向同矩形铺 1mm FILL-RE（紧贴表面）
        st, p = self.place("P1", "FILL-RE", (0, 0, 200, 200), 1)
        self.assertEqual(st, 201, p)
        reg = self._stack()
        self.assertEqual(
            [(l["batch_id"], l["thickness_mm"]) for l in reg["layers"]],
            [("ISO-RE", 10), ("FILL-RE", 2), ("FILL-RE", 1)])
        # 全部降到 0：两层 FILL-RE 段按实际厚度 3mm 合计 120000 退回，ISO 400000 退回；
        # FILL-X 已在第一次揭开时全部报废 280000（不在现场）
        st, u = self.uncover("P1", (0, 0, 200, 200), 0)
        self.assertEqual(st, 201, u)
        bd = {d["batch_id"]: d for d in u["operation"]["batch_details"]}
        self.assertEqual(bd["FILL-RE"]["removed_volume_mm3"], 200 * 200 * 3)
        self.assertEqual(bd["ISO-RE"]["removed_volume_mm3"], 400000)
        bals = {x["batch_id"]: x for x in self.get_batches()[1]["batches"]}
        # FILL-RE: 初始 1e12；首次铺 120000；第一次揭退回 40000；再铺 40000；
        # 末次揭退回 120000（含两段共 3mm）-> available 回到 1e12
        self.assertEqual(bals["FILL-RE"]["available_volume_mm3"], 10 ** 12)
        self.assertEqual(bals["FILL-RE"]["on_site_volume_mm3"], 0)
        self.assertEqual(bals["ISO-RE"]["available_volume_mm3"], 10 ** 12)
        self.assertEqual(bals["FILL-X"]["scrapped_volume_mm3"], 280000)
        self.assertTrue(all(b["conservation"]["ok"] for b in bals.values()))


# ---------------------------------------------------------------------------
# 5. 查询与台账
# ---------------------------------------------------------------------------

class TestBackfillQueriesAndLedger(BFCase):
    def test_query_requires_profile_and_validates_rect(self):
        self.prepare_site(ext_rects=((0, 0, 100, 100),))
        st, b = self.call("GET", "/api/backfill/query")
        self.assertEqual(st, 400)
        st, b = self.bf_query(pid="NOPE")
        self.assertEqual(st, 404)
        st, b = self.bf_query(q=(-1, 0, 50, 50))
        self.assertEqual(st, 400)
        # 四个坐标参数不全 -> 按缺省查询整个剖面 -> 200
        st, b = self.call("GET",
                          "/api/backfill/query?profile_id=P1&x0=0&y0=0&x1=50")
        self.assertEqual(st, 200, b)

    def test_batch_detail_movements_ledger_deltas(self):
        self.prepare_site(ext_rects=((0, 0, 100, 100),))
        self.assertEqual(self.add_batch("LB", "isolation", 100000, True)[0], 201)
        st, p = self.place("P1", "LB", (0, 0, 100, 100), 3)
        self.assertEqual(st, 201, p)
        oid = p["operation"]["op_id"]
        st, d = self.get_batch("LB")
        self.assertEqual(st, 200)
        self.assertEqual(len(d["movements"]), 1)
        mv = d["movements"][0]
        self.assertEqual(mv["op_id"], oid)
        self.assertEqual(mv["kind"], "place")
        self.assertEqual(mv["delta_available_mm3"], -30000)
        self.assertEqual(mv["delta_on_site_mm3"], 30000)
        self.assertEqual(mv["delta_scrapped_mm3"], 0)
        # 揭开后台账追加一行退回
        st, u = self.uncover("P1", (0, 0, 100, 100), 0)
        self.assertEqual(st, 201, u)
        st, d = self.get_batch("LB")
        self.assertEqual(len(d["movements"]), 2)
        newest = d["movements"][0]
        self.assertEqual(newest["kind"], "uncover")
        self.assertEqual(newest["delta_available_mm3"], 30000)
        self.assertEqual(newest["delta_on_site_mm3"], -30000)

    def test_profile_scoped_aliases_match_primary_endpoints(self):
        self.prepare_site(pid="P1", ext_rects=((0, 0, 100, 100),))
        self.assertEqual(self.add_batch("AL", "isolation", 100000, True)[0], 201)
        st, p = self.place("P1", "AL", (0, 0, 100, 100), 2)
        self.assertEqual(st, 201, p)
        oid = p["operation"]["op_id"]
        st, q1 = self.call("GET", "/api/profiles/P1/backfill")
        self.assertEqual(st, 200, q1)
        st, q2 = self.bf_query(pid="P1")
        self.assertEqual(q1["regions"], q2["regions"])
        st, q3 = self.call("GET",
                           "/api/profiles/P1/backfill?x0=0&y0=0&x1=50&y1=50")
        self.assertEqual(st, 200, q3)
        self.assertEqual(q3["range"], R(0, 0, 50, 50))
        st, ol = self.call("GET", "/api/profiles/P1/backfill/operations")
        self.assertEqual(st, 200)
        self.assertEqual([o["op_id"] for o in ol["operations"]], [oid])
        st, od = self.call("GET", f"/api/profiles/P1/backfill/operations/{oid}")
        self.assertEqual(st, 200)
        self.assertEqual(od["operation"]["op_id"], oid)
        # 旧的剖面 query 路由不受影响
        st, old = self.call("GET", "/api/profiles/P1/query")
        self.assertEqual(st, 200)
        self.assertIn("regions", old)

    def test_operation_list_filter_and_document_snapshot(self):
        self.prepare_site(pid="P1", ext_rects=((0, 0, 100, 100),))
        self.prepare_site(pid="P2", bounds=(0, 0, 50, 50),
                          ext_rects=((0, 0, 50, 50),))
        self.assertEqual(self.add_batch("B1", "isolation", 100000, True)[0], 201)
        self.assertEqual(self.place("P1", "B1", (0, 0, 100, 100), 1)[0], 201)
        self.assertEqual(self.place("P2", "B1", (0, 0, 50, 50), 1)[0], 201)
        st, b = self.list_ops(pid="P1")
        self.assertEqual(st, 200)
        self.assertEqual(len(b["operations"]), 1)
        self.assertEqual(b["operations"][0]["profile_id"], "P1")
        st, b = self.list_ops()
        self.assertEqual(len(b["operations"]), 2)
        # 单据快照含完整 regions 与 lines
        oid = self.list_ops("P1")[1]["operations"][0]["op_id"]
        st, d = self.get_op(oid)
        self.assertEqual(st, 200)
        self.assertEqual(d["operation"]["lines"][0]["volume_mm3"], 10000)
        self.assertIn("regions_after", d["operation"])


# ---------------------------------------------------------------------------
# 6. 并发：写锁串行化 => 等价于某个完整受理顺序
# ---------------------------------------------------------------------------

class TestBackfillConcurrency(BFCase):
    def _big_site(self):
        rids = self.prepare_site(pid="C", bounds=(0, 0, 400, 400),
                                 ext_rects=((0, 0, 400, 400),))
        self.assertEqual(self.add_batch("CISO", "isolation", 10 ** 15, True)[0], 201)
        self.assertEqual(self.add_batch("CFILL", "fill", 10 ** 15, True)[0], 201)
        return rids

    def test_20_disjoint_placements_all_apply(self):
        self._big_site()
        rects = []
        for i in range(20):
            col, row = i % 5, i // 5
            rects.append((col * 80, row * 100, col * 80 + 70, row * 100 + 80))

        def one(r):
            return self.place("C", "CISO", r, 2)

        with ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(one, rects))
        self.assertTrue(all(st == 201 for st, _ in results), results)
        total = sum((r[2] - r[0]) * (r[3] - r[1]) * 2 for r in rects)
        bal = self.batch_balance("CISO")
        self.assertEqual(bal["on_site_volume_mm3"], total)
        st, q = self.bf_query(pid="C", q=(0, 0, 400, 400))
        self.assertEqual(st, 200)
        self.assertEqual(q["volume_total_mm3"], total)
        self.assertEqual(self.db_scalar(
            "SELECT COUNT(*) FROM backfill_ops WHERE profile_id='C' AND kind='place'"), 20)

    def test_12_competing_placements_for_one_volume_only_one_wins(self):
        # 12 个互不相交的裸矩形各需 30000 mm³，而批次初始（也是当前）可用
        # 体积恰好只够一笔：铺填条件处处满足，竞争只发生在料库余额上。
        self.prepare_site(pid="C", bounds=(0, 0, 1200, 100),
                          ext_rects=((0, 0, 1200, 100),))
        need = 100 * 100 * 3  # 30000
        self.assertEqual(self.add_batch("TIGHT", "isolation", need, True)[0], 201)
        rects = [(i * 100, 0, i * 100 + 100, 100) for i in range(12)]

        def one(r):
            return self.place("C", "TIGHT", r, 3)

        with ThreadPoolExecutor(max_workers=12) as ex:
            results = list(ex.map(one, rects))
        wins = [r for r in results if r[0] == 201]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(sum(1 for st, b in results
                             if st == 409 and b["error"]["code"] ==
                             "backfill_batch_volume_insufficient"), 11)
        bal = self.batch_balance("TIGHT")
        self.assertEqual(bal["available_volume_mm3"], 0)
        self.assertEqual(bal["on_site_volume_mm3"], need)
        self.assertEqual(self.db_scalar(
            "SELECT COUNT(*) FROM backfill_ops WHERE batch_id='TIGHT'"), 1)

    def test_10_concurrent_isolation_on_same_block_only_one_succeeds(self):
        self.prepare_site(pid="C", bounds=(0, 0, 200, 200),
                          ext_rects=((0, 0, 200, 200),))
        self.assertEqual(self.add_batch("CISO", "isolation", 10 ** 12, True)[0], 201)
        rect = (0, 0, 120, 120)

        def one(_i):
            return self.place("C", "CISO", rect, 4)

        with ThreadPoolExecutor(max_workers=10) as ex:
            results = list(ex.map(one, range(10)))
        self.assertEqual(sum(1 for st, _ in results if st == 201), 1)
        self.assertEqual(sum(1 for st, b in results
                             if st == 422 and b["error"]["code"] ==
                             "isolation_requires_bare_face"), 9)
        self.assertEqual(self.db_scalar(
            "SELECT COUNT(*) FROM backfill_ops WHERE profile_id='C'"), 1)

    def test_same_req_id_concurrent_single_effect(self):
        self.prepare_site(pid="C", bounds=(0, 0, 100, 100),
                          ext_rects=((0, 0, 100, 100),))
        self.assertEqual(self.add_batch("CISO", "isolation", 10 ** 12, True)[0], 201)
        req = "concurrent-same-req-bf-1"
        body = {"req_id": req, "profile_id": "C", "batch_id": "CISO",
                "rect": R(0, 0, 60, 60), "thickness_mm": 2}

        def one(_i):
            return self.call("POST", "/api/backfill/placements", dict(body))

        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(one, range(5)))
        self.assertTrue(all(st == 201 for st, _ in results), results)
        op_ids = {b["operation"]["op_id"] for _, b in results}
        self.assertEqual(len(op_ids), 1)
        self.assertEqual(self.db_scalar("SELECT COUNT(*) FROM backfill_ops"), 1)
        self.assertEqual(self.db_scalar(
            "SELECT COUNT(*) FROM write_requests WHERE req_id=?", (req,)), 1)

    def test_mixed_concurrent_place_uncover_no_5xx_and_conservation(self):
        self._big_site()
        self.assertEqual(self.place("C", "CISO", (0, 0, 400, 400), 10)[0], 201)
        # 8 个互不相交填料铺填（都在完整隔离层上）
        fill_rects = [(i * 50, 0, i * 50 + 40, 40) for i in range(8)]
        # 6 个揭开竞争同一大矩形（不同保留值，多数会因顺序/规则被拒）
        targets = [0, 2, 5, 10, 10, 12]

        def place_fill(r):
            return self.place("C", "CFILL", r, 3)

        def uncover_t(t):
            return self.uncover("C", (0, 0, 400, 400), t)

        with ThreadPoolExecutor(max_workers=14) as ex:
            f_results = list(ex.map(place_fill, fill_rects))
            u_results = list(ex.map(uncover_t, targets))
        self.assertTrue(all(st in (201, 422, 409) for st, _ in f_results))
        self.assertTrue(all(st in (201, 422) for st, _ in u_results), u_results)
        # 无 5xx；料库守恒恒成立（直接查库）
        st, b = self.get_batches()
        self.assertEqual(st, 200)
        self.assertTrue(b["totals"]["all_conservation_ok"], b)
        conn = sqlite3.connect(self.h.db_path)
        try:
            for row in conn.execute(
                    "SELECT batch_id, initial_volume_mm3, available_volume_mm3, "
                    "on_site_volume_mm3, scrapped_volume_mm3 FROM backfill_batches"):
                bid, init, av, onsite, scrap = row
                self.assertEqual(init, av + onsite + scrap, msg=bid)
            # 作业明细体积与主表总量一致
            bad = conn.execute(
                "SELECT o.op_id FROM backfill_ops o WHERE o.total_volume_mm3 != "
                "(SELECT COALESCE(SUM(l.volume_mm3),0) FROM backfill_op_lines l "
                "WHERE l.op_id=o.op_id)").fetchall()
            self.assertEqual(bad, [])
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 7. 重启持久化（真实子进程）
# ---------------------------------------------------------------------------

class TestBackfillRestart(unittest.TestCase):
    def _start(self, db_path, port_file):
        if os.path.exists(port_file):
            os.remove(port_file)
        log_path = os.path.join(os.path.dirname(db_path), "bf-server.log")
        log_f = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, "-I", SERVER_PATH, "--db", db_path,
             "--host", "127.0.0.1", "--port", "0", "--port-file", port_file,
             "--quiet"],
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

    def test_backfill_state_survives_restart_and_work_continues(self):
        tmpdir = tempfile.mkdtemp(prefix="archaeo-bf-restart-")
        db_path = os.path.join(tmpdir, "bf.db")
        pf1, pf2 = os.path.join(tmpdir, "p1"), os.path.join(tmpdir, "p2")
        proc = None
        try:
            proc, base = self._start(db_path, pf1)

            def call(method, path, body=None):
                return http_call(base, method, path, body)

            st, b = call("POST", "/api/profiles",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "bounds": R(0, 0, 200, 200)})
            self.assertEqual(st, 201, b)
            for iid, d in (("L1", "L"), ("R1", "R")):
                self.assertEqual(call("POST", "/api/images", {
                    "req_id": new_req_id(), "image_id": iid, "profile_id": "P1",
                    "batch": "EV1", "direction": d, "rect": R(0, 0, 200, 200)})[0], 201)
                self.assertEqual(call("POST", f"/api/images/{iid}/verify",
                                      {"req_id": new_req_id()})[0], 200)
            st, b = call("POST", "/api/extractions",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "rect": R(0, 0, 200, 200)})
            self.assertEqual(st, 201, b)
            self.assertEqual(call("POST", "/api/backfill/batches", {
                "req_id": new_req_id(), "batch_id": "ISO1", "purpose": "isolation",
                "initial_volume_mm3": 1_000_000, "reusable": True})[0], 201)
            self.assertEqual(call("POST", "/api/backfill/batches", {
                "req_id": new_req_id(), "batch_id": "FILL1", "purpose": "fill",
                "initial_volume_mm3": 1_000_000, "reusable": False})[0], 201)
            st, p1 = call("POST", "/api/backfill/placements", {
                "req_id": new_req_id(), "profile_id": "P1", "batch_id": "ISO1",
                "rect": R(0, 0, 200, 200), "thickness_mm": 10})
            self.assertEqual(st, 201, p1)
            iso_op = p1["operation"]["op_id"]
            st, p2 = call("POST", "/api/backfill/placements", {
                "req_id": new_req_id(), "profile_id": "P1", "batch_id": "FILL1",
                "rect": R(0, 0, 200, 200), "thickness_mm": 7})
            self.assertEqual(st, 201, p2)
            fill_op = p2["operation"]["op_id"]
            st, u1 = call("POST", "/api/backfill/uncovers", {
                "req_id": new_req_id(), "profile_id": "P1",
                "rect": R(0, 0, 200, 200), "retain_thickness_mm": 10})
            self.assertEqual(st, 201, u1)
            uncover_op = u1["operation"]["op_id"]

            st, q_before = call("GET", "/api/backfill/query?profile_id=P1&x0=0&y0=0&x1=200&y1=200")
            self.assertEqual(st, 200)
            st, batches_before = call("GET", "/api/backfill/batches")
            self.assertEqual(st, 200)
            st, doc_before = call("GET", f"/api/backfill/operations/{uncover_op}")
            self.assertEqual(st, 200)

            self._stop(proc)
            proc = None

            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM backfill_batches").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM backfill_ops").fetchone()[0], 3)
                self.assertEqual(
                    conn.execute("SELECT on_site_volume_mm3 FROM backfill_batches WHERE batch_id='ISO1'")
                    .fetchone()[0], 400000)
            finally:
                conn.close()

            proc, base2 = self._start(db_path, pf2)

            def call2(method, path, body=None):
                return http_call(base2, method, path, body)

            st, q_after = call2("GET", "/api/backfill/query?profile_id=P1&x0=0&y0=0&x1=200&y1=200")
            self.assertEqual(st, 200)
            self.assertEqual(q_after["regions"], q_before["regions"])
            st, batches_after = call2("GET", "/api/backfill/batches")
            self.assertEqual(st, 200)
            self.assertEqual(batches_after["batches"], batches_before["batches"])
            st, doc_after = call2("GET", f"/api/backfill/operations/{uncover_op}")
            self.assertEqual(st, 200)
            self.assertEqual(doc_after["operation"], doc_before["operation"])
            # 旧作业单据原样可查
            self.assertEqual(call2("GET", f"/api/backfill/operations/{iso_op}")[0], 200)
            self.assertEqual(call2("GET", f"/api/backfill/operations/{fill_op}")[0], 200)
            # 重启后继续办理：把剩余隔离层一并揭开（ISO 可复用退回）
            st, u2 = call2("POST", "/api/backfill/uncovers", {
                "req_id": new_req_id(), "profile_id": "P1",
                "rect": R(0, 0, 200, 200), "retain_thickness_mm": 0})
            self.assertEqual(st, 201, u2)
            self.assertEqual(u2["operation"]["batch_details"][0]["batch_id"], "ISO1")
            st, q_final = call2("GET", "/api/backfill/query?profile_id=P1")
            self.assertEqual(st, 200)
            self.assertEqual(q_final["volume_total_mm3"], 0)
            # 重启后的新作业也持久化（再次重启不必要；直接查库）
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM backfill_ops").fetchone()[0], 4)
                self.assertEqual(
                    conn.execute("SELECT available_volume_mm3 FROM backfill_batches WHERE batch_id='ISO1'")
                    .fetchone()[0], 1_000_000)
            finally:
                conn.close()
        finally:
            if proc is not None:
                self._stop(proc)
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
