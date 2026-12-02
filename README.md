# 濒危语言保护平台（Endangered Language Protection Platform）

一个基于 Django 的濒危语言保护社区平台。项目以**多类型数据库协同架构**为核心——让每种数据库发挥各自最擅长的能力，并通过统一服务层协调、任一故障自动降级；同时整合 ELCat / UNESCO 多源濒危语言数据，提供**抗数据泄漏的风险估计**，以及 AI 智能翻译、语义检索、社交推荐等能力。

## 技术栈

| 层次 | 技术 |
| --- | --- |
| 后端 | Python 3.12、Django 6.0、Django REST Framework |
| 关系库 | MySQL 8 |
| 缓存 / 队列 | Redis 7（缓存、Session、限流、排行榜、分布式锁） |
| 文档库 | MongoDB 7（帖子快照、嵌套评论、行为日志） |
| 图数据库 | Neo4j 5（社交关系图谱、二度人脉推荐） |
| 向量库 | ChromaDB + text2vec-base-chinese（语义检索、内容推荐） |
| AI | Moonshot AI（Kimi）OpenAI 兼容 API；Tavily（可选联网搜索） |
| 机器学习 | scikit-learn / LightGBM + 温度缩放校准 |
| 前端 | Bootstrap 5、ECharts、高德地图 |
| 部署 / 测试 | Docker Compose、pytest |

## 核心特性

### 1. 多数据库协同架构
- **MySQL**：用户、帖子、语言目录等核心结构化数据。
- **Redis**：热度排行榜（ZSET）、浏览量异步队列（List）、分布式锁（SET NX）、滑动窗口限流、Session 外置、通知推送与推荐缓存。
- **MongoDB**：帖子快照、多层嵌套评论（`$push` + `/` 路径）、高并发用户行为日志与聚合分析。
- **Neo4j**：`用户 -[:FOLLOWS]-> 用户` 有向图，Cypher 实现共同关注、二度人脉推荐与关系网络可视化。
- **ChromaDB**：帖子标题与内容向量化，余弦相似度语义检索；与 MySQL 关键词检索混合，语义优先、MySQL 兜底。
- 统一服务层（`Community/services.py`、`Community/nosql_services.py`）协调五种数据库，任一非关系库故障均可降级，不阻断主流程。

### 2. Redis 实时热度榜与限流
- 热度算法：`基础分 + 浏览量×0.3 + 点赞数×0.5 + 回复数×0.2`，ZSET 实现 O(logN) 实时排序。
- 滑动窗口限流（登录 5 次/分钟、API 20 次/分钟）与分布式锁防止并发点赞重复计数。

### 3. 抗泄漏的濒危语言风险估计
- 整合 ELCat / UNESCO 多源数据，按语系分组做 5 折 out-of-fold（OOF）预测，避免训练重代入导致的数据泄漏。
- 温度缩放校准（temperature scaling）改善概率展示，ECE 由 0.072 降至 0.025。
- 以累积概率 `P(≥高危)` + 三档分级 + Top-2 因子替代旧的单一 `risk_score`；页面与预警榜口径一致。
- **说明**：相关指标为内部一致性审计结果，不等同于外部验证的绝对预测准确率。

### 4. AI 能力
- **智能翻译**：翻译记忆精确匹配 → 术语表辅助 → AI 生成三级策略，含指数退避重试与离线兜底。
- **AI 聊天助手**：多轮对话历史管理（指数退避重试）。
- **可选联网搜索**：基于 Tavily，三个入口默认关闭；未配置 `SEARCH_API_KEY` 时自动降级，不发起检索。
- **语言数据可视化**：语系分布、濒危等级、使用人数 Top10、关注度趋势，以及 ECharts 互动语言地图（地理热力图）。

### 5. 社区与专家体系
- 帖子 CRUD（分类/标签/精华/置顶/状态）、嵌套回复、点赞收藏、用户关注、消息通知（回复/点赞/关注/系统/@）、举报与内容审核队列（待审核 → 通过/拒绝/隐藏 → 恢复）。
- 专家认证申请与管理员审核流程、专家背书（权威认证/已纠错/补充注释）、声望分数体系。

### 6. API 与测试
- DRF 提供覆盖用户、语言、帖子、回复、分类、标签、消息、关注、专家认证等资源的 RESTful API（coreapi schema）。
- pytest 测试套件（约 157 项通过），覆盖核心流程、风险校准、AI 视图降级、ETL 与 NoSQL 同步等。

## 目录结构

```
language/
├── manage.py
├── language/          # 项目配置（settings / urls / wsgi / asgi / middleware）
├── Dashboard/         # 语言目录、风险预测与校准、AI 视图、ETL、可视化
├── User/              # 用户模型、认证、资料、专家认证
├── Community/         # 论坛、社交图谱、NoSQL 服务与同步命令
├── rest_api/          # DRF 序列化器与视图
├── templates/         # 模板（含 community/ 子目录）
├── static/            # 静态资源（Bootstrap Icons / ECharts / jQuery 等）
├── ml/                # 离线模型训练脚本（产物在 ml/artifacts/，不入库）
├── requirements*.txt  # 分层依赖（web / etl / ml / dev）
├── Dockerfile
├── docker-compose.yml
├── .env.example       # 环境变量示例
└── README.md
```

## 本地运行

### 1. 准备环境
- Python 3.12，MySQL 8，Redis；如需完整功能，再准备 MongoDB、Neo4j、ChromaDB。
- 复制 `.env.example` 为 `.env`，按实际情况填写数据库、Redis、AI Key 等配置（`.env` 已被 Git 忽略，切勿提交真实密钥）。

### 2. 安装依赖
```bash
pip install -r requirements.txt
```

### 3. 初始化数据库
```bash
python manage.py migrate
python manage.py init_community_data   # 可选：初始化社区示例数据
```

### 4. 启动
```bash
python manage.py runserver             # 仅本机访问，127.0.0.1:8000
python manage.py runserver 0.0.0.0:8000  # 局域网设备访问
```

### 5. 测试
```bash
pytest --ds=language.settings_test -v
```

## Docker 部署

`docker-compose.yml` 编排 MySQL、Redis、MongoDB、Neo4j、ChromaDB 与 Web 应用。按 `.env.example` 配置好环境变量后：

```bash
docker compose up -d --build
```

> 注意：若宿主机已手工启动 Neo4j 占用 7474/7687，需先停止该容器，避免 compose 端口映射冲突。

## 数据同步命令

NoSQL 数据可通过管理命令同步：

```bash
python manage.py sync_nosql --target redis     # redis | mongo | neo4j | chroma | all
python manage.py sync_comments
python manage.py flush_neo4j_sync
```

风险模型离线训练与校准（产物写入 `ml/artifacts/`，不入库）：

```bash
python manage.py risk
python manage.py calibrate_risk
```

## 安全说明

- `.env` 含真实密钥，已被 `.gitignore` 忽略，请勿提交；生产环境务必设置强 `DJANGO_SECRET_KEY`、关闭 DEBUG、配置 `DJANGO_ALLOWED_HOSTS`。
- 数据库重建类命令默认关闭，需同时设置 `ALLOW_DESTRUCTIVE_DB_REBUILD=1` 并附加 `--confirm` 才会执行。
