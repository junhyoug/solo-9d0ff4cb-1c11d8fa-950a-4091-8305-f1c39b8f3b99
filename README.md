# 机房配电检修 · 数据库集群断电演练台（Flask + Docker Compose）

值班员在检修配电支路前，用本页面判断：断开某条支路会不会让三副本数据库集群停服、
连锁跳闸会跳哪些支路、复电按什么顺序合哪些开关、以及什么时候凑齐至少两个就绪副本恢复服务。

- 后端：Python 3.11+/Flask 3，单进程内存演练状态，`threading.RLock` + 单工作线程串行结算，
  保证“慢连锁计算 / 就绪上报 / 多窗口刷新 / 并发分合闸”交错时状态一致。
- 前端：服务端渲染 + 原生表单（无构建、无外部 CDN），少量 JS 用于旧编号填充与计算期自动轮询刷新。
- 启动：Docker Compose（见下），也可直接 `python app.py`。

---

## 1. 用 Docker Compose 启动

```bash
cd <仓库目录>
docker compose up --build -d          # Compose v2；或 docker-compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f                # 内置 healthcheck：GET /healthz
docker compose down
```

仓库同时提供 `compose.yaml` 与等价的 `docker-compose.yml`，兼容 v2 / v1 命名习惯。
容器固定 `gunicorn --workers 1 --threads 8`：演练状态在进程内存中，多 worker 会各持一份状态，
因此必须单 worker（多线程足以应对多人/并发上报）。

不用 Docker 时：

```bash
python3 -m pip install -r requirements.txt
python3 app.py                        # http://127.0.0.1:8000 ，等价于 flask run
# 或： gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 app:app
```

---

## 2. 内置样例与推荐演练剧本（网页复现连锁跳闸 + 旧编号拒报）

页面顶部可在两个教案间切换，并有“复位演练”。初始为健康基线：三服务器均有电、启动编号 `#1`、
三副本就绪、绿色“集群可用”。

### 样例一（默认）· 交叉双路：同轮双跳 + 次轮连锁

单机整机功耗 **1000 W**，双电源交叉挂在 4 条支路，每条支路都标明功率上限：

| 支路 | 上限 | 供电馈线 |
|---|---:|---|
| **WL1** A列母线支路 | **2200 W** | db-1 电源1、db-2 电源1 |
| **WL2** 机柜1 B路 | **750 W** | db-1 电源2 |
| **WL3** 跨接支路 | **1000 W** | db-2 电源2、db-3 电源1 |
| **WL4** 机柜3 B路 | **750 W** | db-3 电源2 |

网页操作与预期：

1. 在 **WL1** 卡片点“断开 WL1”。
2. “本次操作 · 每轮跳闸支路”显示：
   - **第 1 轮 · 同时跳闸：`WL2`（1000W > 750W）、`WL3`（1500W > 1000W）**；
   - 按剩余支路重算后 **第 2 轮：`WL4`（1000W > 750W）**。
   - 三服务器“两路都断”全部掉电，就绪标记清空，顶部红色“数据库集群不可用（就绪副本不足 2 个）”。
3. 掉电期间直接给 db-1“确认就绪” → 红色记录“服务器当前掉电…不予接受”。
4. 复电到法定多数：合 **WL1**（db-1/db-2 满载共 2000W ≤ 2200W，不跳），再合 **WL2**（500W ≤ 750W）。
   db-1/db-2 卡片显示 **`#2` 启动编号**和“复电后的新启动编号”徽标；db-3 仍掉电、编号保持 `#1`。
5. 在 db-1 卡片点 **“用旧编号试报”**（或把输入框改成 `1` 再确认）：
   上报携带旧启动编号 `#1`，页面和“就绪上报校验记录”给出
   **“启动编号 #1 已失效：当前启动编号为 #2，只接受当前编号的就绪上报”**，该副本不会就绪。
