# 考古剖面剥取证据 + 土样检测送样 + 剖面年代编目服务（Python + SQLite，零第三方依赖）

考古工地现场服务：领班先核对某范围**能否剥取**（是否处处有同一测绘批次的
有效左视 + 右视影像覆盖），再登记**实际取走的范围**并拿到保存了影像组合的
回执；档案员可以核验/判废影像、追查每笔剥取当时的依据；影像后来被判废时，
查询会标明哪些**已取区域当前已无有效证据**（无法用存档复原）。

在此之上，v1.1 增加**考古样品库检测送样办理**：以剥取回执为来源办理盒入库、
混合/分装（整数毫克守恒、来源分配不可观测）、检测单整单锁定/撤回/交接；
锁单前用整数来源流网络枚举「全部符合历史的可行分配」，保证每张回执在任何
分配下扣除已承诺盒后仍不低于其固定最低留样量。

v1.2 再增加**剖面年代编目**：实验室只能对**已确认交接**的盒登记取样编号与
实际使用的正整数毫克数（同盒取样互不重叠、累计不超盒重），并为每份取样
登记/更正若干整数日历年闭区间（可多段、可标为没有可用年代）；档案员签发
年代目录时给出研究年份范围、个别回执更窄界限与「谁严格早于谁」的约束，
服务在「材料来源完整解释（守恒 DAG + 同源取样）」与「年份区间/先后约束」
的联合可行性上，为该剖面**每张剥取回执**算出全部仍有可能的年份（连续年份
合并为闭区间、空档保留）。目录按编号整份不可变保存（含当时采用的取样与
年代结果快照与一份完整解释见证），之后可原样查询；后续实验室更正不改写
已签发目录。求解用区间代数 + 两趟差分边界 DP + 逐回执下界整数流 + 记忆化
绑定搜索，**不逐毫克、不逐年枚举**，量级可达 10¹² mg / 10⁹ 年。

- 运行时只依赖 Python 3.8+ 标准库与 SQLite（`sqlite3`），无需 pip 安装。
- HTTP 服务默认只绑定 `127.0.0.1`（本机调用）。
- 所有矩形为**整数毫米、半开区间** `[x0,x1) × [y0,y1)`；边缘/角点接触不算面积重叠。
- 坐标压缩 + 板层分解做几何判定，**不按毫米逐格建表、不逐毫米扫描**，坐标可跨很大现场。
- 土样来源保证用**整数最小费用流（容量成块增广）**求解，**不逐毫克展开**，质量可达 SQLite 64 位整数范围。

## 目录结构

```
archaeo_service/
├── server.py              # 服务本体：几何内核 + 土样来源流内核 + 年代编目求解内核 + SQLite 持久化 + HTTP API（单文件）
├── test_service.py        # 既有剥取证据自动化测试（unittest，29 个用例）
├── test_samples.py        # 土样送样子系统自动化测试（unittest，32 个用例，含穷举 oracle 交叉验证）
├── test_dating.py         # 剖面年代编目自动化测试（unittest，29 个用例，含年份投影/端到端穷举 oracle、并发与重启）
├── run.sh                 # 便捷启动脚本
├── README.md              # 本文档
└── examples/
    ├── python_client.py   # 剥取证据流程 Python 调用示例（含幂等重试演示，可直接运行）
    ├── sample_workflow.py # 土样入库/分装/锁单/撤回/交接完整流程示例（可直接运行）
    ├── dating_workflow.py # 年代编目完整流程示例（多段测量/拒绝/更正/不可变快照/混装歧义，可直接运行）
    ├── dating_demo.sh    # 年代编目 curl 端到端走查脚本
    └── demo.sh            # 剥取证据 curl 端到端走查脚本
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
# {"status":"ok","service":"archaeo-site-evidence","version":"1.2.0", ...}
```

跑调用示例（先启动服务，再另开终端）：

```bash
python3 examples/python_client.py --base-url http://127.0.0.1:8765   # 剥取证据流程
python3 examples/sample_workflow.py --base-url http://127.0.0.1:8765 # 土样送样流程
python3 examples/dating_workflow.py --base-url http://127.0.0.1:8765 # 剖面年代编目流程
# 或 curl 走查：
bash examples/demo.sh http://127.0.0.1:8765
bash examples/dating_demo.sh http://127.0.0.1:8765
```

运行自动化测试（会在临时目录中拉起真实 HTTP 服务；重启用例还会启动子进程）：

