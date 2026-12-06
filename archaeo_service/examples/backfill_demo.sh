#!/usr/bin/env bash
# -*- coding: utf-8 -*-
#
# 保护性回填（v1.3）curl 端到端走查脚本：铺填 -> 矩形层状查询 -> 揭开退库/报废
# -> 拒绝整笔回滚 -> 作业单据与料库台账核对。
#
# 用法：
#   终端 A：cd /workspace/archaeo_service
#           python3 server.py --db ./backfill_demo.db --host 127.0.0.1 --port 8765
#   终端 B：bash examples/backfill_demo.sh http://127.0.0.1:8765
#
# 所有写请求都带 req_id；脚本用随机后缀保证可对同一服务重复运行。
set -u

BASE="${1:-http://127.0.0.1:8765}"
PY=python3
SUF=$($PY -c 'import uuid;print(uuid.uuid4().hex[:8])')
rid() { $PY -c 'import uuid;print(uuid.uuid4().hex)'; }

api() {
  local method="$1" path="$2" body="${3:-}"
  printf '\n$ %s %s\n' "$method" "$path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "${BASE}${path}" \
      -H 'Content-Type: application/json; charset=utf-8' \
      -w '\n[HTTP %{http_code}]\n' --data "$body" \
      | $PY -c '
import sys, json
raw = sys.stdin.read()
head, _, tail = raw.rpartition("\n[HTTP ")
try:
    print(json.dumps(json.loads(head), ensure_ascii=False, indent=2))
except Exception:
    print(head)
print("[HTTP " + tail.rstrip())
'
  else
    curl -sS -X "$method" "${BASE}${path}" -H 'Accept: application/json' \
      -w '\n[HTTP %{http_code}]\n' | $PY -c '
import sys, json
raw = sys.stdin.read()
head, _, tail = raw.rpartition("\n[HTTP ")
try:
    print(json.dumps(json.loads(head), ensure_ascii=False, indent=2))
except Exception:
    print(head)
print("[HTTP " + tail.rstrip())
'
  fi
}

echo "########## 0. 健康检查（应显示 version 1.3.0） ##########"
api GET /health

P="BF-${SUF}"
ISO="ISO-${SUF}"
FRE="FRE-${SUF}"
FX="FX-${SUF}"

echo "########## 1. 剖面 $P（400x400）+ 同批次左右影像 + 两张相邻剥取回执 ##########"
api POST /api/profiles "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"bounds\":{\"x0\":0,\"y0\":0,\"x1\":400,\"y1\":400}}" >/dev/null
for iid in "L-${SUF}:L" "R-${SUF}:R"; do
  id="${iid%%:*}"; dir="${iid##*:}"
  api POST /api/images "{\"req_id\":\"$(rid)\",\"image_id\":\"$id\",\"profile_id\":\"$P\",
    \"batch\":\"EV-${SUF}\",\"direction\":\"$dir\",
    \"rect\":{\"x0\":0,\"y0\":0,\"x1\":400,\"y1\":400}}" >/dev/null
  api POST "/api/images/$id/verify" "{\"req_id\":\"$(rid)\"}" >/dev/null
done
curl -sS -X POST "${BASE}/api/extractions" -H 'Content-Type: application/json' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":400}}" -o /tmp/bf_demo_r1.json
curl -sS -X POST "${BASE}/api/extractions" -H 'Content-Type: application/json' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":200,\"y0\":0,\"x1\":400,\"y1\":400}}" -o /tmp/bf_demo_r2.json
R1=$($PY -c 'import json;print(json.load(open("/tmp/bf_demo_r1.json"))["receipt"]["receipt_id"])')
R2=$($PY -c 'import json;print(json.load(open("/tmp/bf_demo_r2.json"))["receipt"]["receipt_id"])')
echo "回执 R1=$R1 R2=$R2"

echo "########## 2. 库管登记三个批次（各 1,000,000 mm³） ##########"
api POST /api/backfill/batches "{\"req_id\":\"$(rid)\",\"batch_id\":\"$ISO\",
  \"purpose\":\"isolation\",\"initial_volume_mm3\":1000000,\"reusable\":true}"
api POST /api/backfill/batches "{\"req_id\":\"$(rid)\",\"batch_id\":\"$FRE\",
  \"purpose\":\"fill\",\"initial_volume_mm3\":1000000,\"reusable\":true}" >/dev/null
