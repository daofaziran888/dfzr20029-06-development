# 网络舆情智能预警平台

采集多源舆情数据，用本地文本分类模型判断情感倾向与预警等级，低置信度转人工研判。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 信息源管理 | `source` | 信息源 | 源名称、源类型、URL |
| 采集任务 | `crawl` | 采集任务 | 任务名称、信息源、关键词 |
| 舆情收录 | `inbox` | 舆情条目 | 标题、来源、URL |
| 情感模型 | `model` | 模型版本 | 模型名称、算法类型、训练样本数 |
| 情感分析 | `predict` | 分析结果 | 舆情编号、预测情感、置信度 |
| 预警规则 | `rule` | 预警规则 | 规则名称、触发条件、预警等级 |
| 预警事件 | `alert` | 预警事件 | 事件编号、舆情编号、预警等级 |
| 专题追踪 | `topic` | 专题 | 专题名称、关键词组合、创建日期 |
| 人工研判 | `review` | 研判记录 | 舆情编号、研判人、研判意见 |
| 复核任务 | `task` | 复核单 | 任务编号、舆情编号、复核原因 |
| 标签字典 | `label` | 标签 | 标签名称、标签类别、判定说明 |
| 关键词库 | `keyword` | 关键词 | 关键词、词性、权重 |
| 舆情报告 | `report` | 舆情报告 | 报告名称、报告周期、统计范围 |
| 趋势分析 | `trend` | 趋势数据 | 分析日期、话题名称、热度值 |
| 标注反馈 | `feedback` | 标注记录 | 舆情编号、原始预测、人工标注 |
| 模型重训 | `retrain` | 训练记录 | 训练编号、训练样本、训练日期 |
| 敏感词管理 | `sensitive` | 敏感词 | 敏感词、级别、启用日期 |
| 竞品分析 | `compete` | 竞品档案 | 竞品名称、监测关键词、最新动态 |
| 信源核验 | `verify` | 核验记录 | 信息源编号、核验日期、核验方式 |
| 监控面板 | `dashboard` | 统计指标 | 统计日期、指标名称、指标值 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 工作台使用

分类器在本机用带标签的反馈样本构建 TF-IDF 向量，按余弦相似度寻找邻近样本。样本不足或类别分数接近时转人工复核，复核记录会进入后续预测。无需模型密钥。

## 私有故障定位（信息源管理发布）

信息源页面在线上压缩脚本中报错时，维护者需要按发布版本回到原始源码位置。
本项目把含源码的 source map 保留在**私有归档**，公开发布目录与实际静态响应中
独立或内联映射均为零；后端用标准库实现的 VLQ 解码器做私有反查。

### 发布打包（仅面向本项目自建发布物）

```bash
cd frontend
# --banner-lines 让同一调用点在不同版本落在不同源码行，便于验收两版差异
npm run pack:release -- --version 2026.12.08-v1 --banner-lines 1
npm run pack:release -- --version 2026.12.08-v2 --banner-lines 4
# 发布验收演练：脚本不带映射注释、但公开目录遗留 .map
npm run pack:release -- --version 2026.12.08-demo --with-orphan-map
```

产物分两棵树：`public/`（无任何映射）与 `private/maps/`（含 `sourcesContent`），
并生成 `release-manifest.json`。

### 后端接口（前缀 `/api/source-locate`）

| 接口 | 作用 |
| --- | --- |
| `POST /releases` | 登记暂存发布，归档私有映射并同步公开目录 |
| `POST /releases/{id}/rollback` | 回滚到上一发布并恢复公开目录 |
| `GET /releases/{id}/acceptance` | 发布验收：公开树/实测响应映射为零、私有映射在档、无孤立 `.map` |
| `GET /public-inventory?base_url=` | 核对公开目录与测试站点实际提供的资源（含真实 HTTP `.map` 探测） |
| `POST /incidents` | 上报浏览器异常并回写故障清单，自动私有定位 |
| `GET /incidents` / `GET /incidents/{id}` | 故障清单与详情（公开资产摘要 + 源码行号） |
| `POST /incidents/{id}/retry` | 私有映射补齐后恢复处理 |
| `GET /releases/{id}/assets/{path}` | 旧会话回查其引用资源的归档/在线摘要 |

定位状态三态：`located`（已定位）、`unavailable`（私有资料暂缺，可重试，
保留当时公开资源标识）、`no_match`（映射存在但确无匹配点，终态）。
同一发布同位置异常按到达阶段（回滚前/后）去重，重复提交只保留一份。

运行期路径可用环境变量覆盖：`SOURCE_LOCATE_ARCHIVE`、`SOURCE_LOCATE_PUBLIC`、
`SOURCE_LOCATE_DB`、`SOURCE_LOCATE_HTTP_TIMEOUT`。

### 验收测试

```bash
cd backend
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest tests/test_source_locate.py -q
```

测试会真实打包两版、起本地静态站点发 HTTP 请求，覆盖先发新版再回滚、
回滚后才到达的诊断、映射为零、资料缺失与无匹配点分别处理等场景。
