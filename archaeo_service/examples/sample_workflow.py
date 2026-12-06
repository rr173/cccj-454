#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
土样检测送样办理示例（仅 Python 标准库）。

前置：先启动服务（另开终端）：
    cd /workspace/archaeo_service
    python3 server.py --db ./sample_demo.db --host 127.0.0.1 --port 8765

然后运行：
    python3 examples/sample_workflow.py --base-url http://127.0.0.1:8765

脚本会完整走一遍：
  建剖面/影像/核验/剥取（准备一张剥取回执）
  -> 回执首次入库一盒（净重 100mg，固定最低留样 60mg）
  -> 分装为 40/60 两盒
  -> 查询全部可行分配下的保证留样
  -> 尝试锁 60mg 盒（边界成功）
  -> 尝试再锁 40mg 盒（留样不足 422，打印拒绝明细）
  -> 撤回第一单释放盒子
  -> 两盒重新混合为 100mg
  -> 分装 70/30，锁 30mg 盒（自由盒 70 >= 60）并确认交接
  -> 交接后查询：已交接盒不再计入自由留样，保证量仍为 70
"""

import argparse
import json
import sys
import uuid
import urllib.error
import urllib.request


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict = None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            body = dict(body)
            body.setdefault("req_id", uuid.uuid4().hex)
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def show(self, title, status, payload):
        print(f"\n{'=' * 72}\n■ {title}  [HTTP {status}]\n{'=' * 72}")
        print(json.dumps(payload, ensure_ascii=False, indent=2))


def rect(x0, y0, x1, y1):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


def expect(status, expected, title):
    if status != expected:
        print(f"\n✗ {title}: 期望 HTTP {expected}，实际 {status}", file=sys.stderr)
        sys.exit(1)


def run(base: str) -> int:
    c = Client(base)
    pid = "SAMPLE-DEMO"

    # ---- 0. 健康检查 ----
    st, h = c.call("GET", "/health")
    expect(st, 200, "health")
    print("health:", h["status"], h["version"])

    # ---- 1. 准备一张剥取回执（沿用既有证据流程） ----
    st, b = c.call("POST", "/api/profiles", {
        "profile_id": pid, "name": "送样示例剖面", "bounds": rect(0, 0, 200, 200)})
    expect(st, 201, "create profile")
    for iid, d in (("SD-L1", "L"), ("SD-R1", "R")):
        st, b = c.call("POST", "/api/images", {
            "image_id": iid, "profile_id": pid, "batch": "SD-B1",
            "direction": d, "rect": rect(0, 0, 200, 200)})
        expect(st, 201, f"register {iid}")
        st, b = c.call("POST", f"/api/images/{iid}/verify", {})
        expect(st, 200, f"verify {iid}")
    st, b = c.call("POST", "/api/extractions", {
        "profile_id": pid, "rect": rect(0, 0, 200, 200), "note": "送样示例剥取"})
    expect(st, 201, "extraction")
    receipt_id = b["receipt"]["receipt_id"]
    print("剥取回执:", receipt_id)

    # ---- 2. 回执首次入库：B0=100mg，该回执最低留样固定 60mg ----
    st, b = c.call("POST", "/api/sample-intakes", {
        "receipt_id": receipt_id, "box_id": "SB-B0",
        "net_weight_mg": 100, "min_reserve_mg": 60})
    c.show("1. 回执首次入库一盒（净重 100mg，最低留样 60mg）", st, b)
    expect(st, 201, "intake")

    # ---- 3. 分装 B0 -> SB-N1=40, SB-N2=60（总重守恒） ----
    st, b = c.call("POST", "/api/sample-operations", {
        "profile_id": pid, "inputs": ["SB-B0"],
        "outputs": [{"box_id": "SB-N1", "weight_mg": 40},
                    {"box_id": "SB-N2", "weight_mg": 60}],
        "note": "按称重分装，比例未知"})
    c.show("2. 分装 B0 -> N1(40)/N2(60)", st, b)
    expect(st, 201, "split")

    # ---- 4. 查询保证留样：两盒皆自由 -> 该回执 100mg 全部可保证 ----
    st, q = c.call("GET", f"/api/profiles/{pid}/sample-reserves")
    c.show("3. 查询全部可行分配下的保证最少留样", st, q)
    expect(st, 200, "reserves")
    assert q["receipts"][0]["guaranteed_min_mg"] == 100

    # ---- 5. 锁 N2(60)：自由盒只剩 N1(40)；纯来源分装下 g=40 < 60 -> 422 ----
    st, b = c.call("POST", "/api/test-orders",
                   {"profile_id": pid, "box_ids": ["SB-N2"], "note": "第一次尝试"})
    c.show("4a. 尝试锁 N2(60)（留样不足，预期 422）", st, b)
    expect(st, 422, "lock N2 rejected")
    deficient = b["error"]["details"]["deficient"]
    assert deficient[0]["guaranteed_min_mg"] == 40, deficient

    # ---- 6. 改锁 N1(40)：自由盒 N2(60) -> g=60 恰好满足 -> 201 ----
    st, b = c.call("POST", "/api/test-orders",
                   {"profile_id": pid, "box_ids": ["SB-N1"], "note": "边界锁单"})
    c.show("4b. 锁 N1(40)（锁定后 N2 保证 60mg，恰好达标）", st, b)
    expect(st, 201, "lock N1 accepted")
    order_id = b["order"]["order_id"]
    assert b["reserve_check"]["receipts"][0]["guaranteed_min_mg"] == 60

    # ---- 7. 查询检测单名单与状态 ----
    st, b = c.call("GET", f"/api/test-orders/{order_id}")
    c.show("5. 查询检测单盒名单与状态", st, b)
    expect(st, 200, "order detail")
    assert b["order"]["status"] == "pending"

    # ---- 8. 整单撤回：N1 释放回在库 ----
    st, b = c.call("POST", f"/api/test-orders/{order_id}/withdraw", {})
    c.show("6. 整单撤回（释放 N1）", st, b)
    expect(st, 200, "withdraw")
    assert b["changed"] and b["released_boxes"] == 1

    # ---- 9. N1+N2 重新混合为 M1=100，再分装 M1A=70 / M1B=30 ----
    st, b = c.call("POST", "/api/sample-operations", {
        "profile_id": pid, "inputs": ["SB-N1", "SB-N2"],
        "outputs": [{"box_id": "SB-M1", "weight_mg": 100}]})
    expect(st, 201, "merge")
    st, b = c.call("POST", "/api/sample-operations", {
        "profile_id": pid, "inputs": ["SB-M1"],
        "outputs": [{"box_id": "SB-M1A", "weight_mg": 70},
                    {"box_id": "SB-M1B", "weight_mg": 30}]})
    c.show("7. 重新混合后分装 M1A(70)/M1B(30)", st, b)
    expect(st, 201, "re-split")

    # ---- 10. 锁 M1B(30)：自由 M1A(70) >= 60 -> 成功并确认交接 ----
    st, b = c.call("POST", "/api/test-orders",
                   {"profile_id": pid, "box_ids": ["SB-M1B"], "note": "送实验室消耗检测"})
    c.show("8. 锁定 M1B(30)（自由 M1A 保证 70 >= 60）", st, b)
    expect(st, 201, "lock M1B")
    order2 = b["order"]["order_id"]
    st, b = c.call("POST", f"/api/test-orders/{order2}/handover", {})
    c.show("9. 确认交接（样品离库，不可撤回）", st, b)
    expect(st, 200, "handover")
    assert b["order"]["status"] == "handed"
    st, b = c.call("POST", f"/api/test-orders/{order2}/withdraw", {})
    expect(st, 409, "withdraw handed must fail")
    print("已交接单撤回被拒绝:", b["error"]["code"])

    # ---- 11. 最终留样查询 ----
    st, q = c.call("GET", f"/api/profiles/{pid}/sample-reserves")
    c.show("10. 交接后剖面保证留样（M1B 已离库扣除；M1A 在库）", st, q)
    expect(st, 200, "final reserves")
    r = q["receipts"][0]
    assert r["guaranteed_min_mg"] == 70, r
    assert r["min_reserve_mg"] == 60 and r["sufficient"]

    print("\n✅ 土样送样示例流程全部符合预期。")
    print("   提示：所有写请求均带 req_id，重试请复用同一 req_id 与同一 body；")
    print("   可用 `python3 -m unittest test_samples -v` 运行 32 个自动化测试。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="土样检测送样办理示例")
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    args = ap.parse_args(argv)
    try:
        return run(args.base_url)
    except urllib.error.URLError as e:
        print(f"无法连接服务 {args.base_url}: {e}\n请先启动: python3 server.py --port 8765",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