```bash
python3 -m unittest discover -p "test_*.py" -v   # 全部 90 个用例
# 或分组运行：
python3 -m unittest test_service -v               # 既有 29 个
python3 -m unittest test_samples -v               # 土样送样 32 个
python3 -m unittest test_dating -v                # 年代编目 29 个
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
`409` 冲突（幂等内容冲突、ID 已存在/编号复用、影像已判废、覆盖/剥取重叠、
盒非在库、检测单状态转移非法、取样盒未交接/取样质量超盒重/编号复用）；
`422` 剥取证据不足、**检测单留样不足**（`sample_reserve_insufficient`）或
**年代目录无完整解释**（`date_catalog_infeasible`）；`413` 请求体过大；
`500` 服务内部错误。
土样送样接口的完整路径与错误码见下文「土样检测送样子系统」一节；
剖面年代编目接口（取样/年代结果/目录签发与查询）见「剖面年代编目子系统」一节。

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

## 土样检测送样子系统（v1.1 新增）

考古样品库把部分土样交给实验室做**消耗性检测**。土样可能经过几次混合、
分装：称重记录只说明每盒净重（整数毫克），不说明各次剥取回执的来源土样
在盒里各占多少。本子系统在既有回执之上办理「入库 → 混合/分装 → 检测单
锁定 → 撤回/交接」，并用来源流网络给出**在所有符合历史的整数分配下都成立**
的最低留样保证。

### 概念与状态机

- **剥取回执（receipt）**：既有 `/api/extractions` 产生的 `RCP-...`，是土样的最终来源。
- **入库（intake）**：每张回执**最多**首次入库一盒；登记盒编号 `box_id`、
  正整数净重 `net_weight_mg` 与该回执**固定**的最低留样量 `min_reserve_mg`
  （≥0 且 ≤ 净重，之后不可修改）。该首盒净重即这张回执进入盒网络的全部
  来源质量 `W_R`。
- **盒（box）**：编号全局唯一，生命周期状态：
  - `active` 在库、未锁定——可被混合/分装整盒投入，也可列入检测单；
  - `locked` 已被某张 `pending` 检测单锁定待交接——不能再投入操作、不能被别单占用；
  - `handed` 已随检测单确认交接、样品离库——终态；
  - `retired` 已在一次混合/分装中整盒投入而退役——由产出新盒接续。
  - 盒在 `retired/handed` 后编号仍保留在台账中，**永远不得复用**（入库、
    操作产出、检测单都不能再用该编号）。
- **混合/分装操作（operation）**：一次把同一剖面的若干 `active` 盒整盒投入，
  登记若干新盒（各有正整数净重）。投入盒全部 `retired`，新盒全部 `active`；
  **投入总重 = 产出总重**（事务内强校验，否则整笔 400 且不留任何状态）。
  支持 1→N 分装、N→1 混合、N→M 混合分装。
- **检测单（test order）**：提交同一剖面的若干整盒 `box_ids`，名单**一次锁定**
  （`pending`）。可整单 `withdraw` 撤回（原盒全部释放回 `active`，单变
  `withdrawn`）；可整单 `handover`（别名 `confirm`）确认交接（盒变 `handed`，
  单变 `handed`，**已交接不可撤回**）。

### 留样保证是怎样算出来的（不逐毫克展开）

设当前要判定的「扣除集合」为 `C`（本单候选盒 + 其他 `pending` 单的锁定盒 +
`handed` 盒），其余在库 `active` 盒（本单候选也从自由集合剔除）构成自由留样
集合 `F`，二者恰好 partition 当前所有终端盒。

历史是一张带权 DAG：回执首盒是纯来源；每个操作是一个守恒转运节点，允许把
各来源质量在产出盒之间做**任意整数**分配（无均匀比例假设），约束只有
「每个操作按来源守恒」「每盒各来源质量之和 = 盒净重」。

对每张回执 `R` 单独建一个整数最小费用流网络：

```
s → R 的入库盒 B_R（容量 W_R）
盒节点 → 其退役操作节点（容量=盒净重）
操作节点 → 每个产出盒（容量=产出盒净重）
终端盒 → t（容量=盒净重）：属于 F 的边费用 1，属于 C 的边费用 0
```

发送恰好 `W_R` 单位的最小费用整数流，**最小费用即 `g_R` = 全部可行分配下
R 在 F 中至少能留下的毫克数**。求解用 SSP + Dijkstra 势能，每次按路径瓶颈
**成块增广**，复杂度只与节点/边数和增广次数有关，与毫克数值大小无关
（测试含 10¹² mg 用例与 60 个随机小历史对拍穷举 oracle）。

该单可锁定当且仅当对每张已入库回执都有 `g_R ≥ min_reserve_mg`。
逐回执最坏值与「同一个联合分配」的全称条件等价：任一合法联合分配在 R 上的
投影都是该网络的合法流；而任取一条 R 流，都可按操作时间顺序用整数运输表
（行列和相等的整数运输矩阵必存在）补全其他来源，构造出完整联合分配。
`test_samples.py` 中的独立穷举 oracle 对 3 个手工历史（含两回执混合后二次
分装、三回执两阶段混合）在多种自由集合下、以及 60 个随机历史上逐一核对了
引擎数值。

> 直觉示例：R1=10mg 与 R2=10mg 混合后产出 `MC=4`（拟送）与 `MD=16`（留）。
> 由于分配比例未知，R1 最坏可把 4mg 全部放进 MC，故锁 MC 后 MD 中 R1
> **保证只有 6mg**——即使按均匀比例「应该」有 8mg，服务也只承诺可证明的
> 下界 6mg；若 `min_reserve_mg=7` 则锁单被拒并返回 `guaranteed_min_mg=6`。

### 新端点一览

所有新 `POST` 同样遵守「写请求必须带 `req_id`、同号同内容回放原响应、
同号异内容 409、拒绝结果也持久化回放」的既有约定；所有写事务都是
`BEGIN IMMEDIATE` + `SAVEPOINT`，业务拒绝回滚到保存点，**失败不留部分状态**。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/sample-intakes` | 以一张剥取回执首次入库一盒 `{receipt_id, box_id, net_weight_mg, min_reserve_mg, note?}` |
| GET | `/api/sample-intakes?profile_id=<id>` | 入库登记列表 |
| POST | `/api/sample-operations` | 登记混合/分装 `{profile_id?, inputs:[box_id...], outputs:[{box_id, weight_mg}...], note?}` |
| GET | `/api/sample-operations?profile_id=<id>` | 操作历史（按剖面内 `op_seq` 排序，含投入/产出明细） |
| GET | `/api/boxes?profile_id=<id>&status=active\|locked\|handed\|retired` | 盒台账列表 |
| GET | `/api/boxes/<box_id>` | 单盒台账（状态/重量/来源回执/关联操作与检测单） |
| GET | `/api/profiles/<profile_id>/sample-reserves` | **每张已入库回执的 `guaranteed_min_mg` 与 `min_reserve_mg`、是否达标**（按当前在库 active 盒口径） |
| POST | `/api/test-orders` | 提交并锁定检测单 `{profile_id, box_ids:[...], note?}`；留样不足返回 422 及明细 |
| GET | `/api/test-orders?profile_id=<id>&status=pending\|handed\|withdrawn` | 检测单列表（含盒名单与总重） |
| GET | `/api/test-orders/<order_id>` | 检测单详情：状态 + 盒名单（seq/box_id/weight_mg）+ 时间戳 |
| POST | `/api/test-orders/<order_id>/withdraw` | 待交接单整单撤回，释放原盒（已交接 409；重复撤回幂等 `changed:false`） |
| POST | `/api/test-orders/<order_id>/handover` | 整单确认交接（别名 `/confirm`）；盒离库；重复交接幂等 |

