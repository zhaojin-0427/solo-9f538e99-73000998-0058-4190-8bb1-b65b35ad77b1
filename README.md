# 版房活字排印调度（FastAPI + SQLite）

模拟活字版房的排印调度：版房活字数不足以同时排完整册，系统告诉印工
**哪些页现在能排**、退样后**待重印页能否开印**，并保证并发锁版绝不超领活字。
退样校样还可逐笔确认**勘误**：区间按该次实印正文的 Unicode 码位定位，
多笔勘误互不平移坐标、重叠即拒；留版页按差额当场领还活字，缺字整笔回滚。

## 领域规则（对应题面）

| 题面要求 | 实现 |
| --- | --- |
| 只排同一字号 | 库存按「字」记枚数，不区分字号（调用方保证来稿同字号） |
| 空白不占字 | 建页时以 `str.isspace` 逐字剔除，仅统计实义字符，响应返回 `blank_excluded`；勘误合成稿重新统计需字时同样剔除 |
| 锁版一次领齐，重字按出现次数领 | 整页 `need` 同时满足才锁，任一字不足整页不锁（`app/service.py::_draw_sorts`） |
| 两页并发也不能超领 | 写事务一律 `BEGIN IMMEDIATE`，SQLite 库级写锁串行化，后到者在同事务内复查余量 |
| 拆版归字时机二选一 | `RETURN_SORTS_ON`：`print_complete`（默认，印成即拆版归字）/ `inspection_pass`（抽检通过才拆版） |
| 退样有版用原版重印 | 重印先查 `lockups`：版在则 `reuse_existing_form`，不领新字 |
| 拆过就重新领字，缺字则等 | 版不在则按 `need` 重领；不足返回 409 `waiting_for_sorts` 并附缺字表，其他在版页照印 |
| 重印另开印次，回报带印次 | 每页 `run_no` 递增；印成/抽检都必须带 `run_no` |
| 旧回报不得动当前版或再次归字 | 印次状态机校验：非 `printing` 拒收印成、非 `printed` 拒收抽检，归字只随当前有效回报发生一次 |
| SQLite 保存锁版和印次，重启接着办 | 全部状态落盘；建表 `IF NOT EXISTS`，重启后接口照常工作 |
| 勘误只受理最近一次退样且未开新印次的校样 | 以 `inspection_rejected` 流水自增 id 定退样先后，跳过已重印（页回到 `set`、有更新印次）者，取仍 `rejected` 的最新一笔；请求页号/印次不匹配 → 409 `errata_only_latest_returned` 并回带当前受理对象；无则 409 `errata_proof_not_eligible`（`GET /errata/current` 可查） |
| 区间按实印正文 Unicode 字符定位 | 坐标为 Python 码位下标（与 UTF-8 字节、UTF-16 单元无关），从 0 起、含空白、左闭右开 `[start,end)`、`end>start`（否则 422）；越界 409 `errata_range_out_of_bounds`；替换文字可为空串（删除） |
| 前笔增删，后笔仍按原位置合成 | 每笔都锚定 `run_texts` 中该印次**开印时正文快照**；合成时在原始锚文本上按全部区间排序拼接，绝不按改后字符串平移 |
| 与已确认区间重叠指出冲突并拒收 | 半开相交判定 `start<old_end and old_start<end` → 409 `errata_interval_overlap`，`detail.conflicts` 列出每笔冲突记录的 seq/区间/重叠段；相邻区间合法 |
| 留版页按改后需字与现版用字差额领还 | `lockup_sorts` 即现版用字；逐字 `Δ=新需字−现版用字`，正差领字（`held+=Δ`、版量同步），负差还字；回包 `drawn`/`returned`/`sorts_adjustment` 列本次实际枚数 |
| 缺字回缺字表、整笔退回 | 领字差额先查余量；不足 → 409 `errata_shortage` 附 `shortages`；所有写操作在同一事务内、校验在前，抛错即回滚：合成正文、`page_sorts`、`lockup_sorts`、`sorts.held`、`errata` 记录、确认事件全不改 |
| 拆过版的页只更新正文和需字 | 无 `lockups` 时勘误仅重写 `pages.body` 与 `page_sorts`，不动库存；后续 `/reprint` 按新需字 `_draw_sorts` |
| `/runs` 可查各印次开印时正文；旧库旧印次适用 | 新印次开印即写 `run_texts` 快照；`init_db` 对旧库按 `pages.body` 回填全部旧印次（基线版从不改稿，故即当时实印正文） |
| 重启后可继续确认勘误 | 勘误记录与快照均落 SQLite；新进程 `init_db` 建表/回填后凭库内状态继续 |

### 页/印次状态机

- 页：`set` →（报印成）`printed_out` →（抽检）`approved` 或 `rejected`；
  `rejected` 重印开印后回到 `set`。