6. 输入当前编号 `2` 后“确认就绪”：1/3 就绪时集群仍不可用；给 db-2 也用 `2` 报就绪，
   **2/3 → 顶部变绿“数据库集群可用（至少 2 副本就绪）”**。
7. （可选）完整恢复 db-3：勾选 **WL3、WL4**，点右上角 **“同时合闸勾选支路”**。
   两条并列合下后 db-3 双路各摊 500W，不再跳闸，db-3 启动编号变为 `#2`，确认后 3/3。
   注意：单独合 WL3 会因 `db-2 半载 500W + db-3 满载 1000W = 1500W > 1000W` 立即再次跳闸
   （页面会如实显示这次“合闸后再跳”的轮次）；单独合 WL4 也会因 1000W > 750W 跳开。

### 样例二 · 共母线链式：两轮连锁 + 纯顺序完整复电

WL1（2000W，带三台电源1）、WL2（3000W，带 db-1/db-2 电源2）、WL3（500W，带 db-3 电源2）。

- 断开 **WL2** → 第 1 轮 **WL1**（2500W > 2000W）→ 第 2 轮 **WL3**（1000W > 500W）。
- 逐条手动合闸 **WL2 → WL1 → WL3**，每一步都不超载，三台全部复电并得到新启动编号 `#2`。

两个教案都可随时“复位演练”。

---

## 3. 模型与实现说明

### 3.1 负载分摊（`power_model.py: compute_loads`）

对每台双路服务器，设当前有 `k` 条馈线支路处于合闸：

- `k = 2`：每条支路分摊 `P / 2`（双路平分整机功耗）；
- `k = 1`：该支路承担 `P / 1 = P`（只剩一路承担全部功耗）；
- `k = 0`：服务器掉电，不取流。

支路负载 = 所有挂在它上面且有电分摊的服务器份额之和。

### 3.2 连锁跳闸（`power_model.py: run_cascade`）

每轮基于当前合闸支路计算全部负载，挑出所有 `负载 > 功率上限`（严格大于；恰好等于上限算满载不跳）
的支路，**作为同一轮一次性全部移除（同时跳闸）**，再对剩余支路重算；重复直到没有超载。
每轮记录支路编号、跳闸瞬间负载与上限，供页面按轮展示。跳闸后没有任何自动重合逻辑，
只能由值班员手动“合闸”；若合闸后仍超载，会再次进入同一套轮次算法并可能再跳。

### 3.3 掉电、启动编号与就绪校验

- 只有当服务器的两条馈线都断开（`k=0`）时才判定掉电；单路断开/恢复不重启、启动编号不变、已就绪状态保留。
- 状态在一次操作前后做稳定态对比：`有电 → 无电` 时清空就绪标记；`无电 → 有电` 时
  **`boot_no += 1`（复电后的新启动编号）**并要求重新确认就绪。
- `POST /api/replicas/<id>/ready` 仅当 ① 服务器当前有电 ② 上报的 `boot_no` 等于当前启动编号
  才接受；否则返回 `409`，错误码分别为 `unpowered` / `stale_boot`，并在页面留痕。
- 集群可用条件唯一：**已接受的就绪副本数 ≥ 2**。
- 所有状态读取/变更都在同一把 `RLock` 内完成，交错并发下不会出现“旧编号被接受 / 就绪但掉电”。

### 3.4 异步串行结算：慢计算不阻塞首页与上报

连锁跳闸是一笔可能耗时的计算，本工具把它做成**后台串行作业**（`drill_runner.DrillRunner`）：

- **受理即返回**：分合闸 POST 在锁内只做参数校验、对当前已生效状态拍“起算快照”并入队，
  立即返回 `202` 与作业 `id`；真正的逐轮跳闸计算在单工作线程、**锁外**执行。
  因此计算期间另一个窗口 `GET /`、`GET /api/state`、就绪上报都能即时响应。
