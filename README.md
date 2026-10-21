# KJ云学习（Study_Hub）

KJ云学习是一个自用的学习进度与排课管理站：配置学习计划、查看总览 / 一周视图、
按时间段记录完成情况，并支持本地与云端数据互相同步。
后端仅使用 **Python 3 标准库 + SQLite**（零第三方依赖），前端为原生 HTML/CSS/JS，
数据落在 `data/study_hub.db`（WAL 模式），整体轻量、易于离线运行。

## 部署入口

| 项目 | 地址 / 说明 |
| --- | --- |
| 公网首页 | `https://156.233.232.47:8003/`（HTTPS，edge nginx 反代） |
| 健康检查 | `GET /api/health` |
| 容器 | `study-hub`，容器内端口 `8001`，不直接映射宿主端口 |
| 数据卷 | `./data` → 容器内数据目录（SQLite） |

## 目录结构

```
Study_Hub/
├── app/
│   ├── core.py      # 进度推算、轮转排课、文本解析与生成
│   ├── store.py     # SQLite 持久化（配置 / 历史 / 快照 / 口令 / 日志）
│   └── webapp.py    # HTTP 服务、JSON 接口、云端同步客户端
├── web/             # 单页前端（index.html + assets）
├── tests/           # 算法 / 接口 / 同步测试
├── run.py           # 启动入口
├── deploy_study_hub.sh
├── Dockerfile
├── docker-compose.yml
└── docs/README.project.md  # 项目原始说明（功能、接口、算法）
```

## 配置与敏感信息

- 运行时数据（`data/`：SQLite 数据库、WAL、账号与口令、操作日志）**已 gitignore，不随仓库分发**。
- 服务器上的真实数据保留在项目目录 `data/`，配置备份见 `/opt/ops/private/configs/Study_Hub/`。
- 数据库口令采用哈希保存，不落明文；云同步口令只存在本机数据库内。
- 备份请使用 SQLite 在线备份（`sqlite3.backup`）而非直接拷贝主库文件（WAL 模式）。

### 账号与管理员模型

| 场景 | 规则 |
|---|---|
| 首次初始化 | 站点空库时，只有 `/api/auth/setup` 能创建账号，且该账号自动成为管理员 |
| 公开注册 | 空库时一律拒绝（防止陌生人抢注管理员）；初始化之后才按 `STUDY_HUB_ALLOW_REGISTER` 放行，新账号角色固定为 `user` |
| 管理员任命 | 仅管理员可在「数据管理 → 账号管理」把账号设为管理员 |
| 兜底保护 | 最后一个管理员不能被降级、停用或删除；也不能对自己执行降级/停用/删除 |

可选加固：设置 `STUDY_HUB_SETUP_TOKEN=<随机串>` 后，首次初始化必须携带同一 token，
适合站点会先暴露在公网、后由本人初始化的场景。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `STUDY_HUB_HOST` / `STUDY_HUB_PORT` | `127.0.0.1` / `8765` | 监听地址与端口 |
| `STUDY_HUB_DB` | `data/study_hub.db` | SQLite 数据库路径 |
| `STUDY_HUB_ALLOW_REGISTER` | `0` | `1` 开放公开注册（新用户为普通用户） |
| `STUDY_HUB_EMAIL_VERIFY` | `0` | `1` 注册必须邮箱验证码 |
| `STUDY_HUB_SETUP_TOKEN` | 空 | 设置后首次初始化需口令 |
| `STUDY_HUB_COOKIE_SECURE` | `0` | `1` 为会话 Cookie 加 `Secure`（HTTPS 时开启） |

## 运行与部署

本地（Windows 可双击 `start.bat`）：

```bash
python run.py            # 仅监听 127.0.0.1:8765
python run.py --open     # 启动后自动打开浏览器
```

Docker：

```bash
docker compose up -d --build
docker logs -f study-hub
```

测试：

```bash
python tests/test_core.py
python tests/test_sync.py
python run.py &
python tests/test_api.py http://127.0.0.1:8765
```

> 更新代码时不要删除 `data/` 目录（账号、进度、同步配置都在其中）。

## 仓库说明

本仓库为交付源码（`master` 分支），敏感配置与运行数据均已 gitignore；
仓库中不含任何密码、密钥、数据库文件或用户学习数据。