- 印次：`printing` → `printed` → `approved` / `rejected`。重印是**新印次**，旧印次定格不变。
- 勘误是退样态（`rejected`）下、重印之前的附加动作：确认勘误**不改页/印次状态**，
  只合成新待印稿并（留版时）当场调字；勘误笔数与记录独立落 `errata` 表。

### 勘误确认怎么用（/docs 的「勘误」分组）

1. 先走通退样：`POST /pages` 建稿 → `POST /pages/{id}/lock` →
   `POST /pages/{id}/printed`（带 `run_no`）→ `POST /pages/{id}/inspection`
   （`{"run_no":1,"ok":false,...}`）。
2. `GET /errata/current` 看当前唯一可受理的校样及其 `anchor_body`（该印次实印正文）。
3. 逐笔 `POST /errata`：

   ```json
   {"page_id":"p1","run_no":1,"start":3,"end":4,"replacement":"甲甲"}
   ```

   - `start/end` 是**原实印正文**的 Unicode 码位下标（从 0 起，含空白，左闭右开，非空）；
   - `replacement` 省略或为 `""` 即删除该区间；
   - 第 2 笔即使第 1 笔已增删文字，坐标仍照原始正文填写——服务端始终用
     `run_texts` 快照 + 全部区间重新拼接合成稿。
4. 成功回包关键字段：`synthesized_body`（合成待印稿）、`needs`（改后需字）、
   `form_mode`（`retain_form` / `split_form`）、`drawn` 与 `returned`
   （本次实际领/还各字枚数）、`sorts_adjustment`（含带符号 `delta`）。
5. 全部勘误确认完再 `POST /pages/{id}/reprint`：留版页 `reuse_existing_form`
   （字已在勘误时按差额领还到位），拆版页 `redraw_sorts`（按新稿需字领字，缺字仍 409 等待）。