### 调用示例（curl）

```bash
BASE=http://127.0.0.1:8765
PY=python3
rid() { $PY -c 'import uuid;print(uuid.uuid4().hex)'; }

# 前置：先按上文「典型调用序列」建好剖面 P1、有效影像并剥取，拿到回执 $RID
# （也可直接运行 examples/sample_workflow.py，它会自动准备回执）。

# 1) 回执首次入库：B0 净重 100mg，该回执最低留样固定 60mg
curl -s -X POST $BASE/api/sample-intakes -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "receipt_id": "'$RID'",
  "box_id": "BOX-B0", "net_weight_mg": 100, "min_reserve_mg": 60}'

# 2) 分装 B0 -> N1=40 / N2=60（投入总重 100 = 产出总重 100）
curl -s -X POST $BASE/api/sample-operations -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1",
  "inputs": ["BOX-B0"],
  "outputs": [{"box_id": "BOX-N1", "weight_mg": 40},
              {"box_id": "BOX-N2", "weight_mg": 60}]}'

# 3) 查询 P1 每张回执在全部可行分配下的保证最少留样
curl -s $BASE/api/profiles/P1/sample-reserves | $PY -m json.tool

# 4) 提交检测单锁定 N1（锁定后自由盒为 N2=60，纯来源分装下 g=60，恰好达标）
curl -s -X POST $BASE/api/test-orders -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1", "box_ids": ["BOX-N1"],
  "note": "送实验室 A 批消耗检测"}'

# 5a) 留样不足时（例如改锁 N2，锁定后只剩 N1=40 < 60）返回 422：
curl -s -X POST $BASE/api/test-orders -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1", "box_ids": ["BOX-N2"]}'
# 错误体 details.deficient[] 逐项给出 receipt_id / min_reserve_mg /
# guaranteed_min_mg（本单若锁定时的保证值）/ shortfall_mg；
# details.receipts[] 给出该次判定下全部回执的数值；此单不会创建。

# 6) 查询检测单名单与状态
curl -s $BASE/api/test-orders/<ORDER_ID> | $PY -m json.tool

# 7) 待交接单整单撤回（原盒释放回 active）
curl -s -X POST $BASE/api/test-orders/<ORDER_ID>/withdraw -H 'Content-Type: application/json' -d '{"req_id":"'$(rid)'"}'

# 8) 或整单确认交接（样品离库；之后 withdraw 返回 409 order_handed_cannot_withdraw）
curl -s -X POST $BASE/api/test-orders/<ORDER_ID>/handover -H 'Content-Type: application/json' -d '{"req_id":"'$(rid)'"}'
```

Python 完整可运行走查（含断言与 422 明细演示）：

```bash
python3 examples/sample_workflow.py --base-url http://127.0.0.1:8765
```

### 锁单成功 / 失败响应要点

成功 `201`：

```json
{
  "order": {
    "order_id": "TSO-9f3c…", "profile_id": "P1", "status": "pending",
    "note": "送实验室 A 批消耗检测",
    "created_at": "2026-12-06T06:40:00Z", "locked_at": "…",
    "withdrawn_at": null, "handed_at": null,
    "box_count": 1, "total_weight_mg": 40,
    "boxes": [{"seq": 1, "box_id": "BOX-N1", "weight_mg": 40}]
  },
  "reserve_check": {
    "free_boxes_after_lock": ["BOX-N2"],
    "receipts": [{"receipt_id": "RCP-…", "intake_box_id": "BOX-B0",
                  "intake_weight_mg": 100, "min_reserve_mg": 60,
                  "guaranteed_min_mg": 60, "shortfall_mg": 0, "sufficient": true}]
  }
}
```

留样不足 `422 sample_reserve_insufficient`（**整单拒绝、不锁任何盒**；同
`req_id` 重试逐字回放该拒绝）：

