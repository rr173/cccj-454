#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
保护性回填（铺填 / 揭开）办理示例（仅 Python 标准库）。

前置：先启动服务（另开终端）：
    cd /workspace/archaeo_service
    python3 server.py --db ./backfill_demo.db --host 127.0.0.1 --port 8765

然后运行：
    python3 examples/backfill_workflow.py --base-url http://127.0.0.1:8765

脚本会完整走一遍「考古工地保护性回填」：
  准备剖面 + 同批次左右核验影像 + 两张相邻剥取回执
  -> 库管登记三个批号（可复用隔离料 / 可复用填料 / 一次性报废填料）
  -> 领班铺隔离层（贴原剥取面；另有一条跨两张回执的隔离带）
  -> 演示两类整笔拒绝（隔离料铺在已有层上、填料铺在裸面）
  -> 铺两层填料并按矩形查询「从内到外」层厚与批次
  -> 局部揭开到统一保留厚度 12mm：部分填料按实际体积退库/报废
  -> 演示切薄隔离层被整笔拒绝（别处也不动）
  -> 继续揭开到隔离层边界 10mm、再降到 0 取走隔离层
  -> 库管核对各批次 可用 / 现场留存 / 报废 与守恒恒等式
  -> 同一 req_id 重试返回同一作业编号（幂等约定）
所有关键数字都带断言；脚本可对同一服务重复运行（编号带随机后缀）。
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
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def expect(self, label: str, method: str, path: str, body=None, want: int = 200):
        status, payload = self.call(method, path, body)
        if status != want:
            print(f"❌ {label}：期望 HTTP {want}，实际 {status}")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            sys.exit(1)
        print(f"✓ {label} [HTTP {status}]")
        return payload


