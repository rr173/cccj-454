#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
archaeo_service 自动化测试（标准库 unittest，亦可被 pytest 收集）。

运行：
    cd /workspace/archaeo_service
    python3 -m unittest test_service -v
或：
    python3 test_service.py
"""

import json
import os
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
# HTTP 测试客户端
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


def rect(x0, y0, x1, y1):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


class ServerHarness:
    """在后台线程中启动真实 HTTP 服务（端口由系统分配），使用临时 SQLite。"""

    def __init__(self):
        self.tmpdir = tempfile.mkdtemp(prefix="archaeo-test-")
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


class HarnessCase(unittest.TestCase):
    def setUp(self):
        self.h = ServerHarness()
        self.base = self.h.base

    def tearDown(self):
        self.h.stop()

    # -- 领域快捷操作 -------------------------------------------------------

    def create_profile(self, pid="P1", bounds=(0, 0, 4000, 4000), req_id=None, **extra):
        body = {"req_id": req_id or new_req_id(), "profile_id": pid,
                "bounds": rect(*bounds)}
        body.update(extra)
        return self.h.call("POST", "/api/profiles", body)

    def register_image(self, image_id, batch="B1", direction="L",
                      bounds=(0, 0, 2000, 2000), pid="P1", req_id=None, **extra):
        body = {"req_id": req_id or new_req_id(), "image_id": image_id,
                "profile_id": pid, "batch": batch, "direction": direction,
                "rect": rect(*bounds)}
        body.update(extra)
        return self.h.call("POST", "/api/images", body)

    def verify(self, image_id, req_id=None, **extra):
        body = {"req_id": req_id or new_req_id()}
        body.update(extra)
        return self.h.call("POST", f"/api/images/{image_id}/verify", body)

    def condemn(self, image_id, reason=None, req_id=None):
        body = {"req_id": req_id or new_req_id()}
        if reason is not None:
            body["reason"] = reason
        return self.h.call("POST", f"/api/images/{image_id}/condemn", body)

    def extract(self, x0, y0, x1, y1, pid="P1", req_id=None, **extra):
        body = {"req_id": req_id or new_req_id(), "profile_id": pid,
                "rect": rect(x0, y0, x1, y1)}
        body.update(extra)
        return self.h.call("POST", "/api/extractions", body)

    def query(self, pid="P1", q=None):
        if q is None:
            path = f"/api/profiles/{pid}/query"
        else:
            path = (f"/api/profiles/{pid}/query?x0={q[0]}&y0={q[1]}"
                    f"&x1={q[2]}&y1={q[3]}")
        return self.h.call("GET", path)

    def receipts(self, pid=None):
        path = "/api/receipts" + (f"?profile_id={pid}" if pid else "")
        return self.h.call("GET", path)

    def receipt(self, rid):
        return self.h.call("GET", f"/api/receipts/{rid}")

    def assertAreaPartition(self, query_resp, qrect):
        """regions 面积之和必须精确等于查询范围面积（分区无重叠无遗漏）。"""
        total = sum(server.rect_area(r["rect"]) for r in query_resp["regions"])
        self.assertEqual(total, server.rect_area(qrect))


# ---------------------------------------------------------------------------
# 1. 几何内核单元测试
# ---------------------------------------------------------------------------

class TestGeometry(unittest.TestCase):
    def test_half_open_edge_contact_is_not_overlap(self):
        a = rect(0, 0, 100, 100)
        # 右边贴边 / 上边贴边 / 角点接触
        self.assertFalse(server.positive_overlap(a, rect(100, 0, 200, 100)))
        self.assertFalse(server.positive_overlap(a, rect(0, 100, 100, 200)))
        self.assertFalse(server.positive_overlap(a, rect(100, 100, 200, 200)))
        # 正面积交
        self.assertTrue(server.positive_overlap(a, rect(50, 50, 150, 150)))
        self.assertIsNone(server.intersection_rect(a, rect(100, 0, 200, 100)))
        self.assertEqual(
            server.intersection_rect(a, rect(50, 50, 150, 150)),
            rect(50, 50, 100, 100))

    def test_coordinate_compression_no_grid(self):
        # 大坐标（毫米级、跨公里）也只产生 O(边数) 单元
        scope = rect(0, 0, 10_000_000, 8_000_000)
        imgs = [
            {"image_id": "L", "batch": "B", "direction": "L",
             "rect": rect(1_000_000, 1_000_000, 2_000_000, 2_000_000)},
            {"image_id": "R", "batch": "B", "direction": "R",
             "rect": rect(1_000_000, 1_000_000, 2_000_000, 2_000_000)},
        ]
        an = server.analyze_scope(scope, imgs, [])
        self.assertLessEqual(len(an["cells"]), 9)  # 3x3 压缩网格
        ev = [c for c in an["cells"] if c["evidenced"]]
        self.assertEqual(sum(server.rect_area(c) for c in ev), 1_000_000 ** 2)

    def test_deterministic_combo_choice(self):
        scope = rect(0, 0, 100, 100)
        imgs = [
            {"image_id": "L2", "batch": "B1", "direction": "L", "rect": scope},
            {"image_id": "L1", "batch": "B1", "direction": "L", "rect": scope},
            {"image_id": "R2", "batch": "B1", "direction": "R", "rect": scope},
            {"image_id": "R1", "batch": "B1", "direction": "R", "rect": scope},
            {"image_id": "LA", "batch": "B0", "direction": "L", "rect": scope},
            {"image_id": "RA", "batch": "B0", "direction": "R", "rect": scope},
        ]
        an = server.analyze_scope(scope, imgs, [])
        self.assertTrue(all(c["combo"] == ("B0", "LA", "RA") for c in an["cells"]))

    def test_merge_area_conservation(self):
        cells = [
            {"x0": 0, "y0": 0, "x1": 10, "y1": 10, "v": 1},
            {"x0": 10, "y0": 0, "x1": 20, "y1": 10, "v": 1},
            {"x0": 0, "y0": 10, "x1": 10, "y1": 20, "v": 2},
            {"x0": 10, "y0": 10, "x1": 20, "y1": 20, "v": 2},
        ]
        runs = server.merge_cells(cells, lambda c: c["v"])
        total = sum(server.rect_area(server.run_rect(r)) for r in runs)
        self.assertEqual(total, 400)
        labels = sorted((r["label"], server.run_rect(r)) for r in runs)
        self.assertEqual(len(runs), 2)  # 两个 20x10 横条


# ---------------------------------------------------------------------------
# 2. 健康检查与基础校验
# ---------------------------------------------------------------------------

class TestBasics(HarnessCase):
    def test_health_and_index(self):
        st, body = self.h.call("GET", "/health")
        self.assertEqual(st, 200)
        self.assertEqual(body["status"], "ok")
        st, body = self.h.call("GET", "/")
        self.assertEqual(st, 200)
        self.assertIn("endpoints", body)

    def test_profile_crud_and_validation(self):
        st, body = self.create_profile()
        self.assertEqual(st, 201, body)
        self.assertEqual(body["profile"]["rect"], rect(0, 0, 4000, 4000))

        # 重复剖面 -> 409
        st, body = self.create_profile()
        self.assertEqual(st, 409)
        self.assertEqual(body["error"]["code"], "profile_exists")

        # 未知剖面查询 -> 404
        st, body = self.query("NOPE")
        self.assertEqual(st, 404)

        # 非法矩形（浮点、零面积、缺字段）
        st, body = self.h.call("POST", "/api/profiles",
                               {"req_id": new_req_id(), "profile_id": "BAD",
                                "bounds": {"x0": 0, "y0": 0, "x1": 1.5, "y1": 10}})
        self.assertEqual(st, 400)
        st, body = self.h.call("POST", "/api/profiles",
                               {"req_id": new_req_id(), "profile_id": "BAD2",
                                "bounds": rect(0, 0, 0, 10)})
        self.assertEqual(st, 400)

    def test_write_requires_req_id(self):
        st, body = self.h.call("POST", "/api/profiles",
                               {"profile_id": "P", "bounds": rect(0, 0, 10, 10)})
        self.assertEqual(st, 400)
        self.assertEqual(body["error"]["code"], "req_id_required")
        # 也接受请求头
        req = urllib.request.Request(
            self.base + "/api/profiles",
            data=json.dumps({"profile_id": "PH", "bounds": rect(0, 0, 10, 10)}).encode(),
            headers={"Content-Type": "application/json", "X-Request-Id": new_req_id()},
            method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:
            self.assertEqual(resp.status, 201)

    def test_bad_json_and_unknown_route(self):
        req = urllib.request.Request(self.base + "/api/profiles",
                                     data=b"{not json",
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("expected 400")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 400)
        st, body = self.h.call("GET", "/api/nope")
        self.assertEqual(st, 404)
        st, body = self.h.call("DELETE", "/api/images/L1")
        self.assertEqual(st, 405)


# ---------------------------------------------------------------------------
# 3. 幂等请求编号
# ---------------------------------------------------------------------------

class TestIdempotency(HarnessCase):
    def test_same_req_same_content_replays_original_receipt(self):
        self.create_profile()
        req_id = new_req_id()
        payload = {"req_id": req_id, "profile_id": "P1",
                   "bounds": rect(0, 0, 1000, 1000)}
        # 注意：P1 已由 setUp 无关；这里直接用新剖面 P2
        payload["profile_id"] = "P2"
        st1, b1 = self.h.call("POST", "/api/profiles", payload)
        self.assertEqual(st1, 201, b1)
        st2, b2 = self.h.call("POST", "/api/profiles", payload)  # 完全重试
        self.assertEqual(st2, 201)
        self.assertEqual(b1, b2)  # 原响应逐字回放

    def test_same_req_different_content_rejected(self):
        req_id = new_req_id()
        st1, b1 = self.create_profile("P1", req_id=req_id)
        self.assertEqual(st1, 201, b1)
        st2, b2 = self.create_profile("P2", req_id=req_id)  # 同号不同内容
        self.assertEqual(st2, 409)
        self.assertEqual(b2["error"]["code"], "request_id_content_mismatch")
        # 原剖面仍在，P2 未创建
        st, body = self.h.call("GET", "/api/profiles/P2")
        self.assertEqual(st, 404)

    def test_concurrent_same_req_id_single_effect(self):
        self.create_profile()
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "SAME", "bounds": rect(0, 0, 500, 500)}
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.h.call("POST", "/api/profiles", body), range(5)))
        self.assertTrue(all(st == 201 for st, _ in results), results)
        bodies = [b for _, b in results]
        self.assertEqual(len({json.dumps(b, sort_keys=True) for b in bodies}), 1)
        ids = {b["profile"]["profile_id"] for b in bodies}
        self.assertEqual(ids, {"SAME"})

    def test_rejected_write_outcome_is_replayed(self):
        self.create_profile()
        # 对不存在的剖面剥取 -> 404（业务拒绝也登记幂等结果）
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "GHOST", "rect": rect(0, 0, 10, 10)}
        st1, b1 = self.h.call("POST", "/api/extractions", body)
        self.assertEqual(st1, 404)
        st2, b2 = self.h.call("POST", "/api/extractions", body)
        self.assertEqual(st2, 404)
        self.assertEqual(b1, b2)


# ---------------------------------------------------------------------------
# 4. 证据规则：同批次左右配对、跨批次不可拼、核验前后状态
# ---------------------------------------------------------------------------

class TestEvidenceRules(HarnessCase):
    def _setup_cross_batch_scenario(self):
        st, b = self.create_profile("P1", (0, 0, 4000, 4000))
        self.assertEqual(st, 201, b)
        # B1：左+右 都覆盖 [0,0,2000,2000] -> 合法证据块 A
        self.assertEqual(self.register_image("L-B1", "B1", "L", (0, 0, 2000, 2000))[0], 201)
        self.assertEqual(self.register_image("R-B1", "B1", "R", (0, 0, 2000, 2000))[0], 201)
        # B2 只有左视覆盖对角块；B3 只有右视覆盖同一块 -> 跨批次不能拼对
        self.assertEqual(self.register_image("L-B2", "B2", "L", (2000, 2000, 4000, 4000))[0], 201)
        self.assertEqual(self.register_image("R-B3", "B3", "R", (2000, 2000, 4000, 4000))[0], 201)

    def test_unverified_images_are_not_evidence(self):
        self._setup_cross_batch_scenario()
        st, q = self.query()
        self.assertEqual(st, 200)
        # 全部未核验 -> 整个剖面都是未取缺证
        self.assertEqual(q["areas_mm2"]["unextracted_missing_mm2"], 4000 * 4000)
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 0)
        self.assertAreaPartition(q, rect(0, 0, 4000, 4000))

    def test_same_batch_pair_required_cross_batch_does_not_pair(self):
        self._setup_cross_batch_scenario()
        for iid in ("L-B1", "R-B1", "L-B2", "R-B3"):
            st, b = self.verify(iid)
            self.assertEqual(st, 200, b)
            self.assertTrue(b["changed"])
        # 重复核验不报错且 changed=False
        st, b = self.verify("L-B1")
        self.assertEqual(st, 200)
        self.assertFalse(b["changed"])

        st, q = self.query()
        self.assertEqual(st, 200)
        # 只有 B1 配对块 [0,0,2000,2000] 可剥
        ready = q["unextracted"]["ready"]
        self.assertEqual(len(ready), 1)
        self.assertEqual(ready[0]["rect"], rect(0, 0, 2000, 2000))
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 2000 * 2000)
        self.assertEqual(q["areas_mm2"]["unextracted_missing_mm2"], 16_000_000 - 4_000_000)
        # 对角块 [2000,2000,4000,4000] 不得因 B2左+B3右 而成为证据
        missing_rects = [m["rect"] for m in q["unextracted"]["missing_evidence"]]
        self.assertIn(rect(0, 2000, 4000, 4000), missing_rects)
        self.assertIn(rect(2000, 0, 4000, 2000), missing_rects)
        self.assertAreaPartition(q, rect(0, 0, 4000, 4000))

        # 查询贴边范围：与证据块仅共享 x=2000 边，不算覆盖
        st, q2 = self.query(q=(2000, 0, 4000, 2000))
        self.assertEqual(st, 200)
        self.assertEqual(q2["areas_mm2"]["unextracted_ready_mm2"], 0)
        self.assertEqual(q2["areas_mm2"]["unextracted_missing_mm2"], 2000 * 2000)

    def test_chinese_direction_accepted_and_returned(self):
        self.create_profile("P1")
        st, b = self.register_image("L9", "B9", "左视", (0, 0, 100, 100))
        self.assertEqual(st, 201, b)
        self.assertEqual(b["image"]["direction"], "L")
        self.assertEqual(b["image"]["direction_cn"], "左视")
        st, b = self.register_image("R9", "B9", "右", (0, 0, 100, 100))
        self.assertEqual(st, 201, b)
        self.assertEqual(b["image"]["direction"], "R")
        st, b = self.register_image("BAD", "B9", "上视", (0, 0, 100, 100))
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "invalid_direction")


# ---------------------------------------------------------------------------
# 5. 剥取成功、回执组合、整笔拒绝
# ---------------------------------------------------------------------------

class TestExtraction(HarnessCase):
    def _ready_pair(self, pid="P1", bounds=(0, 0, 4000, 4000),
                    cover=(0, 0, 2000, 2000), batch="B1", l="L1", r="R1"):
        self.create_profile(pid, bounds)
        self.assertEqual(self.register_image(l, batch, "L", cover, pid=pid)[0], 201)
        self.assertEqual(self.register_image(r, batch, "R", cover, pid=pid)[0], 201)
        self.assertEqual(self.verify(l)[0], 200)
        self.assertEqual(self.verify(r)[0], 200)

    def test_successful_extraction_saves_combinations(self):
        self._ready_pair()
        req_id = new_req_id()
        st, b = self.extract(100, 100, 900, 900, req_id=req_id)
        self.assertEqual(st, 201, b)
        receipt = b["receipt"]
        rid = receipt["receipt_id"]
        self.assertTrue(rid.startswith("RCP-"))
        self.assertEqual(receipt["rect"], rect(100, 100, 900, 900))
        self.assertEqual(len(receipt["pieces"]), 1)
        piece = receipt["pieces"][0]
        self.assertEqual(piece["rect"], rect(100, 100, 900, 900))
        self.assertEqual((piece["batch"], piece["left_image_id"], piece["right_image_id"]),
                         ("B1", "L1", "R1"))

        # 同号重试 -> 同一回执
        st2, b2 = self.extract(100, 100, 900, 900, req_id=req_id)
        self.assertEqual(st2, 201)
        self.assertEqual(b2["receipt"]["receipt_id"], rid)
        self.assertEqual(b2, b)

        # 回执可追查，且当前证据仍 full
        st, d = self.receipt(rid)
        self.assertEqual(st, 200, d)
        self.assertEqual(len(d["receipt"]["pieces"]), 1)
        self.assertTrue(d["receipt"]["pieces"][0]["cited_combo_still_valid"])
        self.assertTrue(d["receipt"]["pieces"][0]["piece_currently_covered"])
        self.assertEqual(d["receipt"]["current_assessment"]["evidence_status"], "full")

        # 回执列表
        st, lst = self.receipts("P1")
        self.assertEqual(st, 200)
        self.assertEqual(len(lst["receipts"]), 1)

        # 查询：已取区域标记为 extracted_evidenced，面积对账
        st, q = self.query()
        self.assertEqual(st, 200)

        def region_key(r):
            return (r["state"], r["rect"]["x0"], r["rect"]["y0"],
                    r["rect"]["x1"], r["rect"]["y1"])

        states = {region_key(r) for r in q["regions"]
                  if r["state"].startswith("extracted")}
        self.assertIn(("extracted_evidenced", 100, 100, 900, 900), states)
        self.assertEqual(q["areas_mm2"]["extracted_mm2"], 800 * 800)
        self.assertEqual(q["areas_mm2"]["extracted_currently_missing_mm2"], 0)
        entry = [e for e in q["extracted"] if e["receipt_id"] == rid][0]
        self.assertEqual(entry["current_evidence_status"], "full")
        self.assertEqual(entry["currently_missing_evidence"], [])
        self.assertEqual(len(entry["saved_combinations"]), 1)
        self.assertAreaPartition(q, rect(0, 0, 4000, 4000))

    def test_insufficient_evidence_rejects_whole_transaction(self):
        self._ready_pair()  # 证据仅 [0,0,2000,2000]
        # 跨证据边界的剥取：部分有证、部分缺证 -> 422 且给出缺证子区
        st, b = self.extract(1500, 1500, 2500, 2500)
        self.assertEqual(st, 422, b)
        self.assertEqual(b["error"]["code"], "insufficient_evidence")
        missing = b["error"]["details"]["missing_evidence"]
        # R=[1500,1500,2500,2500] 与证据块交=[1500,1500,2000,2000]，
        # 缺证部分应为若干矩形，其面积和 = 1000^2 - 500^2 = 750000
        miss_area = sum(server.rect_area(m["rect"]) for m in missing)
        self.assertEqual(miss_area, 750_000)
        # 整笔拒绝：没有回执落库
        st, lst = self.receipts("P1")
        self.assertEqual(len(lst["receipts"]), 0)
        # 被拒请求的同号重试回放同一拒绝
        req_id = new_req_id()
        body = {"req_id": req_id, "profile_id": "P1", "rect": rect(1500, 1500, 2500, 2500)}
        st1, b1 = self.h.call("POST", "/api/extractions", body)
        st2, b2 = self.h.call("POST", "/api/extractions", body)
        self.assertEqual((st1, st2), (422, 422))
        self.assertEqual(b1, b2)

    def test_overlap_rejects_whole_transaction(self):
        self._ready_pair(cover=(0, 0, 4000, 4000))  # 整剖面有证
        st, b = self.extract(0, 0, 1000, 1000)
        self.assertEqual(st, 201, b)
        rid = b["receipt"]["receipt_id"]

        # 正面积重叠 -> 409，并指明与哪张回执、交区
        st, b2 = self.extract(900, 900, 1100, 1100)
        self.assertEqual(st, 409)
        self.assertEqual(b2["error"]["code"], "extraction_overlap")
        ov = b2["error"]["details"]["overlaps"][0]
        self.assertEqual(ov["receipt_id"], rid)
        self.assertEqual(ov["intersection"], rect(900, 900, 1000, 1000))

        # 仅边缘接触 -> 允许（半开）
        st, b3 = self.extract(1000, 0, 2000, 1000)
        self.assertEqual(st, 201, b3)

        # 对同一范围再次剥取（完全重叠）也拒绝
        st, b4 = self.extract(0, 0, 1000, 1000)
        self.assertEqual(st, 409)
        st, lst = self.receipts("P1")
        self.assertEqual(len(lst["receipts"]), 2)  # 两笔成功，拒绝未入库

    def test_extraction_must_be_inside_profile(self):
        self._ready_pair(bounds=(0, 0, 1000, 1000), cover=(0, 0, 1000, 1000))
        st, b = self.extract(0, 0, 1001, 1000)
        self.assertEqual(st, 400)
        self.assertEqual(b["error"]["code"], "rect_outside_profile")
        st, b = self.extract(-1, 0, 100, 100)
        self.assertEqual(st, 400)

    def test_multi_combo_service_choice_and_piece_partition(self):
        # 两个批次都完整覆盖剥取范围 -> 服务选字典序最小批次 B1 / 最小影像号
        self.create_profile("P1", (0, 0, 1000, 1000))
        for iid, batch, direction in [
            ("L-B1", "B1", "L"), ("R-B1", "B1", "R"),
            ("L-B2", "B2", "L"), ("R-B2", "B2", "R"),
        ]:
            self.assertEqual(self.register_image(iid, batch, direction, (0, 0, 1000, 1000))[0], 201)
            self.assertEqual(self.verify(iid)[0], 200)
        st, b = self.extract(0, 0, 1000, 1000)
        self.assertEqual(st, 201, b)
        pieces = b["receipt"]["pieces"]
        self.assertEqual(len(pieces), 1)
        self.assertEqual((pieces[0]["batch"], pieces[0]["left_image_id"],
                          pieces[0]["right_image_id"]), ("B1", "L-B1", "R-B1"))
        # 分片面积和 == 剥取面积
        self.assertEqual(sum(server.rect_area(p["rect"]) for p in pieces), 1_000_000)


# ---------------------------------------------------------------------------
# 6. 判废、替代组合、事后核验、登记时序
# ---------------------------------------------------------------------------

class TestCondemnAndAftermath(HarnessCase):
    def test_condemn_takes_effect_and_marks_extracted_missing(self):
        self.create_profile("P1", (0, 0, 3000, 3000))
        self.register_image("L1", "B1", "L", (0, 0, 3000, 3000))
        self.register_image("R1", "B1", "R", (0, 0, 3000, 3000))
        self.verify("L1"); self.verify("R1")
        st, b = self.extract(500, 500, 1500, 1500)
        self.assertEqual(st, 201, b)
        rid = b["receipt"]["receipt_id"]

        # 判废右视 -> 立即生效
        st, b = self.condemn("R1", reason="影像模糊判废")
        self.assertEqual(st, 200, b)
        self.assertEqual(b["image"]["status"], "condemned")
        self.assertTrue(b["changed"])
        # 判废幂等（新请求编号对已判废影像）
        st, b = self.condemn("R1")
        self.assertEqual(st, 200)
        self.assertFalse(b["changed"])
        # 已判废影像不能核验
        st, b = self.verify("R1")
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "image_condemned")
        # 影像记录仍可查（原记录保留）
        st, b = self.h.call("GET", "/api/images/R1")
        self.assertEqual(st, 200)
        self.assertEqual(b["image"]["status"], "condemned")
        self.assertEqual(b["image"]["condemn_reason"], "影像模糊判废")

        # 查询：已取块整体当前缺证
        st, q = self.query()
        self.assertEqual(st, 200)
        self.assertEqual(q["areas_mm2"]["extracted_currently_missing_mm2"], 1000 * 1000)
        ext = q["extracted"][0]
        self.assertEqual(ext["current_evidence_status"], "none")
        self.assertEqual(len(ext["currently_missing_evidence"]), 1)
        self.assertEqual(ext["currently_missing_evidence"][0]["rect"], rect(500, 500, 1500, 1500))
        states = {r["state"] for r in q["regions"] if r.get("receipt_id") == rid}
        self.assertEqual(states, {"extracted_missing"})

        # 回执原样保留，组合仍是 R1（不被替换），并标明原引影像已失效
        st, d = self.receipt(rid)
        self.assertEqual(st, 200)
        p = d["receipt"]["pieces"][0]
        self.assertEqual((p["left_image_id"], p["right_image_id"]), ("L1", "R1"))
        self.assertEqual(p["cited_right_status"], "condemned")
        self.assertFalse(p["cited_combo_still_valid"])
        self.assertFalse(p["piece_currently_covered"])
        self.assertEqual(d["receipt"]["current_assessment"]["evidence_status"], "none")

    def test_alternative_combo_keeps_extracted_evidenced(self):
        # 两个批次都覆盖已取区域；回执选 B1。判废 B1 的 R 后，B2 仍覆盖 -> 仍有证据。
        self.create_profile("P1", (0, 0, 3000, 3000))
        for iid, batch, direction in [
            ("L1", "B1", "L"), ("R1", "B1", "R"),
            ("L2", "B2", "L"), ("R2", "B2", "R"),
        ]:
            self.register_image(iid, batch, direction, (0, 0, 3000, 3000))
            self.verify(iid)
        st, b = self.extract(500, 500, 1500, 1500)
        self.assertEqual(st, 201, b)
        rid = b["receipt"]["receipt_id"]
        self.assertEqual(b["receipt"]["pieces"][0]["batch"], "B1")

        self.condemn("R1")
        st, q = self.query()
        ext = [e for e in q["extracted"] if e["receipt_id"] == rid][0]
        self.assertEqual(ext["current_evidence_status"], "full")
        self.assertEqual(ext["currently_missing_evidence"], [])
        st, d = self.receipt(rid)
        p = d["receipt"]["pieces"][0]
        self.assertFalse(p["cited_combo_still_valid"])   # 原引 B1 组合已失效
        self.assertTrue(p["piece_currently_covered"])    # 但 B2 有效组合仍覆盖
        # 回执组合不被替换
        self.assertEqual((p["batch"], p["left_image_id"], p["right_image_id"]),
                         ("B1", "L1", "R1"))

        # 再判废 B2 的右视 -> 该已取区域彻底无法用存档复原
        self.condemn("R2")
        st, q = self.query()
        ext = [e for e in q["extracted"] if e["receipt_id"] == rid][0]
        self.assertEqual(ext["current_evidence_status"], "none")
        self.assertEqual(ext["currently_missing_evidence"][0]["rect"], rect(500, 500, 1500, 1500))

    def test_post_extraction_verification_fills_unextracted_gap(self):
        # B1 覆盖 [0,0,1000,1000] 并据此剥取 [0,0,500,500]；
        # B2 影像早已登记但未核验，覆盖相邻未取条带 [1000,0,2000,1000]；
        # 剥取后补核验 B2 -> 条带变为可剥，原回执组合不变。
        self.create_profile("P1", (0, 0, 2000, 1000))
        self.register_image("L1", "B1", "L", (0, 0, 1000, 1000))
        self.register_image("R1", "B1", "R", (0, 0, 1000, 1000))
        self.register_image("L2", "B2", "L", (1000, 0, 2000, 1000))
        self.register_image("R2", "B2", "R", (1000, 0, 2000, 1000))
        self.verify("L1"); self.verify("R1")
        st, b = self.extract(0, 0, 500, 500)
        self.assertEqual(st, 201, b)
        rid = b["receipt"]["receipt_id"]

        st, q = self.query()
        # B1 覆盖 [0,0,1000,1000]，剥走 [0,0,500,500]（250000），剩余 L 形 750000 仍有证
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 1_000_000 - 250_000)
        self.assertEqual(q["areas_mm2"]["unextracted_missing_mm2"], 1000 * 1000)  # B2 条带

        # 剥取后补做核验（无需再拍）
        self.assertEqual(self.verify("L2")[0], 200)
        self.assertEqual(self.verify("R2")[0], 200)
        st, q = self.query()
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 750_000 + 1_000_000)
        self.assertEqual(q["areas_mm2"]["unextracted_missing_mm2"], 0)
        # B2 条带作为独立查询范围时全部可剥（合并分区可能与相邻同状态区合并，故按子范围核对）
        st, qb2 = self.query(q=(1000, 0, 2000, 1000))
        self.assertEqual(st, 200, qb2)
        self.assertEqual(qb2["areas_mm2"]["unextracted_ready_mm2"], 1_000_000)
        self.assertEqual(qb2["areas_mm2"]["unextracted_missing_mm2"], 0)

        # 原回执仍是 B1 组合，未被替换
        st, d = self.receipt(rid)
        p = d["receipt"]["pieces"][0]
        self.assertEqual((p["batch"], p["left_image_id"], p["right_image_id"]),
                         ("B1", "L1", "R1"))

        # 补核验后新条带可以剥取（不同回执、不同组合）
        st, b2 = self.extract(1000, 0, 2000, 1000)
        self.assertEqual(st, 201, b2)
        self.assertEqual(b2["receipt"]["pieces"][0]["batch"], "B2")

    def test_registration_coverage_must_be_unextracted(self):
        self.create_profile("P1", (0, 0, 3000, 3000))
        self.register_image("L1", "B1", "L", (0, 0, 3000, 3000))
        self.register_image("R1", "B1", "R", (0, 0, 3000, 3000))
        self.verify("L1"); self.verify("R1")
        st, b = self.extract(500, 500, 1500, 1500)
        self.assertEqual(st, 201, b)
        rid = b["receipt"]["receipt_id"]

        # 新登记影像覆盖与已取范围有面积重叠 -> 拒绝（即使它是新编号/新批次）
        st, b = self.register_image("L-NEW", "B9", "L", (1000, 1000, 2000, 2000))
        self.assertEqual(st, 409)
        self.assertEqual(b["error"]["code"], "image_coverage_overlaps_extraction")
        self.assertEqual(b["error"]["details"]["overlaps"][0]["receipt_id"], rid)
        # 仅边缘接触已取块 -> 允许登记
        st, b = self.register_image("L-EDGE", "B9", "L", (1500, 500, 2500, 1500))
        self.assertEqual(st, 201, b)
        # 完全在未取区域 -> 允许
        st, b = self.register_image("L-FREE", "B9", "L", (2000, 2000, 2800, 2800))
        self.assertEqual(st, 201, b)

    def test_condemned_image_excluded_from_evidence_immediately(self):
        self.create_profile("P1", (0, 0, 1000, 1000))
        self.register_image("L1", "B1", "L", (0, 0, 1000, 1000))
        self.register_image("R1", "B1", "R", (0, 0, 1000, 1000))
        self.verify("L1"); self.verify("R1")
        st, q = self.query()
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 1_000_000)
        self.condemn("L1")
        st, q = self.query()
        self.assertEqual(q["areas_mm2"]["unextracted_ready_mm2"], 0)
        self.assertEqual(q["areas_mm2"]["unextracted_missing_mm2"], 1_000_000)


# ---------------------------------------------------------------------------
# 7. 并发：串行化等价性 + 幂等回放
# ---------------------------------------------------------------------------

class TestConcurrency(HarnessCase):
    def test_parallel_disjoint_extractions_all_accepted_and_disjoint(self):
        self.create_profile(pid="BIG", bounds=(0, 0, 10000, 10000))
        self.assertEqual(self.register_image("LALL", "B0", "L", (0, 0, 10000, 10000), pid="BIG")[0], 201)
        self.assertEqual(self.register_image("RALL", "B0", "R", (0, 0, 10000, 10000), pid="BIG")[0], 201)
        self.verify("LALL"); self.verify("RALL")

        blocks = [(i * 2000, j * 2000, (i + 1) * 2000, (j + 1) * 2000)
                  for i in range(5) for j in range(5)]
        jobs = []
        for (x0, y0, x1, y1) in blocks:
            jobs.append((new_req_id(), (x0, y0, x1, y1)))

        def work(job):
            req_id, (x0, y0, x1, y1) = job
            return self.extract(x0, y0, x1, y1, pid="BIG", req_id=req_id)

        with ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(work, jobs))

        accepted = [b["receipt"] for st, b in results if st == 201]
        rejected = [(st, b) for st, b in results if st != 201]
        self.assertEqual(len(accepted), 25, [r[1].get("error") for r in rejected])
        self.assertEqual(len(rejected), 0)

        # 回执矩形两两无正面积重叠
        rects = [rc["rect"] for rc in accepted]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                self.assertFalse(server.positive_overlap(rects[i], rects[j]),
                                 f"重叠: {rects[i]} vs {rects[j]}")
        # 面积总和 == 剖面面积
        self.assertEqual(sum(server.rect_area(r) for r in rects), 10000 * 10000)

        st, q = self.query(pid="BIG")
        self.assertEqual(st, 200)
        self.assertEqual(q["areas_mm2"]["extracted_mm2"], 10000 * 10000)
        self.assertAreaPartition(q, rect(0, 0, 10000, 10000))
        st, lst = self.receipts("BIG")
        self.assertEqual(len(lst["receipts"]), 25)

        # 每个成功请求同号重试 -> 同一回执（幂等回放）
        for (req_id, blk), (st1, b1) in zip(jobs, results):
            x0, y0, x1, y1 = blk
            st2, b2 = self.extract(x0, y0, x1, y1, pid="BIG", req_id=req_id)
            self.assertEqual(st2, st1)
            self.assertEqual(b2, b1)

    def test_parallel_same_block_exactly_one_wins(self):
        self.create_profile("P1", (0, 0, 2000, 2000))
        self.register_image("L1", "B1", "L", (0, 0, 2000, 2000))
        self.register_image("R1", "B1", "R", (0, 0, 2000, 2000))
        self.verify("L1"); self.verify("R1")

        body_args = [(new_req_id(),) for _ in range(12)]

        def work(req_id):
            return self.extract(100, 100, 1100, 1100, req_id=req_id)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(work, [r[0] for r in body_args]))
        wins = [r for r in results if r[0] == 201]
        losses = [r for r in results if r[0] == 409]
        self.assertEqual(len(wins), 1, results)
        self.assertEqual(len(losses), 11)
        self.assertTrue(all(b["error"]["code"] == "extraction_overlap" for _, b in losses))
        st, lst = self.receipts("P1")
        self.assertEqual(len(lst["receipts"]), 1)

    def test_mixed_concurrent_condemn_verify_extract_no_invariant_break(self):
        self.create_profile("P1", (0, 0, 10000, 10000))
        # 两个全覆盖批次，服务首选 B1；并发判废会让后续剥取改用 B2 或被拒
        for iid, batch, direction in [
            ("L1", "B1", "L"), ("R1", "B1", "R"),
            ("L2", "B2", "L"), ("R2", "B2", "R"),
        ]:
            self.register_image(iid, batch, direction, (0, 0, 10000, 10000))
            self.verify(iid)

        blocks = [(i * 2000, j * 2000, (i + 1) * 2000, (j + 1) * 2000)
                  for i in range(5) for j in range(5)]

        def extract_job(idx_blk):
            idx, blk = idx_blk
            x0, y0, x1, y1 = blk
            return ("extract", new_req_id(),
                    self.extract(x0, y0, x1, y1, req_id=new_req_id()))

        def condemn_job(iid):
            return ("condemn", new_req_id(), self.condemn(iid))

        def verify_job(iid):
            return ("verify", new_req_id(), self.verify(iid))

        jobs = [("ext", (i, b)) for i, b in enumerate(blocks)]
        with ThreadPoolExecutor(max_workers=16) as pool:
            futs = []
            for i, b in enumerate(blocks):
                futs.append(pool.submit(lambda i=i, b=b: self.extract(
                    b[0], b[1], b[2], b[3], req_id=new_req_id())))
            futs.append(pool.submit(lambda: self.condemn("R1")))
            futs.append(pool.submit(lambda: self.condemn("L1")))
            futs.append(pool.submit(lambda: self.verify("L2")))
            futs.append(pool.submit(lambda: self.verify("R2")))
            results = [f.result(timeout=30) for f in futs]

        # 不允许 5xx
        self.assertTrue(all(st < 500 for st, _ in results), results)
        accepted = [b["receipt"] for st, b in results[:25] if st == 201]

        # 所有已接受回执的矩形两两不重叠；分片完整且组合自洽
        rects = [rc["rect"] for rc in accepted]
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                self.assertFalse(server.positive_overlap(rects[i], rects[j]))
        for rc in accepted:
            piece_area = sum(server.rect_area(p["rect"]) for p in rc["pieces"])
            self.assertEqual(piece_area, server.rect_area(rc["rect"]))
            for p in rc["pieces"]:
                # 组合三要素在回执中齐全且方向配对来自同批次
                self.assertTrue(p["left_image_id"] and p["right_image_id"] and p["batch"])
        # 最终查询分区面积守恒
        st, q = self.query()
        self.assertEqual(st, 200)
        self.assertAreaPartition(q, rect(0, 0, 10000, 10000))
        # 数据库层直接核对：无重叠剥取
        conn = sqlite3.connect(self.h.db_path)
        try:
            rows = conn.execute("SELECT receipt_id,x0,y0,x1,y1 FROM extractions").fetchall()
            for i in range(len(rows)):
                for j in range(i + 1, len(rows)):
                    a = rect(rows[i][1], rows[i][2], rows[i][3], rows[i][4])
                    b = rect(rows[j][1], rows[j][2], rows[j][3], rows[j][4])
                    self.assertFalse(server.positive_overlap(a, b))
            # 每张回执的分片面积之和等于剥取面积
            for rid, x0, y0, x1, y1 in rows:
                pa = conn.execute(
                    "SELECT COALESCE(SUM((x1-x0)*(y1-y0)),0) FROM extraction_pieces WHERE receipt_id=?",
                    (rid,)).fetchone()[0]
                self.assertEqual(pa, (x1 - x0) * (y1 - y0))
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 8. 重启持久化（真实子进程）
# ---------------------------------------------------------------------------

class TestRestartPersistence(unittest.TestCase):
    def _start_server(self, db_path, port_file):
        if os.path.exists(port_file):
            os.remove(port_file)
        log_path = os.path.join(os.path.dirname(db_path),
                                f"server-{os.path.basename(port_file)}.log")
        log_f = open(log_path, "wb")
        proc = subprocess.Popen(
            [sys.executable, "-I", SERVER_PATH, "--db", db_path,
             "--host", "127.0.0.1", "--port", "0", "--port-file", port_file, "--quiet"],
            stdout=log_f, stderr=subprocess.STDOUT,
        )
        proc._archaeo_log = log_f  # type: ignore[attr-defined]
        deadline = time.time() + 20
        while time.time() < deadline and not os.path.exists(port_file):
            if proc.poll() is not None:
                log_f.close()
                with open(log_path, "rb") as f:
                    err = f.read().decode(errors="replace")
                raise RuntimeError(f"server exited early, log:\n{err}")
            time.sleep(0.05)
        self.assertTrue(os.path.exists(port_file), "port file not written")
        with open(port_file) as f:
            port = int(f.read().strip())
        base = f"http://127.0.0.1:{port}"
        # 等待健康检查
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                st, _ = http_call(base, "GET", "/health", timeout=2)
                if st == 200:
                    break
            except Exception:
                time.sleep(0.1)
        else:
            self._stop(proc)
            raise RuntimeError("server not healthy")
        return proc, base

    def _stop(self, proc):
        if proc is None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        log_f = getattr(proc, "_archaeo_log", None)
        if log_f is not None:
            try:
                log_f.close()
            except Exception:
                pass

    def test_data_survives_restart_and_current_missing_recomputed(self):
        tmpdir = tempfile.mkdtemp(prefix="archaeo-restart-")
        db_path = os.path.join(tmpdir, "restart.db")
        pf1 = os.path.join(tmpdir, "port1")
        pf2 = os.path.join(tmpdir, "port2")
        proc = None
        try:
            proc, base = self._start_server(db_path, pf1)

            def call(method, path, body=None):
                return http_call(base, method, path, body)

            st, b = call("POST", "/api/profiles",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "bounds": rect(0, 0, 3000, 3000)})
            self.assertEqual(st, 201, b)
            for iid, batch, d, cov in [
                ("L1", "B1", "L", rect(0, 0, 3000, 3000)),
                ("R1", "B1", "R", rect(0, 0, 3000, 3000)),
            ]:
                st, b = call("POST", "/api/images",
                             {"req_id": new_req_id(), "image_id": iid, "profile_id": "P1",
                              "batch": batch, "direction": d, "rect": cov})
                self.assertEqual(st, 201, b)
                st, b = call("POST", f"/api/images/{iid}/verify", {"req_id": new_req_id()})
                self.assertEqual(st, 200, b)
            st, b = call("POST", "/api/extractions",
                         {"req_id": new_req_id(), "profile_id": "P1",
                          "rect": rect(500, 500, 1500, 1500)})
            self.assertEqual(st, 201, b)
            rid = b["receipt"]["receipt_id"]
            # 判废一张影像后再重启，验证「当前缺证」基于持久化状态重算
            st, b = call("POST", "/api/images/R1/condemn",
                         {"req_id": new_req_id(), "reason": "重启前判废"})
            self.assertEqual(st, 200, b)

            self._stop(proc)
            proc = None

            # 直接检查 SQLite 文件中记录仍在
            conn = sqlite3.connect(db_path)
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM profiles").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM images").fetchone()[0], 2)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM extractions").fetchone()[0], 1)
                self.assertEqual(
                    conn.execute("SELECT status FROM images WHERE image_id='R1'").fetchone()[0],
                    "condemned")
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM extraction_pieces WHERE receipt_id=?",
                                 (rid,)).fetchone()[0], 1)
                self.assertGreaterEqual(
                    conn.execute("SELECT COUNT(*) FROM write_requests").fetchone()[0], 5)
            finally:
                conn.close()

            # 重启服务（新端口），数据与历史依据仍可核对
            proc, base2 = self._start_server(db_path, pf2)
            st, q = http_call(base2, "GET", "/api/profiles/P1/query")
            self.assertEqual(st, 200, q)
            self.assertEqual(q["areas_mm2"]["extracted_currently_missing_mm2"], 1_000_000)
            ext = q["extracted"][0]
            self.assertEqual(ext["receipt_id"], rid)
            self.assertEqual(ext["currently_missing_evidence"][0]["rect"],
                             rect(500, 500, 1500, 1500))

            st, d = http_call(base2, "GET", f"/api/receipts/{rid}")
            self.assertEqual(st, 200, d)
            p = d["receipt"]["pieces"][0]
            self.assertEqual((p["batch"], p["left_image_id"], p["right_image_id"]),
                             ("B1", "L1", "R1"))
            self.assertEqual(p["cited_right_status"], "condemned")

            st, lst = http_call(base2, "GET", "/api/images?profile_id=P1")
            self.assertEqual(st, 200)
            statuses = {im["image_id"]: im["status"] for im in lst["images"]}
            self.assertEqual(statuses, {"L1": "verified", "R1": "condemned"})
        finally:
            if proc is not None:
                self._stop(proc)
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