```json
{"error": {"code": "sample_reserve_insufficient",
  "message": "在所有符合历史的整数来源分配下，本单锁定后仍有回执无法保证最低留样量；检测单整单拒绝，名单未锁定",
  "details": {
    "profile_id": "P1",
    "order_boxes": [{"seq": 1, "box_id": "BOX-N2", "weight_mg": 60}],
    "free_boxes_after_lock": ["BOX-N1"],
    "receipts": [{"receipt_id": "RCP-…", "min_reserve_mg": 60,
                  "guaranteed_min_mg": 40, "shortfall_mg": 20, "sufficient": false}],
    "deficient": [{"receipt_id": "RCP-…", "min_reserve_mg": 60,
                   "guaranteed_min_mg": 40, "shortfall_mg": 20}]}}}
```

### 新子系统错误码

| HTTP | code | 触发 |
|---|---|---|
| 400 | `invalid_weight` / `weight_out_of_range` | 净重/留样不是整数毫克、为负、布尔/浮点/字符串、超 SQLite 整数范围 |
| 400 | `min_reserve_exceeds_weight` | 最低留样量 > 入库净重 |
| 400 | `invalid_box_id` / `invalid_box_list` / `duplicate_box_in_list` / `duplicate_output_box` | 盒编号非法、名单为空/非数组、名单或产出编号重复 |
| 400 | `weight_conservation_mismatch` | 操作产出总重 ≠ 投入总重（details 带两边总量与明细） |
| 400 | `box_profile_mismatch` | 操作/检测单混入不同剖面的盒，或 `profile_id` 与盒所属剖面不一致 |
| 404 | `receipt_not_found` / `box_not_found` / `order_not_found` / `profile_not_found` | 来源回执、盒、检测单、剖面不存在 |
| 409 | `receipt_already_intaked` | 同一张回执第二次入库 |
| 409 | `box_id_reused` | 盒编号已存在（含已退役/已交接盒），或产出号与投入号相同 |
| 409 | `box_not_available` | 盒非 `active`（locked/handed/retired）却被投入操作或列入新单 |
| 409 | `order_handed_cannot_withdraw` / `order_withdrawn_cannot_handover` | 状态机非法转移 |
| 422 | `sample_reserve_insufficient` | 锁单后存在回执 `g_R < m_R`（details 列不足回执与候选保证量） |
| 409 | `request_id_content_mismatch` | 既有幂等规则：同 req_id 不同内容 |

### 关键一致性语义

- **一次锁定、整单成败**：锁单的留样计算与全部写入在同一 `BEGIN IMMEDIATE`
  事务内；任一校验失败（含留样不足）经 `SAVEPOINT` 回滚业务写入，检测单与
  盒锁定都不会留下；幂等拒绝回执仍按 `req_id` 持久化。
- **扣减不重复**：锁单时候选盒立即变为 `locked`，其他在途单的盒本就是
  `locked`、已交接盒是 `handed`；保证查询只把 `active` 盒作为自由集合，
  交接只是 `locked → handed` 的状态转移，**不再重算或二次扣减留样**
  （测试断言交接前后 `guaranteed_min_mg` 不变）。
- **并发顺序**：所有写事务经 SQLite 写锁串行化，锁单与混合分装的并发结果
  等价于按完整受理顺序的某个总序；`test_samples.TestSampleConcurrency`
  覆盖 12 并发同盒仅 1 单成功、6 对「锁单 vs 合并」每对恰有一个受理、
  8 并发同回执入库仅一次生效。
- **重启续办**：全部状态在 SQLite/WAL；`TestSampleRestart` 以真实子进程
  写入→锁单→杀进程→同库重启，核对保证值/名单后继续撤回与混合。

## 剖面年代编目子系统（v1.2 新增）

实验室收到剖面土样后，有时能从一个混装盒里取出一份**同源材料**定年，却无法
辨认它出自哪张剥取回执。本子系统在既有「回执 → 入库盒 → 混合/分装 DAG →
检测单交接」台账之上，把**取样—年代测量—档案员条件**联合成一个完整解释问题：
档案员签发一份**年代目录**，得到该剖面每张剥取回执「在至少一份完整解释中
仍有可能」的全部年份，并永久保留签发当时采用的实验室依据。

### 概念与业务规则

- **已交接盒（handed box）**：只有经检测单 `handover` 确认交接、状态为
  `handed` 的盒，实验室才能登记取样；`active/locked/retired` 盒一律 409
  `date_sample_box_not_handed`。盒的来源谱系完全沿用既有交接与混合分装记录。
- **取样（date sample）**：`sample_id` 全局唯一；登记 `box_id` 与正整数
  `used_mg`（实际使用毫克，≤ SQLite 64 位）。同盒各次取样互不重叠，
  **累计 `used_mg ≤ 盒净重`**，登记事务内强校验，超出返回 409
  `date_sample_mass_exceeds_box`（details 带盒重/已取/本次/合计）。
  取样的编号、盒、质量登记后不变。
- **取样必同源、来源回执未知**：每次取样都确认来自该剖面某一张剥取回执，
  但具体是哪张由目录求解在完整解释中消解；一次取样的 `used_mg` 必须能在
  对应盒的某个合法来源分配中，从**同一张回执**的份额里取得，且同盒分配给
  同一回执的各取样质量之和不超过该回执在该盒中的份额（互不重叠）。
- **年代结果（版本化）**：登记时可带 `year_intervals: [[lo,hi], ...]`
  （整数日历年闭区间，可多段；相邻/重叠段自动合并，**段间空档保留**），
  或不带/显式 `date_status:"none"` 表示没有可用年代。之后可用
  `POST /api/date-samples/<id>/date-result` **更正或撤销**：每次追加一个
  新版本（`date_sample_versions` + `date_sample_intervals`，旧版本永久保留），
  当前版本更新；**更正/撤销不释放已使用材料，也不改变取样必须同源的事实**。
  有效测量把其来源回执的年份约束到区间并之内；`none` 不施加年份约束。
