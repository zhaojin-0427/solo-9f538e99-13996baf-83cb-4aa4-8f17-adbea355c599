# 定向赛补判台（Flask + SQLite）

定向赛指卡漏记时，裁判依据控制站保留的备份读数进行补判的 Web 页面。
读数与裁决全部落 SQLite，通过 Docker Compose 启动。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库保存在命名卷 `judging-data`（容器内 `/data/judging.db`），重建容器不丢数据；
本次分页功能只新增 `review_snapshot` 表（`CREATE TABLE IF NOT EXISTS` 自动迁移），
沿用同一卷、同一路径，不改动既有表与卷配置。

本地开发（无 Docker 时）：

```bash
pip install -r requirements.txt
python run.py        # http://127.0.0.1:5000，SQLite 落在 ./data/judging.db
# 或与容器一致的 WSGI 启动：
DATABASE_PATH=./data/judging.db gunicorn --bind 127.0.0.1:8000 \
    --workers 1 --threads 4 --timeout 60 wsgi:app
```

## 大批备份下的分页补判（本次新增）

同一卡累计上千条站点备份时，旧实现要一次性算完并渲染整份建议、确认时还要再算一遍。
现在的行为：

- **分页**：补判建议按 `(站次 position, 备份秒数 seconds, 备份编号 seq_no)` 规范排序，
  **每页最多 30 条**（`app/matching.py: PAGE_SIZE`）；页内每行带 `data-backup-id /
  data-position / data-sort-*`，表单只提交该项的 `backup_id + position`。
- **各页合起来列全原规则可用项**：分页流 `iter_backup_suggestions()` 与整份
  `backup_suggestions()` 共用同一套逐项可行性检验；测试用 1200 条备份逐页取全并与
  原规则结果对拍（成员、顺序完全一致），另有 80 组随机数据的分页并集对拍。
- **按需计算**：`suggestions_page()` 是惰性生成器切片，只演算到本页窗口结束所需的
  候选，不再为每条备份重排路线（指卡读数一次性按 `(秒数,id)` 排序后复用）；
  确认时 `adjudicate` 只对所选 `(备份, 站次)` 调一次 `full_assignment()`，不再枚举整份清单。
- **首次打开冻结读数**：打开补判页（或点“重新核对”）时在 `review_snapshot` 表存一份
  快照（路线指纹 + 路线 JSON + 指卡/备份读数 JSON），分页链接带随机 `list=<token>`；
  翻页始终演算快照读数。读卡员照常补录，页面只显示“清单打开后新增 N 条”提示，
  **只有裁判点“🔄 重新核对”（`POST /cards/<卡>/review`）才新建快照、纳入新读数并回到第 1 页**。
- **旧清单结束条件**：带令牌翻页时若 ① 当前路线站序指纹与打开时不同（路线被整体替换），
  或 ② 该卡已确认，页面顶部显示 `data-list-ended="route_changed|confirmed"` 的原因横幅，
  不再渲染旧建议，并给出“重新核对”按钮；未知/过期令牌为 `not_found`。
- **提交以入账读数为准**：`POST /adjudicate` 一律查库内最新读数，只核验提交的那一个
  备份与站次：指卡已足够但带了备份选择 → 退回并提示重新核对后走纯指卡确认；
  所选 `(备份,站次)` 在最新读数下不成立 → 写 reject 日志、退回并提示重新核对。
- 每卡仍只能确认一次；角色门禁、日志留痕等原有行为不变。
- 另有只读 JSON 接口 `GET /cards/<卡>/suggestions?list=<token>&page=N`
  返回本页条目与 `has_next`，供脚本/自测逐页核对。

### 分页演示数据与脚本

```bash
# 播种 DEMO1（6 站路线 + 5 条指卡 + 1200 条备份，约 982 个建议 / 33 页）
# 与 DEMO2（小卡，用于补录指卡→旧选择失效→重新核对→纯指卡确认）
python scripts/seed_demo.py            # 本地默认 ./data/judging.db，可用 --db 或 $DATABASE_PATH
# Docker Compose 下对卷内库播种：
docker compose exec judging python scripts/seed_demo.py

# 启动服务后跑端到端演示（仅用标准库，驱动真实 HTTP + cookie 会话）：
python scripts/demo_walkthrough.py --base-url http://127.0.0.1:8000
```

