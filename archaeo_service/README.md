# 考古剖面剥取证据 + 土样检测送样 + 剖面年代编目 + 保护性回填服务（Python + SQLite，零第三方依赖）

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

v1.3 再增加**考古剖面保护性回填（铺填 / 揭开）**：料库按唯一批号登记
初始可用体积（正整数 mm³）、材料用途（**隔离料**或**填料**）与揭出后能否
复用，所有剖面共用同一料库。现场沿用剖面半开矩形坐标，以原剥取面为零、
向外量整数毫米厚度；铺填指定一个批次、一个矩形与一项正厚度，材料每处紧贴
现有表面铺设——隔离料只可铺在裸露原剥取面，填料只可铺在已有完整隔离层的
位置；所需体积按矩形面积×厚度一次扣足，余量不足或任一点条件不符整笔拒绝。
揭开指定矩形与作业后统一保留的总厚度（允许 0），范围内每处原有厚度都须
达到该值且本次必须实际揭出材料；可揭掉部分填料，但任一点只能保留完整隔离
层或把它一并取走（禁止切薄隔离层）。揭出材料按压缩板层×层厚的精确整数
体积归集到**各原批次**：可复用的记回原批次可用量并可再次领用，其余计报废。
领班可按矩形查到当前各处「从内到外」的层厚与批次、按作业编号查到当时的
铺料用量或揭开退库/报废明细；库管可查各批次可用量、现场留存量与报废量
（守恒恒等式 `初始 = 可用 + 现场留存 + 报废`）。现场层状状态与料库余额在
同一 `BEGIN IMMEDIATE` 事务内一起生效，并发铺填/揭开等价于某个完整办理
顺序；坐标压缩 + 层栈成块运算，**不逐毫米格、不逐体积单位展开**，测试含
10⁷ mm 坐标与 10¹⁸ mm³ 体积用例及 250 组随机序列对拍朴素 oracle。

- 运行时只依赖 Python 3.8+ 标准库与 SQLite（`sqlite3`），无需 pip 安装。
- HTTP 服务默认只绑定 `127.0.0.1`（本机调用）。
- 所有矩形为**整数毫米、半开区间** `[x0,x1) × [y0,y1)`；边缘/角点接触不算面积重叠。
- 坐标压缩 + 板层分解做几何判定，**不按毫米逐格建表、不逐毫米扫描**，坐标可跨很大现场。
- 土样来源保证用**整数最小费用流（容量成块增广）**求解，**不逐毫克展开**，质量可达 SQLite 64 位整数范围。

## 目录结构

```
archaeo_service/
├── server.py              # 服务本体：几何内核 + 土样来源流内核 + 年代编目求解内核 + 保护性回填层状内核 + SQLite 持久化 + HTTP API（单文件）
├── test_service.py        # 既有剥取证据自动化测试（unittest，29 个用例）
├── test_samples.py        # 土样送样子系统自动化测试（unittest，32 个用例，含穷举 oracle 交叉验证）
├── test_dating.py         # 剖面年代编目自动化测试（unittest，29 个用例，含年份投影/端到端穷举 oracle、并发与重启）
├── test_backfill.py       # 保护性回填（铺填/揭开/料库）自动化测试（unittest，41 个用例，含 250 组朴素 oracle 对拍、并发与重启）
├── run.sh                 # 便捷启动脚本
├── README.md              # 本文档
└── examples/
    ├── python_client.py   # 剥取证据流程 Python 调用示例（含幂等重试演示，可直接运行）
    ├── sample_workflow.py # 土样入库/分装/锁单/撤回/交接完整流程示例（可直接运行）
    ├── dating_workflow.py # 年代编目完整流程示例（多段测量/拒绝/更正/不可变快照/混装歧义，可直接运行）
    ├── backfill_workflow.py # 保护性回填完整流程示例（铺填/两类拒绝/揭开退库报废/切隔离拒绝/幂等/台账对账，可直接运行）
    ├── dating_demo.sh    # 年代编目 curl 端到端走查脚本
    ├── backfill_demo.sh  # 保护性回填 curl 端到端走查脚本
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
# {"status":"ok","service":"archaeo-site-evidence","version":"1.3.0", ...}
```

