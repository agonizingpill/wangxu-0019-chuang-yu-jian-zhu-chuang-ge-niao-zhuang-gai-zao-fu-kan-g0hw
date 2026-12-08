# 窗羽 · 建筑窗格鸟撞改造复勘

兰渡图书馆物业组有 2 名设施主管、3 名巡查员和一组外聘档案审计员。巡查员用 `东楼鸟撞路线表.csv` 记编号和发现数，物业用工单系统记录防撞贴膜和完工回执。跨日未填的巡查行容易被当成零事故，反射强的窗格无法按同等巡查工作量比较，施工前后天气不同也会影响人工复勘。窗羽接收分窗测量、巡查证据和施工回执，输出改造前的排查建议及带原始路线编号的复勘证据。演示数据由合成观测构成，输出服务于馆内排查。

## 快速启动

```bash
cp .env.example .env
docker compose up -d --build --wait
docker compose exec -T backend python -m scripts.seed_demo
curl -fsS http://localhost:18438/health
# 夜间补录 120 条窗格筛查（台账幂等，可随时中断、重复执行）
docker compose exec -T backend python -m scripts.backfill_screenings
```

- HTTP 网关 18438、FastAPI 19438、PostgreSQL 17938。接口定义在 `/openapi.json`。
- 五服务使用 Nginx、FastAPI、Python worker、PostgreSQL、Redis，模型使用 scikit-learn。网关只提供 API 代理。
- 源码由 `backend/domain/` 的业务模块、`backend/migrations/` 的事实表和 `backend/core/` 的平台接口组成。
- 完成 Compose 数据库和 Redis 配置后，本地可安装 `backend/requirements.txt`，设置 `DATABASE_URL`、`REDIS_URL`、`PROJECT_ID`、`JWT_SECRET`，从 `backend` 分别运行 `uvicorn main:app` 及 `python -m core.queue_worker`。非演示部署使用独立密码并关闭 `SEED_DEMO`。
- 演示播种提供兰渡图书馆东楼、3 块窗格、270 条参考巡查及 3 个演示账号。自然键保持幂等，用户完成的巡查不受重复播种影响。
- 采用 MIT License。

| 角色 | 演示账号 / 密码 | 工作入口 |
|---|---|---|
| 主管 | `admin / admin-wangxu-demo` | 登记建筑、录入参考样本、独立签署复勘 |
| 巡查员 | `operator / operator-wangxu-demo` | 测量窗格、录巡测、申请筛查、选择对照窗并登记实际安装 |
| 审计员 | `viewer / viewer-wangxu-demo` | 核对路线、在场证据、模型快照和已签报告 |

登录后在 API 请求头提供 JWT Bearer。写操作按角色授权并入审计日志。业务日以建筑时区计算，输入日期用 ISO 格式。

## 示例剧本

1. 08:00 登记兰渡图书馆东楼 `LAN-EAST`，使用已有的东面镜面窗 `LAN-E13`（反射 0.76、3.7 平方米），与同外立面窗 `LAN-E14`（反射 0.73、3.9 平方米）比较。
2. 08:20 为 E13 提交每期搜索 360 分钟的风险估计。worker 在 270 条参考巡查上拟合，返回预测观察数和归一化指标。
3. 09:00 创建外侧图案改造单。对照窗必须同楼同向、同材质，反射差不超过 0.20 且面积比例至少 75%。
4. 施工前 21 天内分别完成三个不同日期的路线轮次。每个轮次对两块窗各巡查 20 分钟并完整覆盖，观察零起也显式填 0。
5. 施工当日 15:30 填实际施工日和 `LAN-INSTALL-13` 回执号。没有安装记录时禁止签复勘。
6. 施工后 21 天内在对应时段和天气下复查两窗。只补目标窗、漏查相邻的 E14 时，复勘拒绝并提示需要至少三组配对巡查日。
7. 17:05 追加缺失对照记录后，设施主管对完整覆盖的路线执行复勘签署。交接材料包含改造单、每个前后轮次及两组观察率。
8. 次日审计员核对 `GET /retrofits/{code}/follow-up`，复查处理为 `close_out` 或 `follow_up`，同一改造单只保留一张已签报告。

## 模型和复勘口径

