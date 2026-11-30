# 预发命名空间清退演练页

本地演练工具：模拟值班员在预发环境执行一次命名空间清退，页面持续显示
**剩余资源**与**阻塞原因**，并覆盖扩展接口失联、迟到空列表、带终结器作业
等待卷清理等异常路径。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8080
```

停止：`docker compose down`。

无需 Docker 时也可直接运行（Python 3.10+）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DRILL_NAMESPACE=drill-preview python3 -m gunicorn \
  --bind 127.0.0.1:8080 --workers 1 --threads 16 --no-control-socket app:app
```

> 必须使用 **单 worker + 多线程**。演练状态保存在进程内存里，多 worker 会各自
> 模拟一份命名空间；多线程保证延迟列举期间页面其它操作不被阻塞。

## 演练场景

命名空间默认 `drill-preview`，初始包含：

| 资源 | 类型 | 说明 |
| --- | --- | --- |
| `app-config` | ConfigMap（内置 API） | 清退开始即删除 |
| `load-test-batch` | 自定义测试作业（扩展接口） | 带终结器 `test.example.com/volume-cleanup`，须等模拟卷清理完成 |
| `smoke-check` | 自定义测试作业（扩展接口） | 无终结器，接口在线时直接回收 |

页面操作：

1. **开始清退**：命名空间进入 `Terminating`，ConfigMap 立即清理，作业交给扩展接口。
2. **切换扩展接口在线/离线**：离线时作业列 `待核`，列举请求返回 503。
3. **列举作业**：可选 0/1.5/4/8 秒延迟；延迟期间仍可切换接口、报告卷清理。
4. **报告卷清理完成**：离线时也可点，记录报告但因接口不可达不摘终结器。
5. **尝试删除命名空间**：不满足条件时被拒绝，并列出全部阻塞原因。
6. **准入测试**：清退期间新建资源应返回 403。

## 清退规则

- 清退期间（`Terminating`/`Deleted`）拒绝新建任何资源。
- ConfigMap 由内置 API 清理，**不依赖**扩展接口，接口失联时照常清空。
- 扩展接口失联时，作业无法删除/列举，状态为 `待核`，阻塞命名空间删除。
- 带终结器的作业必须先完成模拟卷清理（页面报告）才能被删除。
- 作业为空 **且** 回包可信时才算作业确认清空；可信回包要求：
  - 请求开始与结束时扩展接口都在线；
  - 请求期间控制面 `generation` 未变化（接口切换、卷清理、清退等都会推进 generation）；
  - 属于当前轮演练（未发生重置）。
  因此，离线前发起、恢复后才返回的空列表不可信，不能据此结束清退。
- ConfigMap 与作业**都确认清空**后才删除命名空间。
- 命名空间删除瞬间，会把当时采用的可信空列表**固化为清退依据**（请求编号、
  请求开始/回包时间、generation 窗口、可信判定），随状态接口返回并在页面
  「清退依据」面板展示，刷新页面后仍可核对，**一直保留到重置演练**。
- **清退完成（`Deleted`）后结论冻结**：
  - 再切换扩展接口在线/离线，页面照实显示接口状态，接口离线时列举仍返回 503，
    但作业一栏始终保持「已确认清空」，阻塞原因为空，不会回退成「无法核验」；
  - 之后到达的列举回包（无论可信与否，含清退结束后才回包的延迟列举）只更新
    「最近一次作业列举」的可信判定，**不改变已确认清空结论，也不替换清退依据**；
  - 只有重置演练会清空依据，并回到只反映新一轮演练的初始状态。

## 接口

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 演练页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整状态：资源、阻塞原因、最新列举观测、固化清退依据、事件 |
| POST | `/api/teardown` | 开始清退 |
| POST | `/api/reset` | 重置演练 |
| POST | `/api/extension` | `{"online": bool}` 切换扩展接口 |
| POST | `/api/jobs/list` | `{"delay_ms": int}` 列举作业（延迟模拟） |
| POST | `/api/jobs/<name>/volume-cleanup` | 报告模拟卷清理完成 |
| POST | `/api/namespace/delete` | 尝试删除命名空间（不满足条件返回 409 + 阻塞原因） |
| POST | `/api/resources` | `{"kind","name","finalizer"}` 准入测试 |

## 测试

```bash
# 单元 + HTTP 集成测试（21 项，无需额外依赖）
python3 -m unittest discover -s tests -v

# 对着已启动的服务跑端到端演练（含离线、迟到空列表、清退后离线/迟到回包、重置）
python3 scripts/smoke_drill.py http://127.0.0.1:8080

# 页面级演练（Node 20+，需先在 tests/ 内 npm install jsdom）
cd tests && npm install jsdom && node ui_drill.mjs http://127.0.0.1:8080
```

## 文件结构

```
app/__init__.py        Flask 应用与 API
app/controlplane.py    线程安全的内存控制面（清退状态机）
app/templates/         演练页面
app/static/            页面脚本与样式
scripts/smoke_drill.py 端到端接口演练
tests/test_drill.py    单元 + HTTP 集成测试
tests/ui_drill.mjs     jsdom 页面级演练
Dockerfile / docker-compose.yml
docs/DELIVERY.md       交付说明：实现、实测结果、余项
```