api POST /api/backfill/batches "{\"req_id\":\"$(rid)\",\"batch_id\":\"$FX\",
  \"purpose\":\"fill\",\"initial_volume_mm3\":1000000,\"reusable\":false}" >/dev/null

echo "########## 3. 铺隔离层 [0,0,200,200] 厚 10mm（扣 400000 mm³） ##########"
curl -sS -X POST "${BASE}/api/backfill/placements" -H 'Content-Type: application/json' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"batch_id\":\"$ISO\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"thickness_mm\":10}" \
  -o /tmp/bf_demo_place_iso.json
$PY -c 'import json;d=json.load(open("/tmp/bf_demo_place_iso.json"))["operation"];
print("op:",d["op_id"],"volume:",d["total_volume_mm3"],"receipts:",d["crossed_receipt_ids"])'
ISO_OP=$($PY -c 'import json;print(json.load(open("/tmp/bf_demo_place_iso.json"))["operation"]["op_id"])')

echo "########## 4. 两类整笔拒绝（422，无任何状态变动） ##########"
echo "--- 4a. 隔离料铺在已有层上 ---"
api POST /api/backfill/placements "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"batch_id\":\"$ISO\",
  \"rect\":{\"x0\":100,\"y0\":100,\"x1\":300,\"y1\":300},\"thickness_mm\":5}"
echo "--- 4b. 填料铺在无隔离裸面 [200,0,400,200] ---"
api POST /api/backfill/placements "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"batch_id\":\"$FRE\",
  \"rect\":{\"x0\":200,\"y0\":0,\"x1\":400,\"y1\":200},\"thickness_mm\":3}"

echo "########## 5. 隔离层上叠铺可复用填料 3mm + 报废填料 7mm ##########"
api POST /api/backfill/placements "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"batch_id\":\"$FRE\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"thickness_mm\":3}" >/dev/null
api POST /api/backfill/placements "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"batch_id\":\"$FX\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"thickness_mm\":7}" >/dev/null

echo "########## 6. 领班按矩形查询当前从内到外层厚与批次 ##########"
curl -sS "${BASE}/api/backfill/query?profile_id=$P&x0=0&y0=0&x1=200&y1=200" \
  | $PY -c '
import sys, json
q = json.load(sys.stdin)
for r in q["regions"]:
    if r["rect"] == {"x0":0,"y0":0,"x1":200,"y1":200}:
        print("rect", r["rect"], "total", r["total_thickness_mm"])
        for l in r["layers"]:
            print("  ", l["seq"], l["purpose_cn"], l["batch_id"], l["thickness_mm"], "mm reusable=", l["reusable"])
print("area conserved:", q["areas_mm2"]["area_conserved"])
'

echo "########## 7. 揭开至统一保留 12mm：揭 FILL-RE 1mm(退回40000) + FILL-X 7mm(报废280000) ##########"
api POST /api/backfill/uncovers "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"retain_thickness_mm\":12}"

echo "########## 8. 切薄隔离层（保留 5 < 隔离厚 10）-> 422 整笔拒绝 ##########"
api POST /api/backfill/uncovers "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"retain_thickness_mm\":5}"

echo "########## 9. 继续揭开到 10（揭净剩余填料）再到 0（取走隔离层） ##########"
api POST /api/backfill/uncovers "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"retain_thickness_mm\":10}" >/dev/null
api POST /api/backfill/uncovers "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":200},\"retain_thickness_mm\":0}" >/dev/null

echo "########## 10. 按作业编号查当时铺料单据 ##########"
curl -sS "${BASE}/api/backfill/operations/${ISO_OP}" | $PY -m json.tool | sed -n '1,30p'

echo "########## 11. 库管核对各批次 可用/现场留存/报废 + 守恒 ##########"
curl -sS "${BASE}/api/backfill/batches" | $PY -c '
import sys, json
d = json.load(sys.stdin)
for b in d["batches"]:
    if b["batch_id"] in ("'"$ISO"'","'"$FRE"'","'"$FX"'"):
        print(b["batch_id"], b["purpose_cn"], "init=", b["initial_volume_mm3"],
              "available=", b["available_volume_mm3"], "onsite=", b["on_site_volume_mm3"],
              "scrapped=", b["scrapped_volume_mm3"], "conservation_ok=", b["conservation"]["ok"])
print("totals:", d["totals"])
'

echo
echo "✅ curl 回填走查完成。可继续运行："
echo "   python3 examples/backfill_workflow.py --base-url $BASE"
