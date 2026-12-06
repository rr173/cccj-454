# 考古剖面剥取证据服务（Python + SQLite，零第三方依赖）

考古工地现场服务：领班先核对某范围**能否剥取**（是否处处有同一测绘批次的
有效左视 + 右视影像覆盖），再登记**实际取走的范围**并拿到保存了影像组合的
回执；档案员可以核验/判废影像、追查每笔剥取当时的依据；影像后来被判废时，
查询会标明哪些**已取区域当前已无有效证据**（无法用存档复原）。

- 运行时只依赖 Python 3.8+ 标准库与 SQLite（`sqlite3`），无需 pip 安装。
- HTTP 服务默认只绑定 `127.0.0.1`（本机调用）。
- 所有矩形为**整数毫米、半开区间** `[x0,x1) × [y0,y1)`；边缘/角点接触不算面积重叠。
- 坐标压缩 + 板层分解做几何判定，**不按毫米逐格建表、不逐毫米扫描**，坐标可跨很大现场。

## 目录结构

```
archaeo_service/
├── server.py              # 服务本体：几何内核 + SQLite 持久化 + HTTP API（单文件）
├── test_service.py        # 自动化测试（unittest，29 个用例；也可被 pytest 收集）
├── run.sh                 # 便捷启动脚本
├── README.md              # 本文档
└── examples/
    ├── python_client.py   # Python 调用示例（含幂等重试演示，可直接运行）
    └── demo.sh            # curl 端到端走查脚本
```

## 快速开始

```bash
cd /workspace/archaeo_service

# 启动服务（数据库文件自动创建；默认 127.0.0.1:8765）
python3 server.py --db ./archaeo_service.db --host 127.0.0.1 --port 8765

# 或用便捷脚本（可用环境变量 ARCHAEO_DB / ARCHAEO_HOST / ARCHAEO_PORT 覆盖）
./run.sh
```

健康检查：

```bash
curl -s http://127.0.0.1:8765/health
# {"status":"ok","service":"archaeo-site-evidence","version":"1.0.0", ...}
```

跑调用示例（先启动服务，再另开终端）：

```bash
python3 examples/python_client.py --base-url http://127.0.0.1:8765
# 或
bash examples/demo.sh http://127.0.0.1:8765
```

运行自动化测试（会在临时目录中拉起真实 HTTP 服务；重启用例还会启动子进程）：

```bash
python3 -m unittest test_service -v
# 或
python3 test_service.py
# 若环境装有 pytest，也可：pytest -q
```

## 业务规则与实现对照

