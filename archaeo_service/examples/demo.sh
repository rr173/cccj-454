#!/usr/bin/env bash
# -*- coding: utf-8 -*-
#
# archaeo_service 的 curl 调用示例（端到端走查）。
#
# 用法：
#   终端 A：python3 server.py --db ./demo.db --host 127.0.0.1 --port 8765
#   终端 B：bash examples/demo.sh http://127.0.0.1:8765
#
# 所有写请求都带 req_id（请求编号）；重试时复用同一个 req_id 与同一份 body。
set -u

BASE="${1:-http://127.0.0.1:8765}"
PY=python3

rid() { $PY -c 'import uuid,sys; print(uuid.uuid4().hex)'; }

# api <METHOD> <PATH> [JSON_BODY]  —— 打印 HTTP 状态行 + 美化后的 JSON
api() {
  local method="$1" path="$2" body="${3:-}"
  printf '\n$ %s %s\n' "$method" "$path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "${BASE}${path}" \
      -H 'Content-Type: application/json; charset=utf-8' \
      -w '\n[HTTP %{http_code}]\n' \
      --data "$body" | $PY -c '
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
    curl -sS -X "$method" "${BASE}${path}" \
      -H 'Accept: application/json' \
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

echo "########## 0. 健康检查 ##########"
api GET /health

echo "########## 1. 登记剖面固定矩形边界（半开整数毫米） ##########"
api POST /api/profiles "{\"req_id\": \"$(rid)\", \"profile_id\": \"P1\", \
  \"name\": \"示例剖面\", \"bounds\": {\"x0\": 0, \"y0\": 0, \"x1\": 4000, \"y1\": 4000}}"

echo "########## 2. 登记影像（只登记覆盖信息，不处理图片） ##########"
# 批次 B1：左右视各一张，共同覆盖 [0,0,2000,2000]
api POST /api/images "{\"req_id\": \"$(rid)\", \"image_id\": \"IMG-L-01\", \
  \"profile_id\": \"P1\", \"batch\": \"B2026-01\", \"direction\": \"L\", \
  \"rect\": {\"x0\": 0, \"y0\": 0, \"x1\": 2000, \"y1\": 2000}}"
api POST /api/images "{\"req_id\": \"$(rid)\", \"image_id\": \"IMG-R-01\", \
  \"profile_id\": \"P1\", \"batch\": \"B2026-01\", \"direction\": \"R\", \
  \"rect\": {\"x0\": 0, \"y0\": 0, \"x1\": 2000, \"y1\": 2000}}"
# 两个批次各缺一侧，且覆盖同一块对角区域 -> 不能拼成一对
api POST /api/images "{\"req_id\": \"$(rid)\", \"image_id\": \"IMG-L-02\", \
  \"profile_id\": \"P1\", \"batch\": \"B2026-02\", \"direction\": \"L\", \
  \"rect\": {\"x0\": 2000, \"y0\": 2000, \"x1\": 4000, \"y1\": 4000}}"
api POST /api/images "{\"req_id\": \"$(rid)\", \"image_id\": \"IMG-R-03\", \
  \"profile_id\": \"P1\", \"batch\": \"B2026-03\", \"direction\": \"R\", \
  \"rect\": {\"x0\": 2000, \"y0\": 2000, \"x1\": 4000, \"y1\": 4000}}"

echo "########## 3. 核验前查询：全部缺证 ##########"
api GET "/api/profiles/P1/query"

echo "########## 4. 档案员核验影像（核验后才可作为证据；剥取后也可补核验） ##########"
api POST /api/images/IMG-L-01/verify "{\"req_id\": \"$(rid)\"}"
api POST /api/images/IMG-R-01/verify "{\"req_id\": \"$(rid)\"}"
api POST /api/images/IMG-L-02/verify "{\"req_id\": \"$(rid)\"}"
api POST /api/images/IMG-R-03/verify "{\"req_id\": \"$(rid)\"}"

echo "########## 5. 核验后查询：列出可剥(ready)与缺证(missing_evidence)区域 ##########"
api GET "/api/profiles/P1/query"

echo "########## 6. 领班核对后登记实际剥取范围（整块有证、在剖面内、不与已取重叠） ##########"
EXTRACT_REQ="$(rid)"
EXTRACT_BODY="{\"req_id\": \"${EXTRACT_REQ}\", \"profile_id\": \"P1\", \
  \"note\": \"第一层\", \"rect\": {\"x0\": 200, \"y0\": 200, \"x1\": 1800, \"y1\": 1800}}"
api POST /api/extractions "$EXTRACT_BODY"
echo ">>> 用同一请求编号重试（应返回同一张回执）:"
api POST /api/extractions "$EXTRACT_BODY"
echo ">>> 同一请求编号换内容（应 409 拒绝）:"
api POST /api/extractions "{\"req_id\": \"${EXTRACT_REQ}\", \"profile_id\": \"P1\", \
  \"rect\": {\"x0\": 0, \"y0\": 0, \"x1\": 100, \"y1\": 100}}"

echo "########## 7. 判废单幅影像（立即生效，原记录保留） ##########"
api POST /api/images/IMG-R-01/condemn "{\"req_id\": \"$(rid)\", \"reason\": \"影像模糊\"}"

echo "########## 8. 判废后查询：标明已取区域中当前缺证的部分 ##########"
api GET "/api/profiles/P1/query"

echo "########## 9. 档案员追查原回执保存的影像组合 ##########"
# 回执号可从第 6 步响应中取，这里列出全部回执后再查第一张详情
api GET "/api/receipts?profile_id=P1"
RID="$(curl -sS "${BASE}/api/receipts?profile_id=P1" | $PY -c 'import sys,json;print(json.load(sys.stdin)["receipts"][0]["receipt_id"])')"
echo ">>> 查询回执 ${RID} 详情"
api GET "/api/receipts/${RID}"

printf '\n########## 完成 ##########\n'