- **档案员签发条件**（`POST /api/date-catalogs`）：
  - `study_year_range: [lo, hi]`：本次研究年份范围（必填，全局闭区间）；
  - `receipt_limits`：可为个别回执给更窄界限，数组形式
    `[{"receipt_id","year_range":[lo,hi]}]` 或对象形式
    `{"RCP-...": [lo,hi]}`（也接受 `year_min/year_max`、`start/end` 等键）；
  - `ordering`：登记哪些回执必须**严格早于**哪些回执，
    `[{"earlier_receipt_id":"RCP-A","later_receipt_id":"RCP-B"}]`
    （也接受 `[a,b]` 二元组与 `before/after`、`from/to` 等别名）；
    有向环（含自环）使任何解释都不存在。
- **完整解释**：同剖面每张回执各有一个整数年份；全部已登记取样都能从对应盒
  取得足量且互不重叠的同源材料；每盒各来源质量之和等于盒重；历次混合分装
  按来源守恒；现行有效测量与档案员限制同时满足。
- **目录输出**：`possible_years[]` 按剖面回执顺序给出每张回执的
  `year_intervals`（全部可能年份的闭区间合并）；另含 `adopted_samplings`
  （签发时的取样与当前年代结果快照）、`complete_interpretation_witness`
  （一份具体完整解释：取样→回执绑定、各回执年份、逐回执材料流凭证）、
  `study_conditions` 与求解统计。

### 求解算法（为什么不逐毫克/逐年枚举）

问题是两个耦合维度：材料维度（整数毫克来源分配 + 取样同源需求）与年份维度
（区间并域 + 严格先后 DAG），耦合点是「取样绑定到哪张回执」。

1. **材料侧——带下界的逐回执整数流**。对给定绑定，取样在终端盒 `B` 上对
   回执 `R` 的需求 `D_(B,R)` 成为既有来源流网络中终端边 `B→t` 的**下界**；
   用标准下界流变换（余额 + 超级源汇）+ Dinic 最大流判定，容量按瓶颈成块
   推送，复杂度与毫克数值无关（10¹² mg 同量级）。随机穷举 oracle
   （`TestCatalogEngineOracle` 与土样子系统的 2300+ 随机对拍）验证：
   逐回执下界流全部可行 ⇔ 存在满足全部盒重等式的联合整数分配
   （沿用混合分装的整数运输补全定理）。
2. **年份侧——区间分量选择 + 两趟差分边界 DP**。每张回执的候选域是区间并
   （研究范围 ∩ 个别界限 ∩ 绑定到它的全部测量区间并的交）。枚举每个变量
   选取的一个区间分量后，对纯严格先后约束 `y_u < y_v` 在 DAG 上做
   前向 `L_v = max(lo_v, max_pred(L_u+1))` 与逆后向
   `U_v = min(hi_v, min_succ(U_w−1))`；`[L_v,U_v]` 即该分量组合下的精确
   投影，所有分量组合取并得到精确区间并。端点只来自输入端点与不超过回执数
   的链长偏移，**不逐年扫描**（400 组随机域对拍逐年穷举全部一致）。
3. **顶层绑定搜索——记忆化 DFS**。取样按候选回执数 MRV 排序；状态键为
   `(深度, 累计材料需求签名, 各回执当前年份域签名)`，材料判定与年份投影均
   按签名缓存，增量维护需求与域；对所有可行绑定世界的投影取并。另跑一次
   首解 DFS 产出见证解释。离散搜索规模只取决于回执/取样/区间条数，与数值
   跨度无关；测试含 8 回执 × 20 取样的宽松歧义与 10⁹ 年跨度用例。

> 旗舰直觉示例（`test_flagship_mix_ambiguity_full_coupling` 与
> `examples/dating_workflow.py` B 段）：R1=10mg 与 R2=10mg 混合产出
> MC=4（交接实验室）、MD=16；MC 上一份 4mg 取样的测量为 [1900,1910]，
> 来源未知。档案员另给 R2∈[1850,1950] 且 R1 严格早于 R2、研究范围
> [1800,2026]。取样可绑 R1 或 R2，合并全部完整解释后：
> **R1 可能年份 = [1800,1910]，R2 可能年份 = [1900,1950]**——
> 既不是简单把测量区间贴给某一张回执，也不是只看最窄限制。

### 新端点一览

所有新 `POST` 同样遵守「写请求必须带 `req_id`、同号同内容回放原响应、
同号异内容 409、拒绝结果也持久化回放」的约定；写事务均为
`BEGIN IMMEDIATE` + `SAVEPOINT`，业务拒绝回滚业务写入但保留幂等拒绝回执。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/date-samples` | 实验室登记取样 `{sample_id, box_id, used_mg, year_intervals?\|date_status?, note?}`；盒必须 handed；质量台账强校验；可带初始年代结果 |
| GET | `/api/date-samples?profile_id=<id>` | 取样列表（含当前版本区间） |
| GET | `/api/date-samples/<sample_id>` | 取样详情 + 全部更正版本（含每版区间/req_id/时间） |
| POST | `/api/date-samples/<sample_id>/date-result` | 登记/更正年代结果 `{year_intervals:[...]}` 或 `{date_status:"none"}`；追加版本（别名路径 `/measurement`、`/dating`、`/intervals`） |
| POST | `/api/date-catalogs` | 档案员签发目录 `{profile_id, study_year_range, catalog_id?（可自带编号）, receipt_limits?, ordering?, note?}`；无完整解释返回 422 且不落目录 |
| GET | `/api/date-catalogs?profile_id=<id>` | 目录列表（编号/条件摘要/可能年份） |
| GET | `/api/date-catalogs/<catalog_id>` | 按编号原样返回整份已签发目录（不可变快照） |
| GET | `/api/profiles/<profile_id>/date-samples` | 剖面作用域取样列表 |
| GET | `/api/profiles/<profile_id>/date-catalogs` | 剖面作用域目录列表 |

### 调用示例（curl）

```bash
BASE=http://127.0.0.1:8765
PY=python3
rid() { $PY -c 'import uuid;print(uuid.uuid4().hex)'; }