| 需求 | 实现位置 / 行为 |
|---|---|
| 剖面固定矩形边界 | `profiles` 表存 `x0,y0,x1,y1`；影像/剥取/查询矩形都必须整块位于边界内 |
| 整数毫米半开矩形 | 所有坐标 JSON 整数（拒绝浮点/布尔）；重叠用严格不等式 `max(lo)<min(hi)` |
| 影像唯一编号、测绘批次、左/右方向 | `images` 表主键 `image_id`；`direction` 规范化为 `L`/`R`（接受 `left/right/左视/右视`） |
| 只登记影像与覆盖，不处理图片 | 服务不接收/存储任何图片字节 |
| 登记时覆盖区域必须仍未剥取 | `POST /api/images` 事务内与全部已取矩形做正面积交检查，相交即 `409 image_coverage_overlaps_extraction` |
| 核验后才可作为证据 | 证据只计 `status='verified'`；`registered`（未核验）与 `condemned`（判废）不计 |
| 判废单幅、立即生效、原记录保留 | `POST /api/images/<id>/condemn` 置 `condemned` 并记时间/原因；行永不删除，状态不可回退（判废后核验返回 409） |
| 已登记影像可在剥取后补核验 | `verify` 不做任何几何检查；剥取后核验照样生效，用于补足**未取区域**缺证 |
| 大坐标不能逐格建表/扫描 | `analyze_scope()` 收集相关矩形边做坐标压缩，在 O(边数) 个板层单元上判定；测试含 10⁷ mm 尺度用例 |
| 每处需同批次一张有效左 + 一张有效右同时覆盖 | `choose_combo()` 按批次分组求 `L∩R`；两批次各缺一侧不会拼成一对（有专门测试） |
| 不同位置可依靠不同影像/批次 | 每个原子单元独立选对；回执按同组合合并分片，不同分片可属不同批次/影像 |
| 查询列出缺证与已取区域；边缘接触不算重叠 | `GET .../query` 返回完整 `regions` 分区 + `unextracted.ready/missing_evidence` + 每个回执的 `currently_missing_evidence` + 面积对账 |
| 一次剥取整块在剖面内、满足证据、不与已取重叠，否则整笔拒绝 | `POST /api/extractions` 在单事务内依次校验；任一失败抛错回滚，不写任何剥取数据；422 带缺证子区，409 带冲突回执与交区 |
| 回执保存各处影像组合，完整证明剥取范围 | `extractions` + `extraction_pieces`（分片矩形 + `batch/left_image_id/right_image_id`）；分片并集恰为剥取矩形（测试校验面积守恒） |
| 多组合合法时服务决定 | 确定性规则：批次号字典序最小 → 该批次内左右影像号字典序最小；回执记录 `selection_rule` |
| 判废后未取部分按现证据重判 | 查询/剥取每次都从当前 `verified` 影像实时计算 |
| 已取范围与原回执保留，查询标明其中当前缺证区域 | 查询 `regions` 中 `extracted_missing` 状态；`extracted[].currently_missing_evidence`；回执详情 `current_assessment` 与逐片 `piece_currently_covered` |
| 原引影像失效但另有有效组合覆盖 → 仍有证据 | 回执详情按**当前**全部有效组合重算覆盖；原分片 `cited_combo_still_valid=false` 但 `piece_currently_covered=true` 是允许且被测试覆盖的状态 |
| 事后核验补足缺证但不替换原回执组合 | 回执分片只在剥取事务中写入，之后永不更新；测试断言补核验后回执组合不变 |
| 并发判废/核验/剥取等价于某顺序完整受理 | 每个写事务 `BEGIN IMMEDIATE`（SQLite 写锁串行化），校验与落库同一事务；`busy_timeout=30s`；并发测试含 25 笔互不相交剥取、12 笔同块竞争、混合判废/核验压测 |
| 请求编号重试：同号同内容返回原回执，同号不同内容拒绝 | `write_requests` 表存 req_id、方法/路径/规范化内容 SHA-256、首次状态码与响应体；重放原样返回（含 4xx 拒绝结果），哈希不符 `409 request_id_content_mismatch` |
| 重启后仍可核对 | 全部状态在 SQLite/WAL 文件；重启测试以真实子进程杀进程再重启，核对查询、缺证标记、回执组合 |

## API 参考

所有请求/响应均为 JSON（`Content-Type: application/json; charset=utf-8`）。
坐标对象统一为 `{"x0":int,"y0":int,"x1":int,"y1":int}`，半开、整数毫米、
满足 `x0<x1 && y0<y1`，绝对值 ≤ 10¹²。

### 写请求与请求编号

所有 `POST` 写接口必须带请求编号：请求体 `"req_id": "<任意唯一字符串>"`，
或请求头 `X-Request-Id` / `Idempotency-Key`。建议客户端用 UUID；**重试时
复用同一个 `req_id` 和完全相同的请求内容**（URL、方法、JSON 语义内容）。

- 同 `req_id` + 同内容 → 返回首次受理时的**状态码与响应体**（原回执）。
- 同 `req_id` + 不同内容 → `409 request_id_content_mismatch`。
- 业务拒绝（如证据不足、重叠）的结果同样按 req_id 持久化并重放。

错误响应统一为：

```json
{"error": {"code": "insufficient_evidence", "message": "...", "details": { ... }}}
```