跑调用示例（先启动服务，再另开终端）：

```bash
python3 examples/python_client.py --base-url http://127.0.0.1:8765   # 剥取证据流程
python3 examples/sample_workflow.py --base-url http://127.0.0.1:8765 # 土样送样流程
python3 examples/dating_workflow.py --base-url http://127.0.0.1:8765   # 剖面年代编目流程
python3 examples/backfill_workflow.py --base-url http://127.0.0.1:8765 # 保护性回填流程
# 或 curl 走查：
bash examples/demo.sh http://127.0.0.1:8765
bash examples/dating_demo.sh http://127.0.0.1:8765
bash examples/backfill_demo.sh http://127.0.0.1:8765
```

运行自动化测试（会在临时目录中拉起真实 HTTP 服务；重启用例还会启动子进程）：

```bash
python3 -m unittest discover -p "test_*.py" -v   # 全部 131 个用例
# 或分组运行：
python3 -m unittest test_service -v               # 既有 29 个
python3 -m unittest test_samples -v               # 土样送样 32 个
python3 -m unittest test_dating -v                # 年代编目 29 个
python3 -m unittest test_backfill -v              # 保护性回填 41 个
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

## 保护性回填子系统（v1.3 新增）

考古工地对已经剥取的剖面做**保护性回填**：以后只揭开局部复查时，领班要知道
还留着哪些材料、各在什么厚度层；库管要按实际取出的原批次收回可用材料。本子
系统在既有「剖面 → 剥取回执」之上办理**铺填（place）**与**揭开（uncover）**，
把现场层状记录与料库批次台账放在同一事务里对账。

### 概念与业务规则

- **料库批次（backfill batch）**：`batch_id` 全局唯一（库管登记，不可复用）；
  登记 `purpose`（`isolation` 隔离料 / `fill` 填料，也接受中文 `隔离料/填料`
  等别名）、`initial_volume_mm3`（正整数立方毫米，≤ 2⁶³−1）与 `reusable`
  （揭出后能否复用的布尔值）。**所有剖面领用同一料库**，批次不绑定剖面。
  每批次维护三列余额并满足守恒：
  `initial_volume_mm3 = available_volume_mm3 + on_site_volume_mm3 + scrapped_volume_mm3`。
- **现场坐标与厚度**：沿用剖面半开整数毫米矩形 `[x0,x1)×[y0,y1)`；以**原剥取
  面**（该剖面全部剥取回执矩形之并）为厚度零点，材料沿法向向外按整数毫米
  堆叠。作业矩形必须**整块属于该剖面已经剥取的区域**（压缩分解后每个原子单元
  都落入某张回执），**可以跨多张回执**；半开边缘/角点接触不算面积覆盖。
- **层栈不变量**：每个位置从内到外是若干层段 `{batch_id, purpose, thickness_mm}`；
  有材料处最内层恰为一层完整隔离料，其上为若干填料层（可属不同批次、可经多次
  铺填/局部揭开而出现同批次相邻段）。
- **铺填** `POST /api/backfill/placements`：一次指定 `batch_id`、`rect`、
  正整数 `thickness_mm`；材料在矩形内每处紧贴当前表面追加同一厚度层。
  - 隔离料**只可铺在裸露的原剥取面**：范围内每处当前总厚度必须为 0；
  - 填料**只可铺在已有隔离层的位置**：范围内每处栈首必须是隔离层；
  - 所需体积 `V = rect_area(rect) × thickness_mm`（矩形内均匀，无需逐点求和），
    在事务内**一次扣足**：`available -= V`、`on_site += V`；
  - 批次可用量不足（`409 backfill_batch_volume_insufficient`）或范围内**有
    一部分**不符合铺设条件（`422 isolation_requires_bare_face` /
    `fill_requires_isolation_layer`，`details.violating_regions` 给出去并后的
    违规子矩形与当前层栈）时，**整笔拒绝**，不扣料、不写作业。
- **揭开** `POST /api/backfill/uncovers`：指定 `rect` 与作业后**统一保留的总
  厚度** `retain_thickness_mm`（非负整数，允许 0）。
  - 范围内每处**原有总厚度 `H` 都须 ≥ T**，否则
    `422 uncover_retain_exceeds_thickness`（details 逐合并子区给出 H/T）；
  - 本次**必须实际揭出材料**（至少一处 `H > T`），否则
    `422 nothing_to_uncover`；
  - **隔离层完整性**：设该处隔离层厚 `I`（栈首段）。截切从内侧保留 T：
    `0 < T < I` 会把完整隔离层切薄 → `422 isolation_layer_cannot_be_split`；
    合法情形只有 `T ≥ I`（隔离层完整保留，截切只发生在填料层，可部分揭掉
    填料）或 `T = 0`（隔离层与全部填料一并取走）；
  - 揭出体积按「每层段实际揭除厚度 × 该原子单元面积」精确归集到**原铺填
    批次**（同一批次多个层段/子区自动汇总）；
  - 台账联动：批次 `reusable=true` 的揭出体积 `on_site -= V, available += V`
    （**记回原批次**，可再次领用，单据 disposition=`returned_reusable`）；
    不可复用的 `on_site -= V, scrapped += V`（disposition=`scrapped`）。
  - 任何局部条件不符都在同一事务内整体回滚：**别处也不能先揭开或入账**；
    拒绝结果仍按 `req_id` 持久化并可逐字重放。
- **查询三视角**：
  - 领班按矩形：`GET /api/backfill/query?profile_id=<id>&x0=&y0=&x1=&y1=`
    （坐标缺省=整个剖面），返回坐标压缩后按「回执 + 从内到外层栈签名」合并的
    完整 `regions`（每区 `layers[]` 含 seq/批次/用途/当前剩余厚度/可复用标记、
    `total_thickness_mm`、`receipt_id`），外加面积对账与查询范围内分批次现场
    体积；`areas_mm2.area_conserved` 保证分区面积严格等于查询矩形。
  - 按作业编号：`GET /api/backfill/operations/<op_id>` 返回受理当时的**不可变
    单据快照**（铺填：批次/厚度/用量/铺后分区；揭开：`batch_details` 逐原批次
    揭出体积与退库/报废去向、`removed_regions` 逐区揭除层与体积、揭后分区、
    各批次余额快照）；`GET /api/backfill/operations?profile_id=<id>` 列作业。
  - 库管：`GET /api/backfill/batches`（各批次三余额 + 守恒标记 + 总计）与
    `GET /api/backfill/batches/<batch_id>`（批次台账 + 逐笔 `movements` 带符号
    余额变动与关联作业）。

### 层状几何内核（为什么不逐毫米展开）

对一个剖面收集三类矩形的全部 x/y 边：剥取回执矩形、全部历史回填作业矩形、
本次候选/查询矩形，夹紧后排序去重形成压缩坐标；相邻边构成原子板层单元
（`O(n²)` 个，n 为边数），单元内「落入哪些矩形、层栈如何」恒定。每个写事务
在 `BEGIN IMMEDIATE` 内把该剖面全部历史作业按 `op_seq` **重放**到单元层栈
（铺填=追加层段；揭开=从内侧按统一 T 截断各段剩余厚度），再对候选矩形内单元
逐条做条件判定与体积归集；新作业落库后即成为后续事务的历史。合并输出复用
既有 `merge_cells` 行游程 + 纵向合并。体积运算只有整数乘法与求和：

- 铺填：`V = (x1-x0)*(y1-y0)*thickness`（与单元剖分无关，天然精确）；
- 揭开：`Σ 揭除段厚 × 单元面积`，块内所有单位位置同值，不枚举毫米；
- 坐标 10¹² mm 量级、体积 10¹⁸ mm³ 量级均由 Python 任意精度整数计算；持久化
  余额/单据体积受 SQLite 64 位整数上限保护（批次初始体积登记时即校验
  ≤ 2⁶³−1，守恒恒等式保证单笔作业体积不超过批次初始量）。

`test_backfill.py` 中的 `TestBackfillKernel` 用**独立的逐单位格朴素 oracle**
（坐标域 4–8 mm、厚度 1–4 mm，直接维护每个毫米格的层栈）生成 250 组随机
合法作业序列（铺隔离/铺填料/多种合法揭开/清零），逐单元比对压缩内核的层栈
签名与分批次体积，全部一致。

### 新端点一览

所有新 `POST` 同样遵守「写请求必须带 `req_id`、同号同内容回放原响应、
同号异内容 409、拒绝结果也持久化回放」的既有约定；写事务均为
`BEGIN IMMEDIATE` + `SAVEPOINT biz_action`，业务拒绝回滚业务写入但保留幂等
拒绝回执。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/backfill/batches` | 库管登记料库批号 `{batch_id, purpose, initial_volume_mm3, reusable, note?}`；批号重复 409 |
| GET | `/api/backfill/batches` | 全部批次余额（可用/现场/报废）+ 守恒与总计 |
| GET | `/api/backfill/batches/<batch_id>` | 单批次台账 + 逐笔余额变动 `movements` |
| POST | `/api/backfill/placements` | 办理铺填 `{profile_id, batch_id, rect, thickness_mm, note?}`（别名 `/api/backfill/place`） |
| POST | `/api/backfill/uncovers` | 办理揭开 `{profile_id, rect, retain_thickness_mm, note?}`（别名 `/api/backfill/uncover`；也接受 `retain_thickness/target_thickness_mm/keep_thickness_mm`） |
| GET | `/api/backfill/query?profile_id=<id>&x0=&y0=&x1=&y1=` | 领班按矩形查当前层状分区（坐标缺省=全剖面）；剖面作用域别名 `GET /api/profiles/<id>/backfill[?rect]` |
| GET | `/api/backfill/operations?profile_id=<id>` | 作业列表（按剖面 `op_seq` 或全局时间）；别名 `GET /api/profiles/<id>/backfill/operations` |
| GET | `/api/backfill/operations/<op_id>` | 按作业编号查不可变单据（铺料用量 / 揭开退库报废明细）；别名 `GET /api/profiles/<id>/backfill/operations/<op_id>` |