演示脚本会自动完成：首页 30 行 → 逐页取全 982 项并校验排序 → 第 3 页 HTML 渲染 →
读卡员补录 40 条备份 → 旧令牌首页不变且出现新增提示 → 重新核对后变为 1022 项 →
从末页选一项确认成功 → 旧令牌翻页返回 `confirmed` 结束；DEMO2 则演示补录指卡使指卡凑齐、
旧备份选择被退回、重新核对后纯指卡确认。

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 录入一条路线的站号顺序，允许重过同站 | `/course` 页保存有序站号到 `course_control(position, station)`，站号可重复 |
| 按卡号分别录入指卡、站点备份读数，均带编号/站号/发令后秒数 | 每卡两类读数入 `reading` 表；编号按“卡+来源”各自递增且唯一 |
| 可跳过多余读数 | 贪心匹配只挑需要的读数，未使用的在裁决页列为“被跳过的多余读数” |
| 各次过站须用不同读数、时间严格递增 | `app/matching.py` 贪心匹配，秒数相等的读数不能连续认定；跨来源拼接显式去重 |
| 指卡凑不齐时，列出“单条即可补齐”的备份及可补站次，裁判选一项确认 | 分页快照流 `iter_backup_suggestions()` 按原规则逐项前后缀可行性演算；每页 ≤30 行，行内确认按钮提交 `(backup_id, position)` |
| 上千条备份下分页、按需计算、翻页沿用打开时读数 | `review_snapshot` 快照 + `?list=<token>&page=N`；`suggestions_page()` 惰性切片；“重新核对”才刷新快照 |
| 翻页时站序变化或卡已确认 → 结束旧清单并提示原因 | `resolve_review_list()` 比对路线 sha256 指纹与 verdict；模板渲染 `data-list-ended` 原因横幅 |
| 读卡员补录时裁判仍可核对确认 | 录入与裁决分离；翻页用快照，确认时**按提交时刻库内最新读数只核验所选组合**，不依赖页面旧状态 |
| 指卡已够用 / 所选备份不能补在指定站次 → 退回并提示重新核对 | `adjudicate` 分别退回并写 `adjudication_log`（reject） |
| 每卡只能确认一次 | `verdict.card_no` 唯一；再次确认一律退回 |
| 确认后可查所用备份和站次 | 裁决留痕页 `/cards/<卡号>/verdict` + 首页一览 + 操作日志 |

### 裁决算法（`app/matching.py`）

1. **指卡单源匹配**：读数按（秒数, id）排序，沿路线顺序贪心取站号相同且秒数严格递增的读数。
   贪心在此可行：尽早取走当前站号的读数，不会让后续站次少掉可行选择。
2. **单备份补齐建议（原规则）**：对备份读数 b 与候选站次 p，分别检验
   前缀（站次 1..p-1）能否全部用 `秒数 < b` 的指卡读数凑齐、
   后缀（站次 p+1..n）能否全部用 `秒数 > b` 的指卡读数凑齐。
   两条同时成立才建议；同一条备份能补多个站次时分行列出。
3. **分页流**：按 `(站次, 秒数, 备份编号)` 顺序位置外循环、备份内排序，惰性产出；
   分页切片只取本页窗口；`backup_suggestions()` 仍返回整份并做同一排序，作为规则基准。
4. **确认**：按最新库内读数重算；纯指卡可行则直接确认，否则只对提交的
   `(备份 id, 站次)` 跑 `full_assignment()`，成立才落 `verdict`，杜绝旧页面提交失效选择。

### 角色

页面右上角在 **读卡员 / 裁判** 间切换（存 session，仅用于界面与按钮门禁，非认证）：

- 读卡员：录入指卡与备份读数、查看核对信息、翻页/重新核对；确认按钮禁用且后端拒绝；
- 裁判：可执行确认/退回，所有动作写裁决日志。

## 测试