- **每笔从最近一次成功结算后的状态起算**：工作线程取出作业时才调用
  `Drill.plan_settlement()` 对当前已生效的合闸集合/供电状态拍快照（`SettlementPlan`），
  随后 `execute_settlement()` 纯函数式计算、`commit_settlement()` 回锁一次性提交。
  并发分合闸天然 FIFO 排队，后一笔基于前一笔生效后的状态计算，逐轮跳闸规则不变。
- **首页只展示同一份已生效状态**：`view()` 在一次加锁内同时产出支路、副本、操作记录、
  上报记录与作业列表，计算未完成时不会出现“支路已变、记录未更”的撕裂视图；
  排队/计算中的作业单独显示在“分合闸结算任务”卡片，JS 每秒轮询 `/api/state`，
  作业全部到终态后整页刷新（禁用 JS 时手动刷新即可，表单流程不依赖 JS）。
- **就绪上报按受理时状态判定**：`confirm_ready` 只看受理瞬间的供电状态与启动编号，
  与是否有计算在跑无关。结算成功时：仍有电的副本**保留**计算期间确认的就绪，
  掉电的副本**清除**就绪（上报记录本身保留）。
- **计算失败**：作业标记 `failed` 并给出中文提示，**不提交任何状态变更**——支路与跳闸
  记录保持原样，计算期间接受的就绪上报仍然有效；失败的只是这一笔，后续操作照常受理。
- **复位作废旧作业**：复位/换样例递增 epoch，队列中的作业置 `cancelled`，正在计算中的
  作业回锁提交时发现 epoch 变化即丢弃结果，避免跨复位的过期写入。

故障注入（仅用于演练/测试，默认关闭，不改变 JSON API 形态）：

| 环境变量 | 作用 |
|---|---|
| `POWER_DRILL_CASCADE_DELAY` | 每笔连锁计算前 sleep 的秒数，模拟慢计算（如 `0.4`） |
| `POWER_DRILL_FAIL_TARGET` | 目标支路编号命中时，该笔分合闸的计算必然失败（如 `WL3`） |

### 3.5 页面与接口

- `GET /`：服务端渲染的演练台（支路配电盘 + 功率条、副本卡片、每轮跳闸时间线、上报校验记录）。
- 浏览器表单走 `/ui/...`，flash + PRG 重定向，**禁用 JS 也能完整演练**；
  “用旧编号试报”是一个 `name=mode value=stale` 的提交按钮，服务端故意取 `当前编号-1`。
- JSON API（分合闸为异步受理，HTTP 语义见下）：

```text
GET  /api/state                       # 同一份已生效状态快照 + jobs 作业列表
POST /api/reset                      {"sample":"cross|chain"}
POST /api/branches/<WL>/disconnect   # -> 202 {"accepted":true,"job":{...},"state":{...}}
POST /api/branches/<WL>/close        # -> 202，同上
GET  /api/jobs/<job_id>              # 轮询作业：queued|computing|settled|failed|cancelled
POST /api/branches/close-many        {"ids":["WL3","WL4"]} -> 202
POST /api/replicas/<db>/ready        {"boot_no":2} 或 {"stale":true} -> 200/409
GET  /healthz
```

分合闸受理返回 **202 Accepted**（未知支路仍为 404），计算完成后：

- 成功：作业 `status="settled"`，`operation.rounds` 即逐轮跳闸结果，并已写入已生效状态；
- 失败：作业 `status="failed"`，`error` 为中文原因，已生效状态不变；
- 复位：未决作业 `status="cancelled"`。

curl 复测（含轮询与慢/失败注入）：

```bash
# 普通连锁：受理 202，再轮询作业到 settled
curl -s -X POST localhost:8000/api/branches/WL1/disconnect
curl -s localhost:8000/api/jobs/1
# 就绪校验仍按受理时编号：旧编号 409
curl -i -X POST localhost:8000/api/replicas/db-1/ready \
     -H 'Content-Type: application/json' -d '{"boot_no":1}'
# HTTP/1.1 409 CONFLICT  "code":"stale_boot","current_boot_no":2

# 慢计算与计算失败注入（启动服务时）：
#   POWER_DRILL_CASCADE_DELAY=0.4 POWER_DRILL_FAIL_TARGET=WL3 \
#   gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 8 app:app
```