作业编号形如 `BF-<32 位 hex>`，剖面内 `op_seq` 单调；成功响应 `201`。

### 调用示例（curl）

```bash
BASE=http://127.0.0.1:8765
PY=python3
rid() { $PY -c 'import uuid;print(uuid.uuid4().hex)'; }

# 前置：建好剖面 P1、同批次左右核验影像与剥取回执（见前文「典型调用序列」）。

# 1) 库管登记批号：隔离料（可复用）与填料（不可复用）
curl -s -X POST $BASE/api/backfill/batches -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "batch_id": "ISO-01", "purpose": "isolation",
  "initial_volume_mm3": 1000000, "reusable": true}'
curl -s -X POST $BASE/api/backfill/batches -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "batch_id": "FILL-X", "purpose": "fill",
  "initial_volume_mm3": 1000000, "reusable": false}'

# 2) 铺 10mm 隔离层（矩形 200×200 -> 一次扣 400000 mm³）
curl -s -X POST $BASE/api/backfill/placements -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1", "batch_id": "ISO-01",
  "rect": {"x0":0,"y0":0,"x1":200,"y1":200}, "thickness_mm": 10}'

# 3) 其上铺 3mm 可复用填料、7mm 一次性填料（两次调用，同矩形紧贴表面）
curl -s -X POST $BASE/api/backfill/placements -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1", "batch_id": "FILL-RE",
  "rect": {"x0":0,"y0":0,"x1":200,"y1":200}, "thickness_mm": 3}'
curl -s -X POST $BASE/api/backfill/placements -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1", "batch_id": "FILL-X",
  "rect": {"x0":0,"y0":0,"x1":200,"y1":200}, "thickness_mm": 7}'

# 4) 领班查该矩形当前从内到外：ISO-01@10 -> FILL-RE@3 -> FILL-X@7（总厚 20）
curl -s "$BASE/api/backfill/query?profile_id=P1&x0=0&y0=0&x1=200&y1=200" | $PY -m json.tool

# 5) 揭开到统一保留 12mm：ISO 完整保留；揭 FILL-RE 1mm=40000（退回）、
#    FILL-X 7mm=280000（报废），共 320000 mm³
curl -s -X POST $BASE/api/backfill/uncovers -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1",
  "rect": {"x0":0,"y0":0,"x1":200,"y1":200}, "retain_thickness_mm": 12}' | $PY -m json.tool

# 6) 切薄隔离层（保留 5 < 隔离厚 10）-> 422 整笔拒绝
curl -s -X POST $BASE/api/backfill/uncovers -H 'Content-Type: application/json' -d '{
  "req_id": "'$(rid)'", "profile_id": "P1",
  "rect": {"x0":0,"y0":0,"x1":200,"y1":200}, "retain_thickness_mm": 5}'

# 7) 按作业编号查单据；库管查台账
curl -s $BASE/api/backfill/operations/<BF_OP_ID> | $PY -m json.tool
curl -s $BASE/api/backfill/batches | $PY -m json.tool
curl -s $BASE/api/backfill/batches/FILL-X | $PY -m json.tool
```

