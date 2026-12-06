#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
剖面年代编目（v1.2）完整调用示例（仅 Python 标准库）。

前置：先启动服务（另开终端）：
    cd /workspace/archaeo_service
    python3 server.py --db ./dating_demo.db --host 127.0.0.1 --port 8765

然后运行：
    python3 examples/dating_workflow.py --base-url http://127.0.0.1:8765

脚本覆盖任务主线：
  A. 单来源分装盒：交接盒上登记取样与多段测量区间（空档保留）-> 签发目录；
     用与测量不相交的研究范围签发被 422 拒绝 -> 更正测量 -> 重新签发；
     旧目录原样保留、不被更正改写。
  B. 混装盒来源未知（任务开场场景）：两张回执各 10mg 混合成 MC=4/MD=16，
     MC 交接给实验室，盒上一份 4mg 同源取样的测量 [1900,1910] 无法辨认
     来自哪张回执；档案员给出研究范围、个别界限与严格先后后，目录给出
     两张回执在所有完整解释下的精确可能年份区间。
  C. 幂等重试与目录原样查询。

所有写请求都带 req_id；脚本用本次运行的随机后缀保证可对同一服务重复运行。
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
        req = urllib.request.Request(self.base + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def show(self, title, status, payload, limit=None):
        print(f"\n{'=' * 74}\n■ {title}  [HTTP {status}]\n{'=' * 74}")
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        if limit and len(text) > limit:
            text = text[:limit] + "\n... (截断)"
        print(text)


def rect(x0, y0, x1, y1):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


def expect(status, expected, title):
    if status != expected:
        print(f"\n✗ {title}: 期望 HTTP {expected}，实际 {status}", file=sys.stderr)
        sys.exit(1)


def years_of(catalog, rid):
    for py in catalog["possible_years"]:
        if py["receipt_id"] == rid:
            return py["year_intervals"]
    raise KeyError(rid)


def prepare_receipt(c, pid, tag, batch, tile, suffix):
    """建剖面（若不存在由调用方保证）+ 同批次左右核验影像 + 剥取，返回回执 id。"""
    for iid, direction in ((f"DL-{tag}-{suffix}", "L"),
                           (f"DR-{tag}-{suffix}", "R")):
        st, b = c.call("POST", "/api/images", {
            "image_id": iid, "profile_id": pid, "batch": batch,
            "direction": direction, "rect": tile})
        expect(st, 201, f"登记影像 {iid}")
        st, b = c.call("POST", f"/api/images/{iid}/verify", {})
        expect(st, 200, f"核验影像 {iid}")
    st, b = c.call("POST", "/api/extractions",
                   {"profile_id": pid, "rect": tile, "note": f"年代示例剥取 {tag}"})
    expect(st, 201, f"剥取回执 {tag}")
    return b["receipt"]["receipt_id"]


def intake(c, rid, box, weight, min_reserve=0):
    st, b = c.call("POST", "/api/sample-intakes", {
        "receipt_id": rid, "box_id": box,
        "net_weight_mg": weight, "min_reserve_mg": min_reserve})
    expect(st, 201, f"入库 {box}")
    return b


def operate(c, pid, inputs, outputs):
    st, b = c.call("POST", "/api/sample-operations", {
        "profile_id": pid, "inputs": inputs,
        "outputs": [{"box_id": bid, "weight_mg": w} for bid, w in outputs]})
    expect(st, 201, "混合/分装操作")
    return b


def hand_box(c, pid, box):
    st, b = c.call("POST", "/api/test-orders",
                   {"profile_id": pid, "box_ids": [box], "note": "送实验室"})
    expect(st, 201, f"锁定检测单 {box}")
    oid = b["order"]["order_id"]
    st, b = c.call("POST", f"/api/test-orders/{oid}/handover", {})
    expect(st, 200, f"确认交接 {box}")
    return oid


def run(base: str) -> int:
    c = Client(base)
    s = uuid.uuid4().hex[:8]
    print(f"本次运行后缀: {s}")

    st, h = c.call("GET", "/health")
    expect(st, 200, "health")
    print("health:", h["status"], h["service"], h["version"])
    assert h["version"] == "1.2.0", h

    # =====================================================================
    # A. 单来源分装：多段测量区间 + 拒绝 + 更正 + 旧目录不可变
    # =====================================================================
    pa = f"DD-A-{s}"
    st, b = c.call("POST", "/api/profiles", {
        "profile_id": pa, "name": "年代编目示例-A 单来源",
        "bounds": rect(0, 0, 200, 200)})
    expect(st, 201, "建剖面 A")
    rA = prepare_receipt(c, pa, f"A{s}", f"DD-BA-{s}", rect(0, 0, 200, 200), s)
    print("A 剖面回执:", rA)

    intake(c, rA, f"DD-A0-{s}", 100)
    operate(c, pa, [f"DD-A0-{s}"], [(f"DD-H1-{s}", 30), (f"DD-K1-{s}", 70)])
    hand_box(c, pa, f"DD-H1-{s}")  # 30mg 交接给实验室，70mg 留存

    st, b = c.call("POST", "/api/date-samples", {
        "sample_id": f"DD-S1-{s}", "box_id": f"DD-H1-{s}", "used_mg": 10,
        "year_intervals": [[1900, 1920], [1940, 1960]],
        "note": "AMS 测年，校准曲线给出两段允许年份"})
    expect(st, 201, "登记取样 S1（多段区间）")
    c.show("A1. 实验室登记取样 + 多段年代结果（空档保留）", st, b)

    req_c1 = uuid.uuid4().hex
    st, c1 = c.call("POST", "/api/date-catalogs", {
        "req_id": req_c1, "catalog_id": f"DD-C1-{s}", "profile_id": pa,
        "study_year_range": [1800, 2026],
        "note": "A 剖面第一次签发"})
    expect(st, 201, "签发目录 C1")
    c.show("A2. 签发年代目录 C1（R_A 的可能年份=测量两段）", st, c1, limit=2600)
    assert years_of(c1["catalog"], rA) == [[1900, 1920], [1940, 1960]]

    # 与测量完全不相交的研究范围 -> 无完整解释 -> 422，且不保存目录
    st, rej = c.call("POST", "/api/date-catalogs", {
        "catalog_id": f"DD-CBAD-{s}", "profile_id": pa,
        "study_year_range": [2000, 2030]})
    expect(st, 422, "不相交范围应被拒绝")
    c.show("A3. 研究范围与现行测量冲突 -> 422 date_catalog_infeasible", st, rej)
    assert rej["error"]["code"] == "date_catalog_infeasible"
    assert rej["error"]["details"]["reason"] == "year_infeasible"

    # 实验室更正年代结果（追加版本，不释放材料）
    st, corr = c.call("POST", f"/api/date-samples/DD-S1-{s}/date-result", {
        "year_intervals": [[1980, 2010]], "note": "重新校准后更正"})
    expect(st, 200, "更正 S1 年代结果")
    print(f"\nA4. 更正后版本 v{corr['sample']['version']}，"
          f"区间={corr['sample']['year_intervals']}；已用材料仍为 "
          f"{corr['sample']['used_mg']}mg")
    assert corr["sample"]["version"] == 2
    assert corr["sample"]["used_mg"] == 10

    st, c2 = c.call("POST", "/api/date-catalogs", {
        "catalog_id": f"DD-C2-{s}", "profile_id": pa,
        "study_year_range": [1800, 2026]})
    expect(st, 201, "更正后签发 C2")
    assert years_of(c2["catalog"], rA) == [[1980, 2010]]
    print("A5. C2 中 R_A 可能年份:", years_of(c2["catalog"], rA))

    # 旧目录原样查询，未被更正改写
    st, old = c.call("GET", f"/api/date-catalogs/DD-C1-{s}")
    expect(st, 200, "查询旧目录 C1")
    assert old["catalog"] == c1["catalog"]
    assert years_of(old["catalog"], rA) == [[1900, 1920], [1940, 1960]]
    assert old["catalog"]["adopted_samplings"][0]["version"] == 1
    print("A6. 旧目录 C1 原样保留：仍采用 v1 依据",
          old["catalog"]["adopted_samplings"][0]["year_intervals"])

    # 幂等：同一 req_id + 同一 body 重试 C2 签发 -> 同一目录
    replay_body = {"req_id": req_c1, "catalog_id": f"DD-C1-{s}",
                   "profile_id": pa, "study_year_range": [1800, 2026],
                   "note": "A 剖面第一次签发"}
    st, replay = c.call("POST", "/api/date-catalogs", replay_body)
    expect(st, 201, "C1 同号重试")
    assert replay == c1
    print("A7. 同 req_id 重试返回原目录（同一 catalog_id 与完整文档）")

    # =====================================================================
    # B. 混装盒来源未知：两份同源材料混装后交接，取样无法辨认回执
    # =====================================================================
    pb = f"DD-B-{s}"
    st, b = c.call("POST", "/api/profiles", {
        "profile_id": pb, "name": "年代编目示例-B 混装来源未知",
        "bounds": rect(0, 0, 400, 120)})
    expect(st, 201, "建剖面 B")
    r1 = prepare_receipt(c, pb, f"B1{s}", f"DD-BB1-{s}", rect(0, 0, 200, 120), s)
    r2 = prepare_receipt(c, pb, f"B2{s}", f"DD-BB2-{s}", rect(200, 0, 400, 120), s)
    print("B 剖面回执:", r1, "<- 早于 ->", r2)

    intake(c, r1, f"DD-IA-{s}", 10)
    intake(c, r2, f"DD-IB-{s}", 10)
    # 两回执各 10mg 混合 -> MC=4（送检/交接）、MD=16（留存），守恒 20=20
    operate(c, pb, [f"DD-IA-{s}", f"DD-IB-{s}"],
            [(f"DD-MC-{s}", 4), (f"DD-MD-{s}", 16)])
    hand_box(c, pb, f"DD-MC-{s}")

    st, b = c.call("POST", "/api/date-samples", {
        "sample_id": f"DD-SM-{s}", "box_id": f"DD-MC-{s}", "used_mg": 4,
        "year_intervals": [[1900, 1910]],
        "note": "混装盒 MC 中取 4mg 同源材料定年；来源回执未知"})
    expect(st, 201, "登记混装盒取样 SM")
    c.show("B1. 混装交接盒 MC(4mg) 上的取样测量 [1900,1910]", st, b)

    st, cb = c.call("POST", "/api/date-catalogs", {
        "catalog_id": f"DD-CB-{s}", "profile_id": pb,
        "study_year_range": [1800, 2026],
        "receipt_limits": [{"receipt_id": r2, "year_range": [1850, 1950]}],
        "ordering": [{"earlier_receipt_id": r1, "later_receipt_id": r2}],
        "note": "档案员研究范围 + R2 更窄界限 + R1 严格早于 R2"})
    expect(st, 201, "签发混装剖面目录 CB")
    c.show("B2. 年代目录：每张回执在所有完整解释下的可能年份", st, cb, limit=3200)

    got_r1 = years_of(cb["catalog"], r1)
    got_r2 = years_of(cb["catalog"], r2)
    print(f"\nB3. 结论：\n  {r1[:16]}… 可能年份区间 = {got_r1}\n"
          f"  {r2[:16]}… 可能年份区间 = {got_r2}")
    # 手工推导（测试 test_flagship_mix_ambiguity_full_coupling 同样锁定）：
    # 取样可绑 R1 或 R2；合并全部完整解释：R1=[1800,1910]，R2=[1900,1950]。
    assert got_r1 == [[1800, 1910]], got_r1
    assert got_r2 == [[1900, 1950]], got_r2
    w = cb["catalog"]["complete_interpretation_witness"]
    print("B4. 一份完整解释见证：取样归属 =",
          {k: v[:16] + "…" for k, v in w["binding"].items()},
          "；年份 =", {k[:16] + "…": v for k, v in w["years"].items()})

    # 列表查询
    st, lst = c.call("GET", f"/api/date-catalogs?profile_id={pb}")
    expect(st, 200, "目录列表")
    print("B5. 剖面 B 已签发目录:", [x["catalog_id"] for x in lst["catalogs"]])

    print("\n✅ 年代编目示例全部符合预期。")
    print("   自动化测试：python3 -m unittest test_dating -v （29 个用例，含穷举 oracle 对拍）")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="剖面年代编目调用示例")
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
