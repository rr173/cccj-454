#!/usr/bin/env bash
# -*- coding: utf-8 -*-
#
# 剖面年代编目（v1.2）curl 端到端走查脚本。
#
# 用法：
#   终端 A：cd /workspace/archaeo_service
#           python3 server.py --db ./dating_demo.db --host 127.0.0.1 --port 8765
#   终端 B：bash examples/dating_demo.sh http://127.0.0.1:8765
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

echo "########## 0. 健康检查（应显示 version 1.2.0） ##########"
api GET /health

P="DC-${SUF}"
echo "########## 1. 建剖面 $P（400x120，两张互不重叠 tile） ##########"
api POST /api/profiles "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"name\":\"curl 年代编目走查\",
  \"bounds\":{\"x0\":0,\"y0\":0,\"x1\":400,\"y1\":120}}"

echo "########## 2. 两张回执的左右影像（不同批次）并核验、剥取 ##########"
for tag in 1 2; do
  if [ "$tag" = 1 ]; then x0=0; x1=200; b=DB1; else x0=200; x1=400; b=DB2; fi
  for d in L R; do
    iid="D${d}${tag}-${SUF}"
    api POST /api/images "{\"req_id\":\"$(rid)\",\"image_id\":\"$iid\",\"profile_id\":\"$P\",
      \"batch\":\"$b\",\"direction\":\"$d\",\"rect\":{\"x0\":$x0,\"y0\":0,\"x1\":$x1,\"y1\":120}}" >/dev/null
    api POST "/api/images/$iid/verify" "{\"req_id\":\"$(rid)\"}" >/dev/null
  done
done
curl -sS -X POST "${BASE}/api/extractions" -H 'Content-Type: application/json; charset=utf-8' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":0,\"y0\":0,\"x1\":200,\"y1\":120}}" -o /tmp/dating_demo_r1.json
curl -sS -X POST "${BASE}/api/extractions" -H 'Content-Type: application/json; charset=utf-8' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"rect\":{\"x0\":200,\"y0\":0,\"x1\":400,\"y1\":120}}" -o /tmp/dating_demo_r2.json
R1=$($PY -c 'import json;print(json.load(open("/tmp/dating_demo_r1.json"))["receipt"]["receipt_id"])')
R2=$($PY -c 'import json;print(json.load(open("/tmp/dating_demo_r2.json"))["receipt"]["receipt_id"])')
echo "R1=$R1  R2=$R2"

echo "########## 3. 两回执各入库 10mg，混合为 MC=4（交接）/ MD=16（留存） ##########"
api POST /api/sample-intakes "{\"req_id\":\"$(rid)\",\"receipt_id\":\"$R1\",\"box_id\":\"IA-${SUF}\",
  \"net_weight_mg\":10,\"min_reserve_mg\":0}" >/dev/null
api POST /api/sample-intakes "{\"req_id\":\"$(rid)\",\"receipt_id\":\"$R2\",\"box_id\":\"IB-${SUF}\",
  \"net_weight_mg\":10,\"min_reserve_mg\":0}" >/dev/null
api POST /api/sample-operations "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"inputs\":[\"IA-${SUF}\",\"IB-${SUF}\"],
  \"outputs\":[{\"box_id\":\"MC-${SUF}\",\"weight_mg\":4},{\"box_id\":\"MD-${SUF}\",\"weight_mg\":16}]}" >/dev/null
curl -sS -X POST "${BASE}/api/test-orders" -H 'Content-Type: application/json; charset=utf-8' \
  --data "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",\"box_ids\":[\"MC-${SUF}\"]}" \
  -o /tmp/dating_demo_order.json
OID=$($PY -c 'import json;print(json.load(open("/tmp/dating_demo_order.json"))["order"]["order_id"])')
api POST "/api/test-orders/$OID/handover" "{\"req_id\":\"$(rid)\"}" >/dev/null
echo "MC-${SUF} 已随检测单 $OID 确认交接"

echo "########## 4. 实验室在交接盒 MC 上登记取样 4mg 与测量区间 [1900,1910] ##########"
api POST /api/date-samples "{\"req_id\":\"$(rid)\",\"sample_id\":\"SMP-${SUF}\",
  \"box_id\":\"MC-${SUF}\",\"used_mg\":4,\"year_intervals\":[[1900,1910]],
  \"note\":\"混装盒同源定年，来源回执未知\"}"

echo "########## 5. 档案员签发目录：研究范围 + R2 更窄界限 + R1 严格早于 R2 ##########"
curl -sS -X POST "${BASE}/api/date-catalogs" -H 'Content-Type: application/json; charset=utf-8' \
  --data "{\"req_id\":\"$(rid)\",\"catalog_id\":\"CAT-${SUF}\",
  \"profile_id\":\"$P\",\"study_year_range\":[1800,2026],
  \"receipt_limits\":[{\"receipt_id\":\"$R2\",\"year_range\":[1850,1950]}],
  \"ordering\":[{\"earlier_receipt_id\":\"$R1\",\"later_receipt_id\":\"$R2\"}]}" \
  -o /tmp/dating_demo_catalog.json
$PY -m json.tool /tmp/dating_demo_catalog.json | sed -n '1,40p'
echo
echo "--- 每张回执的可能年份区间 ---"
$PY -c '
import json
doc=json.load(open("/tmp/dating_demo_catalog.json"))["catalog"]
for py in doc["possible_years"]:
    print(py["receipt_id"], py["year_intervals"])
print("witness binding:", doc["complete_interpretation_witness"]["binding"])
'

echo "########## 6. 原样查询已签发目录 ##########"
curl -sS "${BASE}/api/date-catalogs/CAT-${SUF}" -H 'Accept: application/json' \
  | $PY -c 'import sys,json; d=json.load(sys.stdin)["catalog"]; print("catalog ok:", d["catalog_id"], d["summary"])'

echo "########## 7. 冲突签发（研究范围与测量不相交）-> 422 ##########"
api POST /api/date-catalogs "{\"req_id\":\"$(rid)\",\"profile_id\":\"$P\",
  \"study_year_range\":[2000,2030]}"

echo "########## 8. 更正测量后旧目录仍原样保留 ##########"
api POST "/api/date-samples/SMP-${SUF}/date-result" \
  "{\"req_id\":\"$(rid)\",\"year_intervals\":[[1980,2010]]}" >/dev/null
curl -sS "${BASE}/api/date-catalogs/CAT-${SUF}" -H 'Accept: application/json' \
  | $PY -c '
import sys,json
doc=json.load(sys.stdin)["catalog"]
print("旧目录采用版本:", doc["adopted_samplings"][0]["version"],
      doc["adopted_samplings"][0]["year_intervals"])
'

echo
echo "✅ curl 走查完成。"