Python 完整可运行走查（含全部断言、拒绝明细与幂等重试）：

```bash
python3 examples/backfill_workflow.py --base-url http://127.0.0.1:8765
# 或 curl 端到端脚本：
bash examples/backfill_demo.sh http://127.0.0.1:8765
```

成功揭开响应（节选）：

```json
{
  "operation": {
    "op_id": "BF-9f3c…", "profile_id": "P1", "op_seq": 4, "kind": "uncover",
    "rect": {"x0": 0, "y0": 0, "x1": 200, "y1": 200},
    "retain_thickness_mm": 12, "total_removed_volume_mm3": 320000,
    "crossed_receipt_ids": ["RCP-…"],
    "batch_details": [
      {"seq": 1, "batch_id": "FILL-RE", "purpose": "fill", "reusable": true,
       "removed_volume_mm3": 40000, "disposition": "returned_reusable",
       "returned_volume_mm3": 40000, "scrapped_volume_mm3": 0},
      {"seq": 2, "batch_id": "FILL-X", "purpose": "fill", "reusable": false,
       "removed_volume_mm3": 280000, "disposition": "scrapped",
       "returned_volume_mm3": 0, "scrapped_volume_mm3": 280000}
    ],
    "removed_regions": [{"rect": {"x0":0,"y0":0,"x1":200,"y1":200},
                         "removed_volume_by_batch_mm3": {"FILL-RE": 40000, "FILL-X": 280000}}],
    "regions_after": [{"rect": {"x0":0,"y0":0,"x1":200,"y1":200},
                       "total_thickness_mm": 12,
                       "layers": [{"seq":1,"batch_id":"ISO-01","purpose":"isolation","thickness_mm":10},
                                  {"seq":2,"batch_id":"FILL-RE","purpose":"fill","thickness_mm":2}]}],
    "accounting": {"returned_volume_mm3": 40000, "scrapped_volume_mm3": 280000}
  }
}
```