---

## 4. 交付前实测结果（本仓库内真实执行）

执行环境：Debian 12 / Python 3.11.2；**该沙箱没有 docker CLI/daemon**，因此 Compose 的实际
`build/up` 无法在此执行（见“余项”）。改用与镜像完全相同的依赖版本与
`gunicorn --workers 1 --threads 8 app:app` 启动命令做了真机验证。

1. **单元 + HTTP + 异步测试：26/26 通过**（`python -m unittest discover -s tests`）。
   在原有 19 个规则/HTTP/并发用例之外，新增 `AsyncSettlementTests` 7 个用例，覆盖：
   慢计算不阻塞 `view()` 与就绪上报、计算期间接受的就绪在“持续有电时保留 / 掉电时清除”、
   计算失败后支路与跳闸记录原样且期间上报仍有效、排队作业从最近一次成功结算状态起算、
   复位作废未决作业并防止过期提交、`view()` 单一快照一致性。

   ```text
   Ran 26 tests in 3.1s
   OK
   ```

2. **对 gunicorn 实跑服务的标准端到端：36/36 通过**
   （`python3 scripts/e2e_check.py http://127.0.0.1:8000`，仅用标准库）：
   分合闸受理均为 `202`，轮询 `/api/jobs/<id>` 到 `settled` 后逐轮跳闸、
   掉电/旧编号 409、法定人数恢复、并列合闸、页面含“分合闸结算任务/已结算生效”等全部通过。

3. **慢计算 × 就绪上报交错 × 计算失败专项：28/28 通过**
   （`python3 scripts/e2e_async_check.py`，脚本自起注入
   `POWER_DRILL_CASCADE_DELAY=0.4`、`POWER_DRILL_FAIL_TARGET=WL3` 的 gunicorn）：

   ```text
   ✅ 计算期间 GET /api/state 立即可用（不被慢计算阻塞）
   ✅ 计算期间首页展示已生效旧状态（WL2 仍合闸）且可见未决作业
   ✅ 计算期间就绪上报按受理时供电状态/编号判定并接受
   ✅ 持续有电的副本保留计算期间确认的就绪
   ✅ 掉电副本在结算时清除就绪，但当时接受的上报记录仍保留
   ✅ 两笔并发分合闸排队，第二笔基于第一笔生效后的状态起算
   ✅ 计算失败：作业 failed 带中文提示，WL3 仍合闸、不新增操作记录、期间上报仍有效
   ✅ 失败后后续分合闸不受影响；首页出现“计算失败 · 状态未变”徽标
   全部 28 项异步实测通过
   ```

4. **并发压力实测**：10 线程 × 80 次混合“分合闸/随机编号上报/查询/偶发复位”（约 800 次操作，
   每笔注入 0.05s 慢计算），全程 `errors=[]`，每条 `view()` 都满足
   “就绪必有电、ready_boot_no=boot_no、ready_count 与集群可用判定自洽”，
   结束后无未决作业、历史与上报分别截断在 30/20 条。

5. **网页表单契约（urlencoded + Cookie/flash）curl 复测**：
   - `POST /ui/branches/WL1/disconnect` 返回 `302 → /#drill-top`，跟随重定向后页面含
     flash `已受理…`、`分合闸结算任务`、`已结算生效` 与 `第 1 轮 · 同时跳闸`；
   - 表单就绪上报返回 302，渲染页含 `校验通过` / `副本已确认就绪`；
   - 边界码：未知支路 `404`、空 `ids` `400`、未知作业 `404`、未知副本 `404`；
   - 静态资源 `style.css`、`app.js` 均 `200`。