训练特征为窗格反射率、绿植距离及玻璃材质独热编码（巡查分钟数不作为窗格特征）。参考巡查先归一为每 100 分钟观察率，并以巡查时长为权重做 Poisson 损失的直方图梯度提升（等价于带 `log(分钟/100)` 暴露偏移的计数模型），约束反射率单调递增、绿植距离单调递减。筛查时同一扇窗的每百分钟风险与优先结论不随请求时长变化，预测次数按 `风险率 × 分钟 / 100` 随时长线性增加。请求时间应在相同材质的历史巡查时长范围内。各类别至少 8 例、总体至少 48 例。样本按记录号排序并记录 SHA-256；每条筛查在 `screening_reference_samples` 中关联本次拟合使用的全部参考样本（含序号与队列摘要），`GET /panes/{code}/screenings/{id}` 返回 `reference_samples` 编号列表，`GET /panes/{code}/screenings/{id}/reference-samples` 返回样本明细。观察率达到每 100 分钟 0.50 起列为优先排查。

夜间补录由 `python -m scripts.backfill_screenings` 执行：默认按在库窗格确定性生成 120 个 `(窗格, 分钟)` 计划（3 块演示窗各 40 个时长，覆盖 60–3600 分钟），计划逐项写入 `screening_backfill_items` 台账并以 `item_key` 作为筛查的幂等键；每项在同一事务内完成筛查、样本关联与台账完结。中断（SIGKILL/SIGTERM 或进程退出）后重跑只处理 `pending/failed` 项，已完成项跳过，重试不产生重复筛查；改造单的 `screening_id` 外键始终指向最初引用的筛查行，补录不会删除或重建既有筛查。`--limit N` 可做分批演练，`--pane`、`--minutes`、`--batch` 可自定义计划。

同轮两窗须各覆盖至少 50%，有效分钟数为巡查分钟乘覆盖比例，各至少 12 分钟。施工当天剔除。跨前后窗口的配对要求对应时段与天气一致，且目标和对照的有效工作量分别相差不超过较大值的 25%。确定性最大匹配选出尽量多的配对巡查日，每天最多贡献一个时段，优先选有效覆盖较高的轮次。每侧须包含至少 3 个不同巡查日，目标和对照各累计至少 60 个有效分钟。签署报告计算目标前后观察率差减去对照前后观察率差，负值为 `close_out`，其余为 `follow_up`。

玻璃材质和朝向枚举见 `catalog.py` 与馆窗迁移。巡查时段与天气见 `patrols.py` 和巡查迁移。措施枚举见 `retrofits.py` 与改造迁移。改造单状态 `planned`、`installed`、`certified` 由安装回执和签署结果导出。安装登记人与复勘签署人独立。建筑行锁协调巡查录入、安装证据和签署以固定报告当时的覆盖范围。

## 目录结构

```text
├── backend/                    FastAPI 应用、业务处理和后台任务
│   ├── main.py                 应用入口，注册 API 路由并在启动时执行数据库迁移
│   ├── Dockerfile              构建 API 和 worker 共用的 Python 镜像
│   ├── requirements.txt        Python 依赖清单
│   ├── core/                   运行配置、权限、数据库、审计与任务队列
│   │   ├── config.py           读取数据库、Redis 和应用运行配置
│   │   ├── auth_routes.py      登录和身份查询接口
│   │   ├── jobs.py             后台任务入队与状态查询
│   │   └── queue_worker.py     从 PostgreSQL 取任务，执行后记录结果并更新 Redis 心跳
│   ├── domain/                 窗格巡查、鸟撞风险筛查、防撞改造与复勘
│   │   ├── routes.py           业务 API 的路由入口
│   │   ├── patrols.py          保存鸟撞巡查及实际观测
│   │   ├── risk_model.py       时长归一的分窗风险率模型（Poisson 暴露偏移 boosting）
│   │   ├── screenings.py       筛查入队、落库、风险视图与参考样本关联
│   │   ├── backfill.py         120 条夜间补录计划与可恢复台账执行器
│   │   ├── matched_patrols.py  匹配可对照的改造前后巡查记录
│   │   ├── reports.py          汇总改造复勘及原始巡查证据
│   │   ├── tasks.py            为 worker 注册本项目的异步任务
│   │   └── seed.py             准备业务演示数据
│   ├── migrations/             按编号执行的 PostgreSQL 迁移，覆盖窗格、巡查证据、风险筛查、改造复勘与补录台账
│   │   ├── 001_core.sql        创建账号、审计事件和任务队列表
│   │   └── 050_screening_traceability.sql  稳定风险率、筛查-参考样本关联与补录台账
│   └── scripts/                演示环境初始化与夜间补录命令
│       ├── seed_demo.py        初始化演示账号并导入业务样例
│       └── backfill_screenings.py  可中断、可重试的 120 条窗格筛查补录
├── gateway/                    Nginx 网关配置
│   └── default.conf            转发 HTTP 请求到 API，并限制登录频率
├── .env.example                本地启动所需的环境变量示例
└── docker-compose.yml          编排网关、API、worker、PostgreSQL 与 Redis
```