### 新子系统错误码

| HTTP | code | 触发 |
|---|---|---|
| 400 | `invalid_purpose` / `invalid_volume` / `volume_out_of_range` / `invalid_thickness` / `thickness_out_of_range` / `invalid_reusable` / `invalid_field` | 用途/体积/厚度/复用标记非法（浮点、布尔、字符串、非正、超 64 位/厚度上限等） |
| 400 | `rect_outside_profile` / `query_rect_outside_profile` / `missing_field` | 矩形越剖面边界；回填查询缺 `profile_id` |
| 404 | `profile_not_found` / `backfill_batch_not_found` / `backfill_operation_not_found` | 剖面/批次/作业编号不存在 |
| 409 | `backfill_batch_exists` | 批号重复（含已被领用的批号，编号永不复用） |
| 409 | `backfill_batch_volume_insufficient` | 铺填所需体积 > 批次当前可用（details 带 area/thickness/required/available/shortfall） |
| 409 | `request_id_content_mismatch` | 既有幂等规则：同 req_id 不同内容 |
| 422 | `backfill_scope_not_extracted` | 作业矩形未整块落在已剥取区域（details.`outside_regions` 为越界合并子矩形） |
| 422 | `isolation_requires_bare_face` | 隔离料铺填范围内存在非空层栈位置 |
| 422 | `fill_requires_isolation_layer` | 填料铺填范围内存在无完整隔离层位置 |
| 422 | `uncover_retain_exceeds_thickness` | 揭开保留总厚 > 某处原有厚度 |
| 422 | `isolation_layer_cannot_be_split` | 保留厚度会把某点完整隔离层切薄（合法仅 T≥I 或 T=0） |
| 422 | `nothing_to_uncover` | 范围内没有任何材料被实际揭出（全部 H=T，或全域本就裸） |