# 前置：建好剖面 P1、两张回执 R1/R2，完成入库/混合/交接（见上文土样子系统
# 与 examples/dating_workflow.py）。下例假定混装盒 MC 已 handed：

# 1) 实验室对交接盒 MC 登记取样 4mg，并给出两段测量允许年份（空档保留）
curl -s -X POST $BASE/api/date-samples -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "sample_id": "SMP-01", "box_id": "MC",
  "used_mg": 4, "year_intervals": [[1900,1920],[1940,1960]]}'

# 2) 更正为单一区间（追加 v2；材料不释放）
curl -s -X POST $BASE/api/date-samples/SMP-01/date-result \
  -H 'Content-Type: application/json' \
  -d '{"req_id":"'$(rid)'", "year_intervals":[[1980,2010]]}'

# 3) 档案员签发目录：研究范围 + R2 更窄界限 + R1 严格早于 R2
curl -s -X POST $BASE/api/date-catalogs -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "catalog_id": "CAT-2026-001", "profile_id": "P1",
  "study_year_range": [1800, 2026],
  "receipt_limits": [{"receipt_id": "RCP-R2", "year_range": [1850, 1950]}],
  "ordering": [{"earlier_receipt_id": "RCP-R1", "later_receipt_id": "RCP-R2"}]}' \
  | $PY -m json.tool

# 4) 按编号原样查询（之后实验室再更正也不改变它）
curl -s $BASE/api/date-catalogs/CAT-2026-001 | $PY -m json.tool

# 5) 冲突条件（研究范围与全部测量都不相交 / 顺序成环）-> 422
curl -s -X POST $BASE/api/date-catalogs -H 'Content-Type: application/json' \
  -d '{"req_id":"'$(rid)'","profile_id":"P1","study_year_range":[2000,2030]}'