```bash
pip install pytest
python -m pytest tests/ -q
```

- `tests/test_matching.py`：算法单元测试（重站、跳读、同秒严格递增、乱序录入、
  备份补首/中/末站次、错误时间窗、同秒备份拒绝等）。
- `tests/test_app.py`：Flask 端到端测试（建路线/建卡/录入/角色门禁/确认/退回/
  补录后旧选择失效/编号唯一/日志留痕/每卡一次）。
- `tests/test_pagination.py`（本次新增，13 个用例）：
  - 1200 条备份下每页 30 行、顺序正确、**逐页并集与原规则 `backup_suggestions`
    成员/顺序完全一致**，并逐页打开 HTML 校验行数；
  - 80 组随机数据 × 多种页大小的分页并集对拍；
  - 2000 条干扰指卡 + 1500 条备份下首页按需计算的耗时上限；
  - 快照冻结（补录后旧令牌不变、新增提示、重新核对纳入 135 项、旧快照保留）；
  - 路线变更 / 卡已确认 / 未知令牌三种旧清单结束原因（HTML 标记 + JSON `list_ended`）；
  - 补录指卡使指卡凑齐 → 旧深页选择提交被退回（含“重新核对”提示）→ 重新核对 →
    纯指卡确认 → 旧清单结束的完整交错；
  - 非法站次退回、第 2 页合法项确认、读卡员角色门禁、非法/越界页码、无令牌 `?page=2`。

本机实测（2026-12-02，Python 3.11 + Flask 3.1.3 + pytest 9）：`35 passed`
（原 22 + 新增 13）。性能参考：1200 备份/982 建议的演示库上，JSON 首页约 6 ms、
HTML 分页约 40–50 ms（页面含 1200 行录入表）；极端构造（1500 备份 × 2000 干扰指卡）
首页约 0.19 s。

## 目录

```
app/
  __init__.py      应用工厂
  db.py            SQLite 连接与建表（含 review_snapshot 快照表）
  matching.py      匹配、分页建议流、整份建议、单候选完整演算（纯函数，无 Web 依赖）
  routes.py        路由、快照/分页、重新核对与裁决事务
  templates/      补判页面（card.html 含分页控件与结束横幅）
tests/             单元 + 端到端 + 分页测试（conftest.py 共享临时库夹具）
scripts/
  seed_demo.py         大批量备份演示数据播种（可重复执行）
  demo_walkthrough.py  真实 HTTP 端到端演示脚本（标准库）
Dockerfile, docker-compose.yml, wsgi.py, run.py
```

## 待补 / 已知边界

- 角色切换只是 session 标志，没有登录认证与权限体系；正式使用需加账号登录。
- 本交付环境没有 Docker 守护进程（无 `/var/run/docker.sock`、无 docker CLI），
  未能在本机实际 `docker compose up --build`；已用 Compose v2.32.4 `config`
  校验配置/卷映射，并按 Dockerfile 同一命令
  （`gunicorn --workers 1 --threads 4 wsgi:app`）在本机对播种后的 SQLite 库
  跑通 `scripts/demo_walkthrough.py` 全流程。在有 Docker 的环境执行
  `docker compose up --build -d && docker compose exec judging python scripts/seed_demo.py`
  即可从 `http://localhost:8000/cards/DEMO1` 演示。
- 秒数按整数处理；若需要毫秒级精度，需把 `seconds` 改为 REAL 并同步调整校验。
- 补判建议已分页；但读卡员录入区的两类读数明细表仍一次性渲染该卡全部记录
  （1200 行约 147 KB / 50 ms，小规模可接受），如后续单卡读数继续增长可再做表内分页。
- 快照按卡保留最新 20 份（`create_review_snapshot` 内清理）；更早的令牌翻页会得到
  `not_found` 结束提示。快照是读数的 JSON 副本，与 `reading` 表存在冗余，
  适合当前 SQLite 单库小规模场景。
- 并发保护依赖 SQLite WAL + 单 gunicorn worker；路线被并发替换时由指纹校验终止旧清单，
  但没有跨请求的乐观锁/编辑冲突提示。