def rect(x0, y0, x1, y1):
    return {"x0": x0, "y0": y0, "x1": x1, "y1": y1}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    args = ap.parse_args()
    c = Client(args.base_url)
    suf = uuid.uuid4().hex[:8]
    P = f"P-BF-{suf}"
    ISO = f"ISO-{suf}"          # 隔离料，揭出可复用
    FILL_RE = f"FILL-RE-{suf}"   # 填料，揭出可复用
    FILL_X = f"FILL-X-{suf}"     # 填料，揭出即报废

    print(f"服务 {args.base_url}；本次运行编号后缀 {suf}")
    health = c.expect("健康检查", "GET", "/health")
    print(f"  service={health['service']} version={health['version']}")

    # ---- 0. 现场准备：400×400 剖面，两张相邻剥取回执（各 200×400） ----
    c.expect("登记剖面", "POST", "/api/profiles", {
        "profile_id": P, "name": "保护性回填走查剖面",
        "bounds": rect(0, 0, 400, 400)}, want=201)

    for iid, direction in ((f"L-{suf}", "L"), (f"R-{suf}", "R")):
        c.expect(f"登记{direction}视影像 {iid}", "POST", "/api/images", {
            "image_id": iid, "profile_id": P, "batch": f"EV-{suf}",
            "direction": direction, "rect": rect(0, 0, 400, 400)}, want=201)
        c.expect(f"核验影像 {iid}", "POST", f"/api/images/{iid}/verify", {})

    receipt_ids = []
    for r in ((0, 0, 200, 400), (200, 0, 400, 400)):
        b = c.expect(f"登记剥取回执 {r}", "POST", "/api/extractions",
                     {"profile_id": P, "rect": rect(*r)}, want=201)
        receipt_ids.append(b["receipt"]["receipt_id"])
    print(f"  两张回执：{receipt_ids}（半开矩形贴边相邻）")

    # ---- 1. 库管登记三个批号（各 1,000,000 mm³ 初始可用体积） ----
    c.expect("登记可复用隔离料批次", "POST", "/api/backfill/batches", {
        "batch_id": ISO, "purpose": "isolation",
        "initial_volume_mm3": 1_000_000, "reusable": True,
        "note": "原剥取面隔离层，揭出后回收"}, want=201)
    c.expect("登记可复用填料批次", "POST", "/api/backfill/batches", {
        "batch_id": FILL_RE, "purpose": "fill",
        "initial_volume_mm3": 1_000_000, "reusable": True}, want=201)
    c.expect("登记一次性填料批次", "POST", "/api/backfill/batches", {
        "batch_id": FILL_X, "purpose": "fill",
        "initial_volume_mm3": 1_000_000, "reusable": False}, want=201)

    # ---- 2. 铺隔离层：左上 200×200 贴原面，厚 10mm（体积 400,000 mm³） ----
    p_iso = c.expect("铺填隔离层 10mm", "POST", "/api/backfill/placements", {
        "profile_id": P, "batch_id": ISO,
        "rect": rect(0, 0, 200, 200), "thickness_mm": 10,
        "note": "第一层隔离，领班指定 10mm"}, want=201)
    iso_op = p_iso["operation"]["op_id"]
    assert p_iso["operation"]["total_volume_mm3"] == 200 * 200 * 10 == 400_000
    print(f"  作业编号 {iso_op}；扣料 400000 mm³；"
          f"跨回执 {p_iso['operation']['crossed_receipt_ids']}")

    # ---- 3. 整笔拒绝演示 A：隔离料铺在已有层上（与隔离区相交） ----
    bad = c.expect("隔离料铺在已有层上 -> 422 整笔拒绝", "POST",
                   "/api/backfill/placements", {
                       "profile_id": P, "batch_id": ISO,
                       "rect": rect(100, 100, 300, 300), "thickness_mm": 5},
                   want=422)
    print(f"  错误码：{bad['error']['code']}；违规子区已在 details 给出；"
          f"料库与现场均未变动")

    # ---- 4. 整笔拒绝演示 B：填料铺在裸露原面（右半上块尚无隔离） ----
    bad = c.expect("填料铺在无隔离裸面 -> 422 整笔拒绝", "POST",
                   "/api/backfill/placements", {
                       "profile_id": P, "batch_id": FILL_RE,
                       "rect": rect(200, 0, 400, 200), "thickness_mm": 3},
                   want=422)
    print(f"  错误码：{bad['error']['code']}")

    # ---- 5. 在隔离层上依次铺可复用填料 3mm、报废填料 7mm ----
    c.expect("铺可复用填料 3mm", "POST", "/api/backfill/placements", {
        "profile_id": P, "batch_id": FILL_RE,
        "rect": rect(0, 0, 200, 200), "thickness_mm": 3}, want=201)
    c.expect("铺一次性填料 7mm", "POST", "/api/backfill/placements", {
        "profile_id": P, "batch_id": FILL_X,
        "rect": rect(0, 0, 200, 200), "thickness_mm": 7}, want=201)

    # 跨两张回执的下条带再铺 5mm 隔离层（作业范围跨多张回执）
    p_cross = c.expect("跨两张回执铺隔离层 5mm", "POST",
                       "/api/backfill/placements", {
                           "profile_id": P, "batch_id": ISO,
                           "rect": rect(0, 200, 400, 400), "thickness_mm": 5},
                       want=201)
    assert set(p_cross["operation"]["crossed_receipt_ids"]) == set(receipt_ids)

    # ---- 6. 领班按矩形查当前「从内到外」层厚与批次 ----
    q = c.expect("领班矩形层状查询", "GET",
                 f"/api/backfill/query?profile_id={P}&x0=0&y0=0&x1=200&y1=200")
    target = [r for r in q["regions"] if r["rect"] == rect(0, 0, 200, 200)][0]
    print("  [0,0,200,200] 当前从内到外：")
    for layer in target["layers"]:
        print(f"    #{layer['seq']} {layer['purpose_cn']} "
              f"批次={layer['batch_id']} 剩余厚度={layer['thickness_mm']}mm "
              f"可复用={layer['reusable']}")
    assert target["total_thickness_mm"] == 20
    assert [(l["batch_id"], l["thickness_mm"]) for l in target["layers"]] == \
        [(ISO, 10), (FILL_RE, 3), (FILL_X, 7)]
    assert q["areas_mm2"]["area_conserved"] is True

    # ---- 7. 局部揭开：统一保留总厚 12mm（隔离 10 完整保留，揭部分填料） ----
    u1 = c.expect("揭开至统一保留 12mm", "POST", "/api/backfill/uncovers", {
        "profile_id": P, "rect": rect(0, 0, 200, 200),
        "retain_thickness_mm": 12, "note": "复查前局部揭开上层填料"}, want=201)
    u1op = u1["operation"]
    print("  揭开明细（按原批次实际占据体积）：")
    for d in u1op["batch_details"]:
        tag = "退回原批次可用量" if d["disposition"] == "returned_reusable" else "计报废"
        print(f"    {d['batch_id']}({d['purpose_cn']}) 揭出 {d['removed_volume_mm3']} mm³ -> {tag}")
    bd = {d["batch_id"]: d for d in u1op["batch_details"]}
    assert bd[FILL_RE]["removed_volume_mm3"] == 200 * 200 * 1 == 40_000
    assert bd[FILL_RE]["disposition"] == "returned_reusable"
    assert bd[FILL_X]["removed_volume_mm3"] == 200 * 200 * 7 == 280_000
    assert bd[FILL_X]["disposition"] == "scrapped"
    assert u1op["total_removed_volume_mm3"] == 320_000

    # ---- 8. 切薄隔离层 -> 422，整笔拒绝（标准区仍保持 12mm 栈） ----
    bad = c.expect("保留 5mm 会切薄 10mm 隔离层 -> 422", "POST",
                   "/api/backfill/uncovers", {
                       "profile_id": P, "rect": rect(0, 0, 200, 200),
                       "retain_thickness_mm": 5}, want=422)
    print(f"  错误码：{bad['error']['code']}；"
          f"违规区 {bad['error']['details']['violating_regions']}")
    q2 = c.expect("拒绝后复查层状查询", "GET",
                  f"/api/backfill/query?profile_id={P}&x0=0&y0=0&x1=200&y1=200")
    t2 = [r for r in q2["regions"] if r["rect"] == rect(0, 0, 200, 200)][0]
    assert t2["total_thickness_mm"] == 12
    print("  拒绝后现场仍为：ISO10 + FILL-RE 剩余 2 = 12mm（别处也未先动）")

    # ---- 9. 继续揭开到隔离层边界 10mm（剩余可复用填料 2mm 全部揭出） ----
    u2 = c.expect("揭开至隔离层边界 10mm", "POST", "/api/backfill/uncovers", {
        "profile_id": P, "rect": rect(0, 0, 200, 200),
        "retain_thickness_mm": 10}, want=201)
    bd2 = {d["batch_id"]: d for d in u2["operation"]["batch_details"]}
    assert bd2[FILL_RE]["removed_volume_mm3"] == 200 * 200 * 2 == 80_000

    # ---- 10. 再降到 0：隔离层一并取走；可复用隔离料记回原批次 ----
    u3 = c.expect("揭开至 0（隔离层一并取走）", "POST", "/api/backfill/uncovers", {
        "profile_id": P, "rect": rect(0, 0, 200, 200),
        "retain_thickness_mm": 0}, want=201)
    bd3 = {d["batch_id"]: d for d in u3["operation"]["batch_details"]}
    assert bd3[ISO]["removed_volume_mm3"] == 400_000
    assert bd3[ISO]["disposition"] == "returned_reusable"

    # ---- 11. 按作业编号查当时单据（铺料用量 / 退库报废明细） ----
    doc = c.expect("按作业编号查铺填单据", "GET",
                   f"/api/backfill/operations/{iso_op}")
    assert doc["operation"]["op_id"] == iso_op
    assert doc["operation"]["total_volume_mm3"] == 400_000
    doc_u = c.expect("按作业编号查揭开退库/报废明细", "GET",
                     f"/api/backfill/operations/{u1op['op_id']}")
    assert doc_u["operation"]["batch_details"]

    # ---- 12. 幂等重试：同一 req_id + 同一内容返回同一作业编号 ----
    # 选在步骤 10 后已重新裸露的 [0,0,200,200] 内部小矩形。
    idem_req = f"idem-{suf}"
    idem_body = {"req_id": idem_req, "profile_id": P, "batch_id": ISO,
                 "rect": rect(10, 10, 70, 70), "thickness_mm": 2}
    s_a, b_a = c.call("POST", "/api/backfill/placements", idem_body)
    s_b, b_b = c.call("POST", "/api/backfill/placements", dict(idem_body))
    assert s_a == s_b == 201, (s_a, b_a, s_b, b_b)
    assert b_a["operation"]["op_id"] == b_b["operation"]["op_id"]
    print(f"✓ 幂等重试：两次返回同一作业 {b_a['operation']['op_id']}")

    # ---- 13. 库管核对各批次 可用 / 现场留存 / 报废 与守恒 ----
    bl = c.expect("库管批次台账", "GET", "/api/backfill/batches")
    print("\n批号                  用途   初始      可用      现场留存   报废      守恒")
    for bch in bl["batches"]:
        if bch["batch_id"] not in (ISO, FILL_RE, FILL_X):
            continue
        print(f"{bch['batch_id']:<22}{bch['purpose_cn']:<5}"
              f"{bch['initial_volume_mm3']:>9}{bch['available_volume_mm3']:>10}"
              f"{bch['on_site_volume_mm3']:>11}{bch['scrapped_volume_mm3']:>10}"
              f"  {'OK' if bch['conservation']['ok'] else 'BAD'}")
        assert bch["conservation"]["ok"]

    bals = {b["batch_id"]: b for b in bl["batches"]}
    # ISO：初始 1e6；铺左上 400000 + 跨条带 400*200*5=400000；
    # 左上 400000 揭开退回；幂等小铺 60*60*2=7200 仍在现场；下条带 400000 仍在。
    iso = bals[ISO]
    assert iso["on_site_volume_mm3"] == 400_000 + 7_200, iso
    assert iso["available_volume_mm3"] == \
        1_000_000 - 800_000 + 400_000 - 7_200, iso
    # FILL-RE：铺 120000；两次揭开共退回 40000+80000=120000 -> 全回可用
    fre = bals[FILL_RE]
    assert fre["available_volume_mm3"] == 1_000_000, fre
    assert fre["on_site_volume_mm3"] == 0
    # FILL-X：铺 280000，第一次揭开全部报废
    fx = bals[FILL_X]
    assert fx["scrapped_volume_mm3"] == 280_000
    assert fx["available_volume_mm3"] == 720_000
    assert fx["on_site_volume_mm3"] == 0

    # 库管还可按批号查逐笔台账变动
    detail = c.expect("批次逐笔台账", "GET", f"/api/backfill/batches/{FILL_X}")
    assert any(m["delta_scrapped_mm3"] == 280_000 for m in detail["movements"])

    print(f"\n{'=' * 76}\n✅ 回填走查全部断言通过。剖面 {P} 的现场层状记录、"
          f"作业单据与料库台账完全对得上。\n{'=' * 76}")


if __name__ == "__main__":
    main()
