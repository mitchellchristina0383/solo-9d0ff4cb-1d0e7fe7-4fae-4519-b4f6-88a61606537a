# 交付说明

日期：2026-11-30
交付物：预发命名空间清退演练页（Flask + Docker Compose）

## 〇、本次修复（清退完成后的确认固化与清退依据留存）

### 问题现象

1. 命名空间显示「已删除」后，把扩展接口切离线，作业一栏回退成
   「接口离线，无法核验」——已完成清退的确认结论被接口状态翻案。
2. 删除命名空间时采用的可信空列表只保存了一个观测编号；若之后再有列举
   （例如清退结束后才回包的延迟列举），`last_observation` 被覆盖，值班员
   刷新网页后无法核对当时用于删除的空列表（请求编号、起止时间、generation）。

### 根因

- `_jobs_confirmed_locked()` 无条件要求 `generation == 当前 generation` 且
  扩展接口在线；而切离线会推进 generation，导致 `Deleted` 之后确认立刻失效。
- 可信空列表的完整观测没有随确认一起固化，页面只有「最近一次列举」一个槽位，
  后续回包必然覆盖删除时的证据。

### 修复内容

| 位置 | 改动 |
| --- | --- |
| `app/controlplane.py` | 确认结构新增 `evidence` 字段，登记可信空列表时把完整观测（请求编号 `id`、`started_at`/`completed_at`、起止 generation、在线状态、可信判定）深拷贝固化 |
| `app/controlplane.py` | `_jobs_confirmed_locked()`：阶段为 `Deleted` 且确认属于当前 `drill_id` 时直接返回真，确认结论冻结，接口离线/generation 推进/迟到回包均不能翻案 |
| `app/controlplane.py` | `_confirmation_view_locked()` 新增 `frozen` 标志、`freshness="frozen"` 与 `evidence` 输出 |
| `app/controlplane.py` | `list_jobs()`：`Deleted` 后到达的回包照常记录为 `last_observation` 并照实给出可信判定，但只登记事件、不创建/替换固化依据；切接口与列举接口本身行为不变（离线列举仍 503） |
| `app/static/app.js` + `index.html` + `styles.css` | 新增「清退依据」面板，展示请求编号、请求开始/回包时间、generation、条目数与可信判定，保留至重置；作业闸门在已确认后恒显「已确认清空」，离线不再显示「无法核验」；「最近一次作业列举」补充请求编号并继续照实显示最新判定 |
| 重置路径 | `reset()` 轮换 `drill_id` 并清空确认、依据与最近观测，页面只显示新一轮状态 |

行为约束（与需求逐条对应）：

- 清退**进行中**规则不变：离线时作业「待核」、列举 503、不可信空列表不能结束清退。
- 清退**完成后**：作业一栏恒为已确认清空；接口切换与列举照常可用，页面照实显示
  接口状态与最近一次列举的可信/不可信判定；清退依据一直保留到重置。
- 重置后：依据、观测、确认全部清空，只反映新一轮演练。

## 一、实现

### 架构

| 文件 | 作用 |
| --- | --- |
| `app/controlplane.py` | 线程安全的内存控制面：命名空间状态机、两类资源、列举观测、固化清退依据、事件 |
| `app/__init__.py` | Flask 应用、页面路由与 JSON API、错误映射 |
| `app/templates/index.html` + `app/static/*` | 演练页面，2 秒轮询 `/api/state` |
| `Dockerfile` / `docker-compose.yml` | 容器化启动，暴露 `http://localhost:8080` |
| `tests/test_drill.py` | 21 项单元 + HTTP 集成测试 |
| `scripts/smoke_drill.py` | 37 项端到端接口演练（对已启动服务） |
| `tests/ui_drill.mjs` | 51 项页面级演练（jsdom 驱动真实页面脚本） |

### 关键设计

1. **单 worker + 多线程**（gunicorn `--workers 1 --threads 16`）。
   状态保存在进程内存，多 worker 会各持一份模拟命名空间。模拟网络延迟在锁外
   执行（`time.sleep` 不持锁），所以延迟列举进行中，页面仍可切换接口、报告卷清理。
   `--no-control-socket` 避免容器内非 root 用户没有可写 home 的问题。

2. **清退状态机**：`Active → Terminating → Deleted`。
   进入 `Terminating` 后，`create_resource` 一律返回 403 `NamespaceTerminating`。

3. **两类资源分别处理**：
   - ConfigMap 走内置 API，清退开始即删除，不受扩展接口影响；
   - 自定义作业走模拟扩展接口，离线时无法删除/列举，状态为 `待核`。

4. **终结器闸门**：`load-test-batch` 带 `test.example.com/volume-cleanup`。
   删除请求被受理后，只有页面报告"卷清理完成"才移除终结器并真正删除作业。
   离线时报告会被记录，但终结器要等接口恢复后由扩展接口移除。

5. **可信空列表**：作业清空必须由"可信列举回包"确认。回包可信需同时满足：
   - 请求开始与结束时扩展接口都在线；
   - 请求期间控制面 `generation` 未变化（切接口、卷清理确认、清退、新建都会推进）；
   - 属于当前轮演练（`drill_id` 一致，重置后的旧回包直接丢弃）。

   因此"离线前发起、恢复后才返回的空列表"不可信，不能结束清退。每次列举都会
   记录观测（请求编号、起止时间、generation、是否可信、失效原因），页面展示
   最近一次观测。

6. **删除闸门与依据固化**：ConfigMap 与作业均确认清空后才删除命名空间；条件不
   满足时 `/api/namespace/delete` 返回 409 并附全部阻塞原因。删除成立的瞬间，
   当时的可信空列表完整观测被固化为 `jobs_confirmation.evidence`；`Deleted` 阶段
   确认结论冻结，后续接口切换与任何列举回包都不能替换它，只有重置能清空。