```

成功响应 `201` 的 `catalog.possible_years` 形如：

```json
"possible_years": [
  {"receipt_id": "RCP-R1", "year_intervals": [[1800, 1910]], "possible": true},
  {"receipt_id": "RCP-R2", "year_intervals": [[1900, 1950]], "possible": true}
]
```

无完整解释时 `422 date_catalog_infeasible`，`details.reason` 为
`ordering_cycle`（附 `ordering_cycle` 环上回执）、`material_infeasible`
或 `year_infeasible`，并带研究范围/计数与提示；**不写任何目录**，同一
`req_id` 重试逐字回放该拒绝。

### 新子系统错误码

| HTTP | code | 触发 |
|---|---|---|
| 400 | `invalid_year` / `year_out_of_range` / `invalid_year_interval(s)` | 年份不是整数、布尔/浮点/字符串、起>止、超 ±10¹² |
| 400 | `missing_study_year_range` / `invalid_receipt_limits` / `invalid_ordering` | 缺研究范围或条件结构非法 |
| 400 | `missing_date_result` / `invalid_date_result` / `invalid_date_status` | 更正未给区间/撤销，或 measured 无区间、状态无法识别 |
| 400 | `invalid_field` / `invalid_box_id` / `invalid_weight` | 编号/备注/毫克参数非法（沿用既有解析） |
| 404 | `profile_not_found` / `receipt_not_found` / `box_not_found` | 剖面/条件引用回执/取样盒不存在 |
| 404 | `date_sample_not_found` / `date_catalog_not_found` | 取样或目录编号不存在 |
| 409 | `date_sample_box_not_handed` | 取样盒非 `handed`（details 带当前状态与关联单） |
| 409 | `date_sample_mass_exceeds_box` | 同盒累计取样质量 + 本次 > 盒净重 |
| 409 | `date_sample_exists` / `catalog_id_exists` | 取样编号/自带目录编号重复且不可复用 |
| 400 | `box_profile_mismatch` | 请求 `profile_id` 与盒所属剖面不一致 |
| 422 | `date_catalog_infeasible` | 无完整解释（顺序环/材料不可行/年份约束冲突） |
| 409 | `request_id_content_mismatch` | 既有幂等规则：同 req_id 不同内容 |

### 一致性与并发语义

- **一次签发 = 一次完整实验室状态**：签发的求解与目录落库在同一个
  `BEGIN IMMEDIATE` 写事务内完成；事务内读到的取样当前版本、年代区间、
  盒/操作/交接历史是一份一致快照。并发的登记/更正/签发被 SQLite 写锁
  串行化，每份目录看到的都是某个完整受理顺序下的实验室记录状态。
- **快照不可变**：目录整份文档（条件、`possible_years`、`adopted_samplings`
  及版本区间、见证）以 `document_json` 落 `date_catalogs`，之后任何取样
  更正只追加 `date_sample_versions` 并更新当前版本，**从不更新目录行**；
  `GET /api/date-catalogs/<id>` 永远返回签发时文档（测试逐字节比对）。
- **材料不释放、同源不变**：更正/撤销年代结果只动年代版本表；取样质量与
  「必须来自单张回执」的约束在每次签发求解中仍然生效。
- **并发测试** `TestDatingConcurrency`：8 并发更正（各写不同区间版本）与
  12 并发签发真正交错，全部成功；逐目录核对其 `adopted_samplings[].version`
  的区间与库内该版本区间完全一致，初始目录 `CAT-C0` 逐字不变、版本链完整
  为 v1..v9。
- **重启续办** `TestDatingRestart`：真实子进程写入取样+目录→杀进程→同库
  重启，目录原样返回、版本链保留，重启后更正并签发新目录、旧目录仍不改写。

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

土样送样子系统（v1.1 新增；均由 `SCHEMA_SQL` 自动创建，外键开启）：

- `box_intakes(receipt_id PK FK extractions, profile_id FK, box_id UNIQUE,
  net_weight_mg>0, min_reserve_mg≥0 且 ≤ net_weight, note, req_id, created_at)`
  —— 每张剥取回执至多一次首盒入库，回执固定最低留样量登记于此。
- `sample_boxes(box_id PK, profile_id FK, weight_mg>0, origin intake|operation,
  source_receipt_id FK?, intake_receipt_id FK?, status active|locked|handed|retired,
  retired_by_op_id, locked_by_order_id, handed_by_order_id, created_at)`
  —— 盒台账；编号全局唯一且永不复用，状态与三类关联 id 记录完整生命周期。
- `sample_operations(op_id PK, profile_id FK, op_seq, note, req_id,
  total_input_mg, total_output_mg, created_at, UNIQUE(profile_id,op_seq))`
  —— 一次混合/分装；`op_seq` 为剖面内单调受理序号。
- `sample_op_inputs(op_id FK, box_id FK, seq, weight_mg 快照, PK(op_id,box_id),
  UNIQUE(op_id,seq))` —— 投入盒（整盒退役）。
- `sample_op_outputs(op_id FK, box_id UNIQUE FK sample_boxes, seq, weight_mg>0,
  PK(op_id,seq))` —— 产出新盒。
- `test_orders(order_id PK, profile_id FK, status pending|handed|withdrawn,
  note, req_id, created_at, locked_at, withdrawn_at, handed_at)` —— 检测单。
- `test_order_boxes(order_id FK, box_id FK, seq, weight_mg 快照,
  PK(order_id,box_id), UNIQUE(order_id,seq))` —— 一次锁定的盒名单，落库后不改。

年代编目子系统（v1.2 新增；均由 `SCHEMA_SQL` 自动创建，外键开启）：

- `date_samples(sample_id PK, profile_id FK, box_id FK sample_boxes,
  used_mg>0, date_status measured|none, current_version≥1, note, req_id,
  created_at, updated_at)` —— 一次实验室取样；编号/盒/质量不可变，质量台账
  （同盒累计 ≤ 盒重）在登记事务内校验。
- `date_sample_versions(sample_id FK, version, date_status, note, req_id,
  created_at, PK(sample_id,version))` —— 年代结果的追加式版本链（首次登记
  即 v1；更正/撤销追加新版本，旧版本永久保留）。
- `date_sample_intervals(sample_id, version, seq, year_lo≤year_hi,
  PK(sample_id,version,seq), FK(sample_id,version)->date_sample_versions)`
  —— 某版本的若干整数日历年闭区间。
- `date_catalogs(catalog_id PK, profile_id FK, req_id, study_lo,study_hi,
  conditions_json, document_json, created_at)` —— 已签发年代目录；
  `document_json` 是整份不可变目录文档（条件 + 每张回执可能年份 + 当时采用
  的取样/年代结果快照 + 完整解释见证），查询原样返回，实验室后续更正不触碰。

来源分配**不入库、不猜测**：服务只持久化称重守恒的操作历史；每次锁单/查询
都用上述流网络从当前全部历史实时计算最坏保证值（确定性，无随机）。年代目录
的材料可行性同样从该历史实时求解（带下界流），年份可能性由区间/约束内核
实时计算；目录本身只持久化签发结果快照，不持久化某次求解的全部绑定。

数据库启用 WAL、`foreign_keys=ON`、`busy_timeout=30s`。服务重启后数据与
WAL 自动恢复；备份时直接复制 `.db`（或先 `sqlite3 ... ".backup"`）即可，
建议停服或使用 SQLite 在线备份。

## 并发与一致性

- HTTP 层为 `ThreadingHTTPServer`，每请求独立 SQLite 连接。
- 每个写请求在单个 `BEGIN IMMEDIATE` 事务内完成：幂等检查 → 业务校验
  （重叠/证据/留样保证）→ 领域写入 → 幂等记录 → `COMMIT`；领域动作外包
  `SAVEPOINT biz_action`，业务 `ApiError` 回滚到保存点，因此任何业务拒绝
  （含留样不足、守恒不符）都不会留下部分业务状态，而拒绝回执本身仍按
  req_id 持久化并重放。
- `BEGIN IMMEDIATE` 立即取得 SQLite 写锁，因此并发的登记/核验/判废/剥取/
  入库/混合分装/锁单/撤回/交接被完全串行化：每个写事务看到的都是此前已提交
  的全部状态，其结果等价于按某个总顺序完整受理。校验与落库之间不存在窗口
  （不会出现「校验时无重叠、插入时却冲突」的丢更新；锁单与混合分装竞争
  同一批盒时，后受理者必然看到前者提交后的盒状态并得到确定的 409/422）。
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

`test_service.py` 共 29 个用例，分 8 组（既有剥取证据功能，保持全部通过）：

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

`test_samples.py` 共 32 个用例，分 10 组（土样送样子系统）：

1. `TestMinCostFlowUnit`：最小费用流小网络数值、10¹² mg 容量成块增广；
2. `TestBruteForceOracle`：用**独立的整数运输穷举 oracle** 枚举极小历史的
   全部来源分配，与流引擎在 3 个手工 DAG（确定性分装、两回执混合+二次分装、
   三回执两阶段混合）× 多种自由集合下逐一相等，并核对手工推导值；
3. `TestIntakeApi`：入库成功/列表/详情、重量与留样校验、回执仅一次入库、
   盒号在退役与交接后仍不可复用、入库幂等；
4. `TestOperationApi`：分装→合并谱系、守恒不符整笔拒绝且数据库无部分状态
   （含同号回放拒绝）、各类参数校验、跨剖面拒绝、锁定盒不可投入（撤回后可）、操作幂等；
5. `TestOrderLockRules`：确定性分装边界锁（g=4 恰达标）、留样不足 422 明细
   与原子性、混合歧义下容量上限给出的保证下界（10/4/16 例子）、名单校验、
   零留样回执；
6. `TestOrderLifecycle`：名单/状态查询、撤回释放与重复撤回幂等、交接离库与
   不可撤回、交接不重复扣减（前后 g 不变）、`/confirm` 别名；
7. `TestSampleIdempotency`：锁单同号重试返回同一单、撤回同号回放；
8. `TestSampleConcurrency`：12 并发锁同盒恰 1 胜、6 对「锁单 vs 合并」每对
   恰一个受理且库内状态二选一自洽、8 并发同回执入库仅一次；
9. `TestSampleRestart`：真实子进程入库/分装/锁单→杀进程→同库重启，
   保证值与名单保留，重启后撤回+混合继续办理；
10. `TestRandomFlowAgainstOracle`：固定种子生成 60 个随机守恒历史（1–3 回执、
    1–4 操作、随机投入子集与正整数拆分、随机自由集合），直接写 SQLite 后
    对拍引擎与穷举 oracle，全部一致。

`test_dating.py` 共 29 个用例，分 7 组（剖面年代编目子系统）：

1. `TestIntervalAlgebra`：区间合并（相邻年份合并/空档保留）、区间并交、
   解析与各类非法年份（浮点/布尔/字符串/起>止/越界）、10⁹ 年大跨度；
2. `TestYearProjectionOracle`：年份投影内核与**独立逐年穷举**在 400 组随机
   区间并域 + 随机严格先后 DAG 上逐一相等；链约束的边界平移（三回执链
   [1800,1900] → [1800,1898]/[1801,1899]/[1802,1900]）与成环无解；
3. `TestCatalogEngineOracle`：目录求解器端到端对拍**完整穷举 oracle**
   （取样→回执绑定 × 联合整数运输分配 × 逐年年份赋值）120 个固定种子随机
   小世界全部一致；旗舰混合歧义场景手工值 `R1=[1800,1910]、R2=[1900,1950]`；
   无取样纯顺序投影与测量/研究范围不相交拒绝；
4. `TestDateSampleApi`：取样登记/列表/详情、多段区间与默认 none、仅 handed
   盒可登记（active/locked 拒绝）、同盒质量台账 409 明细与无部分写入、
   参数校验、编号唯一、跨剖面 400、更正追加版本链与幂等/异内容冲突；
5. `TestCatalogIssuance`：签发与原样查询、快照 adopted 依据与见证自洽、
   none 测量不约束、纯顺序两回执边界、旗舰耦合场景 HTTP 全链路、422 拒绝
   明细与同号回放、顺序环、各类参数/引用/编号复用校验、目录幂等、
   **更正不改写旧目录**（v1/v2/v3 快照）、10¹² mg 与 ±10⁹ 年大数量；
6. `TestDatingConcurrency`：8 并发更正 + 12 并发签发真正交错，全部成功；
   逐目录核对快照版本区间与库内一致、`CAT-C0` 逐字不变、版本链 v1..v9；
7. `TestDatingRestart`：真实子进程写入取样/目录→杀进程→同库重启，目录
   原样返回、版本保留，重启后更正+签发新目录且旧目录不改写。

一键运行全部 90 个用例：

```bash
python3 -m unittest discover -p "test_*.py" -v
```

## 部署与安全说明

- 默认监听 `127.0.0.1`，仅本机可访问；如需局域网调用请显式 `--host 0.0.0.0`
  并自行考虑网络隔离/认证（本服务按需求面向本机调用，未内置鉴权）。
- 服务不处理真实图片，不发起任何外部网络请求。
- 进程异常退出后 SQLite/WAL 可自动恢复；建议定期备份 `.db` 文件。
- 坐标上限默认 ±10¹² mm（约 1000 km），可在 `server.py` 的 `COORD_LIMIT` 调整。
- 年代年份允许范围默认 ±10¹² 年（`server.py` 的 `YEAR_LIMIT`）；区间运算与
  流增广均与数值跨度无关，10¹² mg 称重与 10⁹ 年跨度已有测试覆盖。
