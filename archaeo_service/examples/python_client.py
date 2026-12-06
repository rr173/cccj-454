#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
archaeo_service 的标准库 Python 调用示例（无需第三方依赖）。

用法：
    1) 先启动服务：
         python3 server.py --db ./demo.db --host 127.0.0.1 --port 8765
    2) 另开终端运行本示例：
         python3 examples/python_client.py --base-url http://127.0.0.1:8765

示例完整走一遍：建剖面 -> 登记影像 -> 核验 -> 查询缺证/已取 ->
剥取（含同号重试、同号不同内容拒绝）-> 判废 -> 复查已取区域缺证 -> 追查回执。
"""

import argparse
import json
import sys
import uuid
import urllib.error
import urllib.request


class ArchaeoClient:
    def __init__(self, base_url: str, timeout: int = 20):
        self.base = base_url.rstrip("/")
        self.timeout = timeout

    def request(self, method: str, path: str, body=None, req_id: str = None):
        """发起一次 HTTP 调用；写请求自动携带/复用 req_id。返回 (status, payload)。"""
        if body is not None and isinstance(body, dict):
            body = dict(body)
            if req_id is not None:
                body["req_id"] = req_id
            else:
                body.setdefault("req_id", uuid.uuid4().hex)
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers = {"Content-Type": "application/json; charset=utf-8",
                       "Accept": "application/json"}
        else:
            data = None
            headers = {"Accept": "application/json"}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8")
            try:
                return e.code, json.loads(raw)
            except json.JSONDecodeError:
                return e.code, {"raw": raw}

    # 语义化快捷方法
    def health(self):
        return self.request("GET", "/health")

    def create_profile(self, pid, bounds, req_id=None, name=None):
        body = {"profile_id": pid, "bounds": bounds}
        if name:
            body["name"] = name
        return self.request("POST", "/api/profiles", body, req_id=req_id)

    def register_image(self, image_id, profile_id, batch, direction, rect, req_id=None):
        return self.request("POST", "/api/images", {
            "image_id": image_id, "profile_id": profile_id,
            "batch": batch, "direction": direction, "rect": rect,
        }, req_id=req_id)

    def verify(self, image_id, req_id=None):
        return self.request("POST", f"/api/images/{image_id}/verify", {}, req_id=req_id)

    def condemn(self, image_id, reason=None, req_id=None):
        body = {}
        if reason:
            body["reason"] = reason
        return self.request("POST", f"/api/images/{image_id}/condemn", body, req_id=req_id)

    def query(self, profile_id, rect=None):
        if rect is None:
            path = f"/api/profiles/{profile_id}/query"
        else:
            path = (f"/api/profiles/{profile_id}/query?x0={rect['x0']}&y0={rect['y0']}"
                   f"&x1={rect['x1']}&y1={rect['y1']}")
        return self.request("GET", path)

    def extract(self, profile_id, rect, note=None, req_id=None):
        body = {"profile_id": profile_id, "rect": rect}
        if note:
            body["note"] = note
        return self.request("POST", "/api/extractions", body, req_id=req_id)

    def receipt(self, receipt_id):
        return self.request("GET", f"/api/receipts/{receipt_id}")


def show(title, status, payload):
    print(f"\n{'=' * 72}\n■ {title}  [HTTP {status}]\n{'=' * 72}")
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def expect(status, expected, title):
    if status != expected:
        print(f"\n✗ {title}: 期望 HTTP {expected}，实际 {status}", file=sys.stderr)
        sys.exit(1)


def run_demo(base_url: str) -> int:
    c = ArchaeoClient(base_url)

    st, h = c.health()
    expect(st, 200, "health")
    show("0. 健康检查", st, h)

    # 固定剖面边界：4000mm × 4000mm
    P = "DEMO-P1"
    profile_bounds = {"x0": 0, "y0": 0, "x1": 4000, "y1": 4000}
    st, p = c.create_profile(P, profile_bounds, name="示例剖面 T01")
    expect(st, 201, "create profile")
    show("1. 登记剖面固定矩形边界", st, p)

    # 批次 B2026-01：左/右影像都覆盖 [0,0,2000,2000]
    # 批次 B2026-02 只有左视覆盖对角块；B2026-03 只有右视覆盖同一块
    # —— 后两者跨批次，不能拼成证据对。
    images = [
        ("IMG-L-01", "B2026-01", "L", {"x0": 0, "y0": 0, "x1": 2000, "y1": 2000}),
        ("IMG-R-01", "B2026-01", "R", {"x0": 0, "y0": 0, "x1": 2000, "y1": 2000}),
        ("IMG-L-02", "B2026-02", "L", {"x0": 2000, "y0": 2000, "x1": 4000, "y1": 4000}),
        ("IMG-R-03", "B2026-03", "R", {"x0": 2000, "y0": 2000, "x1": 4000, "y1": 4000}),
    ]
    for iid, batch, direction, r in images:
        st, b = c.register_image(iid, P, batch, direction, r)
        expect(st, 201, f"register {iid}")
        show(f"2. 登记影像 {iid}（批次 {batch}，{direction} 视）", st, b)

    # 未核验前查询：全部缺证
    st, q = c.query(P)
    show("3a. 核验前查询：没有任何有效证据", st, q)
    assert q["areas_mm2"]["unextracted_missing_mm2"] == 16_000_000

    # 档案员核验全部已登记影像（核验后才成为证据）
    for iid, *_ in images:
        st, b = c.verify(iid)
        expect(st, 200, f"verify {iid}")
        print(f"  核验 {iid}: {b['image']['status']} (changed={b['changed']})")

    st, q = c.query(P)
    show("3b. 核验后查询：仅 B2026-01 配对块 [0,0,2000,2000] 可剥", st, q)
    assert q["areas_mm2"]["unextracted_ready_mm2"] == 4_000_000
    assert q["areas_mm2"]["unextracted_missing_mm2"] == 12_000_000

    # 领班核对后登记实际剥取范围（整块落在证据区内）
    extraction_rect = {"x0": 200, "y0": 200, "x1": 1800, "y1": 1800}
    extract_req = uuid.uuid4().hex
    st, r1 = c.extract(P, extraction_rect, note="第一层清表", req_id=extract_req)
    expect(st, 201, "extract")
    show("4. 登记实际剥取（回执保存各处影像组合）", st, r1)
    receipt_id = r1["receipt"]["receipt_id"]

    # 网络重试：同一请求编号 + 同一内容 -> 原回执（同一 receipt_id）
    st, r2 = c.extract(P, extraction_rect, note="第一层清表", req_id=extract_req)
    expect(st, 201, "extract retry")
    assert r2["receipt"]["receipt_id"] == receipt_id
    print(f"\n  幂等重试成功：仍为 {receipt_id}")

    # 同号不同内容 -> 409 拒绝
    st, conflict = c.extract(P, {"x0": 0, "y0": 0, "x1": 100, "y1": 100},
                             note="不同内容", req_id=extract_req)
    expect(st, 409, "req-id conflict")
    show("5. 同请求编号不同内容被拒绝", st, conflict)

    # 与已取范围重叠的剥取整笔拒绝
    st, overlap = c.extract(P, {"x0": 1700, "y0": 1700, "x1": 2100, "y1": 2100})
    expect(st, 409, "overlap")
    show("6. 与已取范围重叠 -> 整笔拒绝", st, overlap)

    # 档案员判废回执引用的右视影像 IMG-R-01
    st, cd = c.condemn("IMG-R-01", reason="存档影像模糊，判废")
    expect(st, 200, "condemn")
    show("7. 判废 IMG-R-01（立即生效，原记录保留）", st, cd)

    st, q2 = c.query(P)
    show("8. 判废后查询：已取块当前整体缺证（无法用存档复原）", st, q2)
    ext = q2["extracted"][0]
    print(f"\n  回执 {ext['receipt_id']} 当前证据状态: {ext['current_evidence_status']}")
    print(f"  当前缺证子区: {json.dumps(ext['currently_missing_evidence'], ensure_ascii=False)}")
    assert ext["current_evidence_status"] == "none"

    st, detail = c.receipt(receipt_id)
    show("9. 档案员追查原回执：当时凭 B2026-01 的 IMG-L-01 + IMG-R-01 剥取", st, detail)
    p = detail["receipt"]["pieces"][0]
    assert (p["batch"], p["left_image_id"], p["right_image_id"]) == \
           ("B2026-01", "IMG-L-01", "IMG-R-01")
    assert p["cited_right_status"] == "condemned"

    print("\n✅ 示例流程全部符合预期。")
    print("   提示：可再启动一个新进程指向同一 --db，验证重启后查询与回执仍在。")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="archaeo_service 调用示例")
    ap.add_argument("--base-url", default="http://127.0.0.1:8765")
    args = ap.parse_args(argv)
    try:
        return run_demo(args.base_url)
    except urllib.error.URLError as e:
        print(f"无法连接服务 {args.base_url}: {e}\n请先启动: python3 server.py --port 8765",
              file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