### 一致性与并发语义

- **现场与料库一起生效**：铺填的层栈追加、批次三余额 UPDATE、作业主表/明细/
  台账插入，以及揭开的层栈截断结果快照、退库/报废余额变动，全部在同一个
  `BEGIN IMMEDIATE` 事务内；校验（几何覆盖、铺设条件、厚度/隔离完整性、
  余量）与落库之间无窗口。任何 `ApiError` 经 `SAVEPOINT biz_action` 回滚
  业务写入，只保留 `write_requests` 中的拒绝回执。
- **并发等价于完整顺序**：SQLite 写锁把所有回填写事务（以及既有全部写接口）
  串行化；后受理者在事务内重放的是此前已提交的全部作业，其判定与余额更新
  必然对应某个总序。`TestBackfillConcurrency` 覆盖：20 笔互不相交铺填并发
  全部成功且现场体积之和精确；12 笔互斥裸矩形争用仅够一笔的批次体积时恰 1
  笔成功、11 笔 `409`；10 笔同块隔离铺填并发恰 1 笔成功、9 笔 `422`；
  5 线程同 `req_id` 并发只产生一个作业与一条幂等记录；14 线程铺填/揭开混合
  压测无 5xx，库内逐批次守恒恒等式与「作业主表总量=明细之和」全部成立。
- **重试沿用编号约定**：客户端用同一 `req_id` + 完全相同的 JSON 语义内容
  重试，原样返回首次的状态码与响应体（含同一 `BF-` 作业编号与余额快照）；
  同号异内容 `409`。Python 示例与测试均演示。
- **重启续办**：全部状态在 SQLite/WAL；`TestBackfillRestart` 以真实子进程
  完成「建现场→登记批次→铺隔离/填料→揭开」后杀进程，同库重启，矩形查询
  分区、批次台账与揭开单据快照逐字节一致，随后继续揭开至 0 并在库内核对
  作业数与退回余额。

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

保护性回填子系统（v1.3 新增；均由 `SCHEMA_SQL` 自动创建，外键开启）：

- `backfill_batches(batch_id PK, purpose CHECK isolation/fill,
  initial_volume_mm3>0, reusable 0/1, available_volume_mm3, on_site_volume_mm3,
  scrapped_volume_mm3, note, req_id, created_at)` —— 全局料库批号台账，
  各剖面共用；三余额列始终满足 `initial = available + on_site + scrapped`
  （服务事务内更新，测试与查询双重核对）。