常见状态码：`400` 参数/JSON 错误；`404` 资源不存在；`405` 方法不允许；
`409` 冲突（幂等内容冲突、ID 已存在、影像已判废、覆盖/剥取重叠）；
`422` 剥取证据不足；`413` 请求体过大；`500` 服务内部错误。

### 端点一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查（含一次 DB `SELECT 1`） |
| GET | `/` | 服务信息与端点清单 |
| POST | `/api/profiles` | 登记剖面固定边界 |
| GET | `/api/profiles` | 列出剖面 |
| GET | `/api/profiles/<profile_id>` | 剖面详情 |
| POST | `/api/images` | 登记影像及覆盖矩形（登记时覆盖区必须未剥取） |
| GET | `/api/images?profile_id=<id>&status=registered\|verified\|condemned` | 影像列表 |
| GET | `/api/images/<image_id>` | 单幅影像（含状态/时间/判废原因，记录永久保留） |
| POST | `/api/images/<image_id>/verify` | 档案员核验（`registered → verified`；已核验幂等；判废影像 409） |
| POST | `/api/images/<image_id>/condemn` | 判废（`registered/verified → condemned`，立即生效） |
| GET | `/api/profiles/<profile_id>/images` | 某剖面的影像列表（可加 `?status=`） |
| GET | `/api/profiles/<profile_id>/query?x0=&y0=&x1=&y1=` | 查询范围分析；坐标缺省=整个剖面 |
| POST | `/api/extractions` | 登记一次实际剥取（整笔校验，成功返回带组合分片的回执） |
| GET | `/api/receipts?profile_id=<id>` | 回执列表 |
| GET | `/api/receipts/<receipt_id>` | 回执详情：原始组合分片 + 当前证据重估 + 逐片影像状态 |

### 典型调用序列（curl）

```bash
BASE=http://127.0.0.1:8765

# 1) 剖面边界
curl -s $BASE/api/profiles -H 'Content-Type: application/json' -d '{
  "req_id": "req-profile-1", "profile_id": "P1",
  "bounds": {"x0": 0, "y0": 0, "x1": 4000, "y1": 4000}}'

# 2) 同一批次 B1 的左、右影像，覆盖 [0,0,2000,2000]
curl -s $BASE/api/images -H 'Content-Type: application/json' -d '{
  "req_id": "req-img-l1", "image_id": "IMG-L-1", "profile_id": "P1",
  "batch": "B2026-01", "direction": "L",
  "rect": {"x0": 0, "y0": 0, "x1": 2000, "y1": 2000}}'
curl -s $BASE/api/images -H 'Content-Type: application/json' -d '{
  "req_id": "req-img-r1", "image_id": "IMG-R-1", "profile_id": "P1",
  "batch": "B2026-01", "direction": "R",
  "rect": {"x0": 0, "y0": 0, "x1": 2000, "y1": 2000}}'

# 3) 档案员核验
curl -s -X POST $BASE/api/images/IMG-L-1/verify -H 'Content-Type: application/json' -d '{"req_id":"req-verify-l1"}'
curl -s -X POST $BASE/api/images/IMG-R-1/verify -H 'Content-Type: application/json' -d '{"req_id":"req-verify-r1"}'

# 4) 领班查询：列出 ready / missing_evidence / extracted 分区
curl -s "$BASE/api/profiles/P1/query" | python3 -m json.tool

# 5) 登记剥取（req_id 重试时必须原样复用整个 body）
curl -s -X POST $BASE/api/extractions -H 'Content-Type: application/json' -d '{
  "req_id": "req-extract-1", "profile_id": "P1", "note": "第一层",
  "rect": {"x0": 200, "y0": 200, "x1": 1800, "y1": 1800}}'

# 6) 事后判废右视影像
curl -s -X POST $BASE/api/images/IMG-R-1/condemn -H 'Content-Type: application/json' \
  -d '{"req_id":"req-condemn-r1","reason":"影像模糊"}'

# 7) 再查询：已取块出现在 extracted[].currently_missing_evidence / regions=extracted_missing
curl -s "$BASE/api/profiles/P1/query" | python3 -m json.tool

# 8) 档案员追查原始依据
curl -s "$BASE/api/receipts/<receipt_id>" | python3 -m json.tool
```