留版领还只在 `RETURN_SORTS_ON=inspection_pass`（退样时版未拆）时发生；
默认 `print_complete` 下退样页均已拆版，勘误走「只更新正文和需字」分支。
两种分支都由库内 `lockups` 是否存在自动判定，不依赖环境变量。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可在 Swagger UI 上逐项演示
```

SQLite 文件存于命名卷 `printshop-data`（容器内 `/data/printshop.db`）。
切换归字时机：改 `docker-compose.yml` 的 `RETURN_SORTS_ON` 后重启容器。

本地无 Docker 时：

```bash
pip install -r requirements.txt
PRINT_DB_PATH=./printshop.db uvicorn app.main:app --reload
```

## 接口

| 方法 路径 | 说明 |
| --- | --- |
| `POST /sorts` | 登记/增补各字活字枚数（不得调到低于已锁存量） |
| `POST /pages` | 登记页正文，逐字统计需字、剥离空白 |
| `GET /pages/lockable` | **现在可排的页**，附每页缺字表 |
| `POST /pages/{id}/lock` | 锁版：一次领齐并开第 1 印次 |
| `POST /pages/{id}/printed` | 报印成，body 带 `run_no` |
| `POST /pages/{id}/inspection` | 报抽检 `{run_no, ok, reason?}` |
| `GET /reprints` | **待重印页能否开印**（有版/缺字一目了然） |
| `POST /pages/{id}/reprint` | 请印重印，另开印次；缺字 409 等待 |
| `POST /errata` | **确认一笔勘误** `{page_id,run_no,start,end,replacement?}`；重叠/越界/资格/缺字分别 409。等价嵌套写法 `POST /pages/{page_id}/errata`（body 不带 `page_id`） |
| `GET /errata/current` | 当前可受理勘误的校样（页号/印次/实印正文/笔数），无则 `eligible:null` |
| `GET /errata?page_id=` | 已确认勘误记录（原片段、合成稿、领还明细） |
| `GET /status` | 总览：库存、页状态/当前稿 `body`/勘误数/需字、可排页、重印就绪度、印次、当前勘误对象 |
| `GET /runs?page_id=` | 印次清单；每条带 `body`＝**该印次开印时正文快照**（旧库印次自动回填） |
| `GET /events` | 流水审计（锁版/领字/归字/抽检/重印/勘误确认） |
| `POST /admin/reset` | 演示清场 |

错误统一为 `{error, code, detail}`，业务冲突 HTTP 409、资料缺失 404、入参 422。
勘误相关错误码：`errata_only_latest_returned`（非最近可受理校样，detail 带 `eligible`）、
`errata_proof_not_eligible`（无退样待勘误校样）、`errata_range_out_of_bounds`、
`errata_interval_overlap`（detail.conflicts 列冲突笔）、`errata_shortage`（detail.shortages 缺字表，整笔回滚）。

## 演示与自测

```bash
docker compose up --build        # 启动后打开 http://localhost:8000/docs
bash scripts/demo.sh              # 基线完整剧本（争字→退样→缺字等待→重印→迟报拒收）
bash scripts/demo_errata.sh       # 勘误剧本：变长定位→空白删除→冲突拒收→/runs 快照→按新稿重印
# 另有 inspection_pass 服务（如本地 8011）时：
INSPECT_BASE=http://localhost:8011 bash scripts/demo_errata.sh   # 追加留版领还 + 缺字退回现场
pytest                            # 22 个用例：原 10 个流程/并发/策略/重启 + 勘误 12 个
```

勘误专项测试 `tests/test_errata.py` 覆盖题面点名的三项自测：

- **前笔变长**：`test_later_errata_uses_original_coordinates_after_earlier_growth`
  （[3,4) 甲→甲甲 后，第 2 笔仍按原坐标 [4,5) 命中乙；含删空白、重印快照与领字）；
- **区间冲突**：`test_overlapping_interval_rejected_with_conflict_detail`
  （409 `errata_interval_overlap`，回带冲突 seq 与重叠段，冲突笔不落记录；相邻区间合法）；
- **留版缺字退回**：`test_retained_form_shortage_rolls_back_everything`
  （inspection_pass 下 409 `errata_shortage` + `{甲:1}`，并直连 SQLite 核对
  `errata/page_sorts/lockup_sorts/sorts/events` 全部未改；另测“还字+领新字”差额一并回滚）。

其余覆盖：留版差额领/还双向（`test_retained_form_reconciles_draw_and_return_by_delta`）、
越界与 422、资格闸门（多个退样页只受理最新者、最新者重印后顺延）、无退样 409/404、
重启续办、**基线版旧 SQLite 库迁移回填旧印次正文并继续勘误**、并发同区间仅一笔成功、
Unicode 码位（含 😀 非 BMP 字符）下标。

## 本次交付实测与待补项

已在本沙箱实测（Python 3.11 虚拟环境 + 锁定依赖，与 Dockerfile 同一套
`requirements.txt` 版本）：

- `pytest`：**22 passed**（原有 10 个用例无回归，勘误专项 12 个）；`python -m compileall app tests scripts` 通过。
- 以 `uvicorn app.main:app` 实起服务（默认 `print_complete` :8000、`inspection_pass` :8011、
  以及指向基线代码造的旧库 `/tmp/tooling/olddata/printshop.db` 的 :8002），用 curl 跑通
  `scripts/demo_errata.sh`（含 `INSPECT_BASE` 留版段落）与原 `scripts/demo.sh`，
  关键回包/状态码均符合预期；旧库升级后 `run_texts` 回填两条旧印次正文，
  杀掉进程重启同一库后勘误记录仍在、可继续确认第 2 笔。
- `/docs` 与 `/openapi.json` 正常，「勘误」分组四个路径（`POST /errata`、
  `POST /pages/{page_id}/errata`、`GET /errata/current`、`GET /errata`）及
  `ErrataIn`/`ErrataPageIn` 模型均已生成。

待补/受限项（如实说明）：

- 本沙箱内**没有 Docker CLI 也没有 `/var/run/docker.sock`/容器运行时**，
  因此未能在此实际执行 `docker compose up --build`；Compose YAML 已做语法校验，
  Dockerfile 未改依赖与启动命令，容器内等价启动方式（同版本依赖 + `uvicorn app.main:app`）
  已在本地实跑验证。请在有 Docker 的环境按文首命令做一次容器冒烟。
- 坐标按 **Unicode 码位** 计（Python `str` 下标）；若未来来稿含组合字素簇
  （如带附加符号的单字、ZWJ emoji 序列），“字符”若要按**字素簇**计需另加字素切分，
  当前题面的 Unicode 字符口径即码位。
- 演示脚本的留版段落需要额外一个 `RETURN_SORTS_ON=inspection_pass` 的服务
  （默认 Compose 栈是 `print_complete`）；pytest 已用 `make_client("inspection_pass")`
  覆盖该分支，手动演示可临时改 `docker-compose.yml` 的环境变量或本地另起 uvicorn。

## 目录

```
app/main.py       FastAPI 路由与异常映射（含 /errata、/pages/{id}/errata、/errata/current）
app/service.py    领域逻辑（事务、领字/归字、状态机、勘误合成/冲突/差额领还/回滚、查询）
app/database.py   SQLite 连接（autocommit + BEGIN IMMEDIATE）与建表/旧库回填
app/schemas.py    Pydantic 模型（含 ErrataIn/ErrataPageIn 区间校验）
tests/            pytest 全流程用例（test_workflow.py 10 个 + test_errata.py 12 个）
scripts/demo.sh           /docs 之外的命令行基线端到端剧本
scripts/demo_errata.sh    勘误专项端到端剧本（可选 INSPECT_BASE 留版段落）
```