6. **交付物校验**：`compose.yaml` 与 `docker-compose.yml` 经 PyYAML 解析且内容完全等价，
   端口 `8000:8000`、build context `.`、healthcheck 齐全；全新目录
   `pip install -r requirements.txt` 解析安装 `Flask 3.1.3 / gunicorn 23.0.0`；
   并用 Dockerfile 同款 gunicorn 命令实跑通过上述全部检查。

---

## 5. 余项与已知限制（如实说明）

1. **未在本沙箱真正执行 `docker compose up --build`**：环境中没有 docker 可执行文件与
   `/var/run/docker.sock`。已完成 Compose YAML 合法性与等价性校验、依赖全新安装、
   以及用 Dockerfile 同款 gunicorn 命令实跑全部测试；首次在带 Docker 的机器上仍建议实际
   `--build` 一次确认基础镜像拉取。复现慢计算/失败注入可在 compose 的 `environment:` 加
   `POWER_DRILL_CASCADE_DELAY` / `POWER_DRILL_FAIL_TARGET`（默认不设即无延迟、无失败）。
2. **未做真实浏览器像素级截图**：环境无 Chromium/Playwright；已通过真实 HTTP 服务 +
   服务端渲染 HTML 的关键串断言、表单 302/Cookie 流程、以及轮询接口验证页面行为，
   JS 自动刷新逻辑为标准 `fetch + setInterval`，禁用 JS 时手动刷新仍可完整演练。
3. **状态为进程内存态，且分合闸为单线程串行**：容器重启或 `docker compose restart` 后回到
   初始健康基线；未接数据库/卷持久化，也没有多副本部署与鉴权——定位是内网单人/小班演练工具。
   若要横向扩多 worker，需要把 `Drill` 状态与作业队列外置（Redis/DB）或保持粘性单 worker。
4. **模型采用稳态额定功耗**：不模拟上电浪涌、UPS/STS 切换时延与机柜散热；
   “合闸后同一轮即跳开”的瞬时上电不计入启动编号，只在稳定的“无电→有电”跳变时发新编号。
5. **样例一 db-3 是刻意的教学约束**：因其两条支路上限分别低于单路满载，顺序单合无法恢复，
   必须 WL3/WL4 并列合闸（页面支持）或检修后更换/增容开关；样例二提供纯顺序全恢复路径。
6. 容量恰好等于上限按“满载但不跳”处理（严格 `>` 才算超载）；若现场规程要求达到额定值即告警/跳闸，
   把 `power_model.py` 中比较改为 `>=` 并同步样例容量即可，测试中有明确用例可调整。
7. 作业历史在内存中保留最近 30 条（`JOB_LIMIT`），操作/上报记录分别保留 30/20 条；
   长时间演练如需更长留存应外置存储。

---

## 6. 目录结构

```text
app.py                 # Flask 路由 / JSON API(202 受理) / 表单 PRG
drill_runner.py        # 异步串行结算：FIFO 作业队列 + 单工作线程 + 锁外慢计算 + 失败/复位处理
power_model.py         # 负载分摊、同轮同时跳闸算法、Drill 状态机（plan/execute/commit 三步）与视图
samples.py             # 两个内置三副本双路供电样例（容量与黄金路径）
templates/index.html   # 演练台页面（含“分合闸结算任务”卡片）
static/style.css       # 样式
static/app.js          # 旧编号填充 + 计算期每秒轮询/到终态整页刷新（无 JS 也可完整操作）
tests/test_drill.py    # 26 个 unittest（规则 + HTTP + 并发交错 + 异步结算专项）
scripts/e2e_check.py        # 对运行中服务的 36 项标准端到端复测（标准库，含作业轮询）
scripts/e2e_async_check.py  # 慢计算×就绪交错/排队/计算失败的 28 项专项复测（可自起注入服务）
Dockerfile             # python:3.12-slim + gunicorn 单 worker
compose.yaml           # Docker Compose v2
docker-compose.yml     # 等价的 v1 文件名
requirements.txt       # Flask==3.1.3, gunicorn==23.0.0
```