### 查询响应要点

`GET /api/profiles/P1/query` 返回：

- `range`：实际分析的查询矩形（缺省为剖面边界）；`half_open: true`。
- `regions`：查询范围的**完整矩形分区**，每个矩形带 `state`：
  - `ready`：未取且当前有同批次有效左右对（现在可以剥）；
  - `missing_evidence`：未取且当前缺证；
  - `extracted_evidenced`：已取且当前仍有有效组合覆盖；
  - `extracted_missing`：已取但当前已无有效组合（存档可能无法复原）；
    已取分区另带 `receipt_id`。所有 `regions` 面积之和严格等于 `range` 面积。
- `extracted[]`：与查询范围相交的每张回执，含完整登记矩形、
  `current_evidence_status`（`full/partial/none`）、
  `currently_missing_evidence`（查询区内的当前缺证子矩形）、
  `saved_combinations`（回执保存的原始影像组合分片）。
- `unextracted.ready` / `unextracted.missing_evidence`：未取区域的合并矩形列表；
  顶层 `missing_evidence` 是后者的便捷别名。
- `areas_mm2`：各分类面积（整数 mm²），可直接对账。

剥取失败时：

- `422 insufficient_evidence`：`details.missing_evidence` 给出范围内缺证的合并矩形；
  不会产生回执。
- `409 extraction_overlap`：`details.overlaps[]` 给出冲突回执、对方矩形与正面积交区。
- `400 rect_outside_profile`：整块越界。

成功回执示例（`pieces` 即「各处采用的影像组合」，分片并集 = 剥取范围）：

```json
{
  "receipt": {
    "receipt_id": "RCP-4899ccf86a9a4f379ce0a609d4e475d7",
    "profile_id": "P1",
    "rect": {"x0": 200, "y0": 200, "x1": 1800, "y1": 1800},
    "created_at": "2026-12-06T01:46:32Z",
    "selection_rule": "多种合法组合时，服务按批次号字典序、影像编号字典序确定性选定",
    "pieces": [{
      "seq": 1,
      "rect": {"x0": 200, "y0": 200, "x1": 1800, "y1": 1800},
      "batch": "B2026-01",
      "left_image_id": "IMG-L-01",
      "right_image_id": "IMG-R-01"
    }]
  }
}
```

## 数据模型（SQLite）

- `profiles(profile_id PK, name, x0,y0,x1,y1, created_at)` —— 固定剖面边界。
- `images(image_id PK, profile_id FK, batch, direction CHECK L/R,
  x0,y0,x1,y1, status CHECK registered/verified/condemned,
  created_at, verified_at, condemned_at, condemn_reason)`。
- `extractions(receipt_id PK, profile_id FK, x0,y0,x1,y1, note, created_at)` —— 一笔实际剥取一个整块矩形。
- `extraction_pieces(piece_id PK AUTOINCREMENT, receipt_id FK, seq,
  x0,y0,x1,y1, batch, left_image_id, right_image_id, UNIQUE(receipt_id,seq))`
  —— 回执保存的组合分片，历史依据，只插入不更新。
- `write_requests(req_id PK, method, path, content_hash, status_code,
  response_json, created_at)` —— 幂等记录。

数据库启用 WAL、`foreign_keys=ON`、`busy_timeout=30s`。服务重启后数据与
WAL 自动恢复；备份时直接复制 `.db`（或先 `sqlite3 ... ".backup"`）即可，
建议停服或使用 SQLite 在线备份。

## 并发与一致性

- HTTP 层为 `ThreadingHTTPServer`，每请求独立 SQLite 连接。
- 每个写请求在单个 `BEGIN IMMEDIATE` 事务内完成：幂等检查 → 业务校验
  （重叠/证据）→ 领域写入 → 幂等记录 → `COMMIT`。