- `backfill_ops(op_id PK `BF-<hex>`, profile_id FK, op_seq,
  kind CHECK place/uncover, batch_id FK?（place 必填/uncover 为 NULL）,
  x0,y0,x1,y1, thickness_mm?（place>0）, retain_thickness_mm?（uncover≥0）,
  total_volume_mm3>0, crossed_receipts_json, document_json, note, req_id,
  created_at, UNIQUE(profile_id,op_seq) + 两组 CHECK 保证 kind 与字段配套)`
  —— 每笔铺填/揭开一个作业编号；`document_json` 是受理当时的完整不可变快照
  （分区层栈、逐批次用量/退库/报废明细、揭后状态、余额快照），
  `GET /api/backfill/operations/<op_id>` 原样返回。
- `backfill_op_lines(line_id PK AUTOINCREMENT, op_id FK, seq, batch_id FK,
  purpose, volume_mm3>0, disposition CHECK placed/returned_reusable/scrapped,
  UNIQUE(op_id,seq))` —— 作业的逐原批次体积明细：铺填一行 `placed`；揭开
  每批次一行，可复用为 `returned_reusable`、不可复用为 `scrapped`。
- `backfill_ledger(ledger_id PK AUTOINCREMENT, op_id FK, batch_id FK,
  delta_available_mm3, delta_on_site_mm3, delta_scrapped_mm3, created_at,
  UNIQUE(op_id,batch_id))` —— 料库余额带符号变动台账，供
  `GET /api/backfill/batches/<id>` 逐笔追查。

现场当前层栈**不逐格落表**：每次查询/办理都从 `extractions` 与
`backfill_ops` 历史出发，用坐标压缩 + 层栈重放实时计算（与证据/年代子系统
「历史入库、状态实时内核计算」的风格一致）；作业单据保存的是受理时点快照，
二者可互相对账。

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

`test_backfill.py` 共 41 个用例，分 7 组（保护性回填子系统）：

1. `TestBackfillKernel`：压缩网格单元数与坐标尺度无关（10⁷ mm / ±10¹²）、
   内层保留截断手算值，以及 **250 组固定种子随机合法作业序列与独立逐毫米
   朴素 oracle 对拍**（每个压缩单元的层栈签名与覆盖的全部单位格一致、分批次
   体积相等）；
2. `TestBackfillBatchApi`：批次登记/列表/详情/守恒、用途中英文别名、体积与
   reusable 各类非法输入、批号重复（含领用后）409、未知批次/作业 404；
3. `TestBackfillPlaceRules`：铺填成功响应与余额、矩形查询从内到外层序、
   隔离铺在非裸面 422 原子拒绝与同 req 回放、填料无隔离 422、多层堆叠、
   跨多张回执、越界子区面积对账与贴边/恰好包含、越剖面 400、余量不足 409
   明细且无作业、厚度参数校验、幂等与异内容冲突、批次跨剖面共用合计、
   10⁷ mm 坐标 × 10⁴ mm 厚度 = 10¹⁸ mm³ 精确大体积；
4. `TestBackfillUncoverRules`：部分填料揭除的退库/报废体积与揭后栈、
   T=I 完整保留隔离层、T=0 可复用隔离退回/不可复用隔离报废、切隔离 422
   且查询/余额/作业数不变、超厚 422、空揭 422、异构左右栈统一保留、
   混合范围局部失败整笔回滚、揭开幂等/冲突、铺-揭-退料-再铺-全揭全生命周期
   守恒；
5. `TestBackfillQueriesAndLedger`：查询参数校验、批次逐笔台账带符号增量、
   作业列表过滤与不可变单据快照；
6. `TestBackfillConcurrency`：20 笔互不相交铺填全成功且体积和精确、12 笔
   互斥矩形争用仅够一笔的批次恰 1 胜 11 个 409、10 笔同块隔离铺填恰 1 胜
   9 个 422、5 线程同 req_id 单效、14 线程铺/揭混合压测无 5xx 且库内守恒
   与明细总和一致；
7. `TestBackfillRestart`：真实子进程铺填+揭开→杀进程→同库重启，查询分区、
   批次台账、揭开单据快照一致，重启后继续揭开至 0 并落库核对。

一键运行全部 131 个用例：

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