7. **重置保护**：重置会更换 `drill_id`；上一轮仍在途的列举回包返回时被判定为
   不可信，且不会覆盖当前轮观测，避免旧回包把新演练状态"确认"掉。

## 二、实测结果

环境限制说明：本机没有 Docker/Podman、没有 root 权限，系统 Python 也不带 pip，
无法实际执行 `docker compose up`。实测方式：在隔离目录 `/tmp/drill-runtime` 中
用 `get-pip.py` 引导独立 venv，按 `requirements.txt` 安装 `flask==3.1.3`、
`gunicorn==27.0.1`，再以与容器内**完全一致**的 gunicorn 命令
（单 worker、16 线程、`--no-control-socket`）启动服务后跑全部演练；
`docker-compose.yml` 已用 YAML 解析校验。**未做真实容器构建验证**（见余项）。

### 1. 单元 + HTTP 集成测试：21/21 通过

```
/tmp/drill-runtime/.venv/bin/python -I -m unittest discover -s tests -v
Ran 21 tests in 2.189s ... OK
```

原有 17 项全部保持通过；新增 4 项：

- `test_confirmation_stays_frozen_when_extension_goes_offline_after_delete`
  完成后切离线，确认保持 `confirmed/frozen`、阻塞为空、依据不丢；
- `test_late_list_after_completion_keeps_frozen_evidence`
  完成后的不可信迟到回包与新可信回包都不替换固化依据；
- `test_reset_clears_frozen_evidence_and_shows_new_round_only`
  重置清空依据/观测并恢复初始资源；
- `test_evidence_survives_offline_and_late_response_after_deletion`（HTTP 层）
  证据字段完整、离线 503、迟到回包后依据仍是删除时的请求编号。

### 2. 端到端接口演练：37/37 通过

```
python3 scripts/smoke_drill.py http://127.0.0.1:5059
全部检查通过。
```

本次修复相关实测摘录：

- `删除时固化的清退依据含请求编号/起止时间/generation — 8a172f425b`
- `完成后切离线：作业一栏仍为已确认清空（frozen） — freshness=frozen`
- `完成后切离线：无阻塞原因且清退依据原样保留`
- `离线时列举仍返回 503（接口状态照实反映）`
- `清退后的迟到回包被判定为不可信 — 列举期间控制面状态发生变化（generation 14 → 16）`
- `最近一次列举照实显示不可信判定`
- `清退依据仍为删除时的可信空列表，未被迟到回包替换`
- `清退后接口在线时仍可列举且回包可信` / `清退后的可信回包同样不替换清退依据`
- `重置后回到新一轮：Active、资源复原、依据与观测清空 — phase=Active`

另做了一次手工链路复核（删除→离线→503→恢复→在途 1.5s 列举期间 flapping→
回包），结果：离线时 `confirmed=True frozen=True freshness=frozen blockers=[]`；
迟到回包 `trusted=False`；最终 `phase=Deleted`、依据请求编号不变、
`last_observation.trusted=False`（最新判定照实显示）。

### 3. 页面级演练：51/51 通过

```
NODE_PATH=<jsdom 目录> node tests/ui_drill.mjs http://127.0.0.1:5059
页面级检查全部通过。
```

用 jsdom 加载真实页面 HTML 并执行真实 `app.js`，在原有流程之外新增覆盖：
清退依据面板字段（请求编号/起止时间/generation/可信徽章）、完成后切离线作业
闸门仍为「已确认清空」、离线列举失败提示、清退后迟到回包显示「不可信」但结论
与依据不变、**模拟刷新网页（重新构建 JSDOM 重新拉取状态）后依据仍可核对且
请求编号一致**、重置后面板回到初始态。

### 4. 健康检查

gunicorn 启动后 `GET /healthz` 返回 200；容器 HEALTHCHECK 使用同一路径。

## 三、余项

1. **容器构建未实测**：无 Docker/Podman 运行时与 root 权限，
   `docker compose up --build` 未实际执行。本次以独立 venv + 同一 gunicorn
   启动命令完成等价实测，compose 文件通过 YAML 校验；建议在有 Docker 的机器上
   执行 `docker compose up --build`，打开 `http://localhost:8080` 复核页面，并跑
   `python3 scripts/smoke_drill.py http://127.0.0.1:8080`。
   另：本次实测使用本机 Python 3.11，容器为 3.12，代码未使用版本相关特性。

2. **单实例内存状态**：不支持多副本/重启保留状态，重启即回到初始演练态。
   这是本地演练工具的有意取舍；若需多副本需引入外部存储并重新设计"可信回包"
   的 generation 语义。

3. **扩展接口为模拟实现**：作业的"删除受理/终结器移除"由控制面在接口在线时
   同步模拟，不涉及真实 Kubernetes API 与真实卷回收。页面已把语义做对
   （待核、终结器闸门、可信空列表、固化依据），但不对接真实集群。

4. **未做鉴权与多用户**：任何访问者都能操作同一份演练状态，仅供本地/内网演练。
   如需共享演练环境，需加访问控制，并把 `container_name`/端口纳入部署规划。

5. **轮询而非推送**：页面每 2 秒轮询一次；延迟列举的进度用前端挂起卡片展示，
   回包到达后以下次轮询/即时刷新反映。对演练用途足够，未引入 WebSocket/SSE。

6. **无障碍与浏览器兼容**：仅做了基本语义标签与 `aria-live`，未做完整无障碍
   审计；页面级测试在 jsdom 中完成，未在真实浏览器（Chrome/Firefox）做视觉复核。