- `BEGIN IMMEDIATE` 立即取得 SQLite 写锁，因此并发的登记/核验/判废/剥取
  被完全串行化：每个写事务看到的都是此前已提交的全部状态，其结果等价于
  按某个总顺序完整受理。校验与落库之间不存在窗口（不会出现「校验时无重叠、
  插入时却冲突」的丢更新）。
- 读请求使用短连接自动提交；WAL 下读不阻塞写、写不阻塞读已提交快照。
- 测试 `TestConcurrency` 覆盖：25 笔互不相交剥取并发全部成功且矩形两两不重叠、
  12 个同块竞争恰有 1 笔成功、同 req_id 5 并发只产生一个回执、
  判废/核验/剥取混合压测后无 5xx 且数据库内无重叠、分片面积守恒。

## 几何算法说明（为什么不会逐毫米扫描）

对分析范围 `Q`，收集 `Q` 与所有相关矩形（当前有效影像、已有剥取）的
x/y 边并夹紧到 `Q`，排序去重得到压缩坐标网格。相邻 x 边构成 x 板层、
相邻 y 边构成 y 板层；每个原子单元内「哪些矩形覆盖它」恒定，因此只需对
`O(n)` 条边产生的 `O(n²)` 个单元做一次集合判定：

1. 单元内覆盖的有效影像按 `batch` 分组，某批次同时存在 L 与 R 即有证据，
   并按确定性规则选定组合；
2. 单元是否落入某张已取回执由板层包含关系直接得到（已取矩形互不正面积重叠）；
3. 同标签相邻单元用行游程 + 纵向合并成尽量大的输出矩形。

半开语义下，共享边的两个矩形不会同时覆盖任何正面积单元，重叠判定一律使用
严格不等式，天然满足「边缘接触不算面积重叠」。

复杂度约为 `O(n² · m)`（n=边数，m=影像数，可用板层预筛进一步降低），
与坐标绝对值无关——`0..10^7 mm` 的现场与 `0..100 mm` 的桌面样例开销相同量级。

## 测试

`test_service.py` 共 29 个用例，分 8 组：

1. `TestGeometry`：半开边缘语义、大坐标压缩、组合选择确定性、合并面积守恒；
2. `TestBasics`：健康检查、剖面校验、req_id 要求（含请求头）、坏 JSON/404/405；
3. `TestIdempotency`：同号同内容回放原响应、同号异内容 409、同号并发单效、拒绝结果回放；
4. `TestEvidenceRules`：未核验不算证据、同批次配对、跨批次不可拼、贴边查询、中文方向；
5. `TestExtraction`：成功回执组合与追查、证据不足整笔拒绝（含缺证面积）、
   重叠整笔拒绝与贴边允许、越界拒绝、多组合服务选择与分片面积；
6. `TestCondemnAndAftermath`：判废即时生效与已取缺证标记、替代组合仍有证据、
   事后补核验补足未取缺证且不换回执、登记时序（覆盖已取区拒绝/贴边允许）、
   判废影像立即移出证据；
7. `TestConcurrency`：上述三类并发场景 + 数据库层不变量核对；
8. `TestRestartPersistence`：真实子进程写入→判废→终止→同库重启，
   核对当前缺证重算、回执组合与影像状态全部保留。

## 部署与安全说明

- 默认监听 `127.0.0.1`，仅本机可访问；如需局域网调用请显式 `--host 0.0.0.0`
  并自行考虑网络隔离/认证（本服务按需求面向本机调用，未内置鉴权）。
- 服务不处理真实图片，不发起任何外部网络请求。
- 进程异常退出后 SQLite/WAL 可自动恢复；建议定期备份 `.db` 文件。
- 坐标上限默认 ±10¹² mm（约 1000 km），可在 `server.py` 的 `COORD_LIMIT` 调整。
