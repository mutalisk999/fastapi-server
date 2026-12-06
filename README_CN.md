# FastAPI 服务端

> [English](README.md)

一个具备认证、数据库集成与后台任务支持的 FastAPI 服务端应用脚手架项目。

## 功能特性

- **FastAPI 框架**：基于 Python 3.11+ 标准类型注解构建 API 的现代、高性能 Web 框架。
- **配置管理**：区分环境（开发、测试、生产）的配置，敏感信息加密存储。
- **数据库集成**：通过 Peewee ORM 集成 MySQL/PostgreSQL/SQLite，支持连接池与自动重连。
- **Redis 集成**：用于缓存、会话管理、限流与令牌黑名单的 Redis 客户端。支持三种拓扑：单机（standalone）、哨兵（Sentinel，高可用故障转移）与集群（Cluster，分片）。
- **etcd 集成**（可选）：同步 etcd 客户端（基于 `etcd3-py`，走 HTTP 网关，不依赖 grpcio），提供服务注册、租约续约（keep-alive），以及基于「租约 + watch」的发布/订阅。通过 `ETCD_ENABLED` 显式开启。
- **认证**：基于 JWT（HS256）的认证，配合 bcrypt 密码哈希，支持令牌黑名单/吊销。
- **加密**：使用 AES-256-GCM 加密敏感配置项（数据库密码、JWT 密钥）。
- **限流**：对所有认证端点按客户端 IP 限流（login 5 次/60 秒，refresh 与 logout 各 10 次/60 秒），优先使用 Redis 后端，不可用时回退内存实现。通过 `RATE_LIMIT_TRUSTED_PROXY_HOPS` 适配反向代理。
- **请求校验**：使用 Pydantic 模型做请求校验。
- **日志**：可配置的日志系统，支持文件轮转，采用代理模式实现运行时重配置。
- **CORS 支持**：可配置的跨域资源共享（CORS）中间件。
- **后台任务**：线程管理器处理后台任务，支持按线程优雅停止。

## 项目结构

```
fastapi-server/
├── config/             # 配置文件（base、dev、testing、prod）
├── controller/         # API 控制器（auth、user、mock）
├── database/           # 数据库代理、基础模型、重连连接器
├── external/           # 外部服务集成（预留）
├── services/           # 业务逻辑服务（auth、user）
├── tests/              # 单元测试
├── thread_task/        # 后台任务管理
├── utils/              # 工具函数（auth、crypto、logger、redis、etcd、rate limit、captcha、password、schemas）
├── logs/               # 应用日志（自动创建）
├── .env                # 环境选择器（USE_CONFIG）
├── .env.dev            # 开发环境变量
├── .env.testing        # 测试环境变量
├── .env.prod           # 生产环境变量
├── Pipfile             # Python 依赖（Pipenv）
├── Pipfile.lock        # 锁定的依赖版本
├── api_server.py       # 应用入口
└── app.py              # 应用初始化、中间件、路由
```

## 快速开始

### 前置要求

- Python 3.11+
- MySQL 5.7+
- Redis（可选，用于限流与令牌黑名单；支持 standalone、Sentinel、Cluster）
- etcd 3.x（可选，仅当 `ETCD_ENABLED=true` 时需要）

### 安装

1. **克隆仓库**：
   ```bash
   git clone <repository-url>
   cd fastapi-server
   ```

2. **安装依赖**（使用 https://pipenv.pypa.io/）：
   ```bash
   pip install pipenv
   pipenv install            # 生产依赖
   pipenv install --dev      # 开发依赖（pytest、black、flake8、mypy）
   ```

3. **加密敏感配置项**：
   敏感值（DATABASE_PASS、JWT_SECRET）在写入 env 文件前必须经 AES-256-GCM 加密：
   ```python
   from utils.crypto_tools import AesGcm
   aes = AesGcm(b"your_config_password")
   encrypted = aes.encrypt(b"your_secret_value")
   print(encrypted)  # 将此十六进制字符串存入 env 文件
   ```

4. **配置环境变量**：

   在项目根目录创建 `.env` 文件：
   ```env
   USE_CONFIG=development
   ```

   创建区分环境的配置文件：

   **`.env.dev`**（开发）：
   ```env
   # JWT 配置（AES-256-GCM 加密后的十六进制字符串）
   JWT_SECRET=<encrypted_hex_string>

   # 数据库配置
   DATABASE_USER=root
   DATABASE_PASS=<encrypted_hex_string>
   DATABASE_HOST=localhost
   DATABASE_PORT=3306
   DATABASE_NAME=dev_db
   DATABASE_CHARSET=utf8mb4
   DATABASE_POOL_SIZE=5

   # Redis 配置
   # REDIS_MODE：standalone（默认）| sentinel | cluster
   REDIS_MODE=standalone
   REDIS_URL=redis://localhost:6379/0
   # 哨兵模式（REDIS_MODE=sentinel）：密码是分离的——
   # REDIS_PASSWORD 用于连接数据主节点，REDIS_SENTINEL_PASSWORD
   # 用于连接哨兵自身。
   # REDIS_SENTINELS=sentinel1:26379,sentinel2:26379
   # REDIS_SENTINEL_MASTER=mymaster
   # REDIS_PASSWORD=<master_password>
   # REDIS_SENTINEL_PASSWORD=<sentinel_password>
   # 集群模式（REDIS_MODE=cluster）：
   # REDIS_CLUSTER_NODES=node1:7000,node2:7001,node3:7002
   # REDIS_PASSWORD=<cluster_password>

   # etcd 配置（可选，通过 ETCD_ENABLED 开启）
   ETCD_ENABLED=false
   # ETCD_HOST=127.0.0.1
   # ETCD_PORT=2379
   # ETCD_PROTOCOL=http
   # ETCD_USERNAME=
   # ETCD_PASSWORD=
   # ETCD_LEASE_TTL=10

   # 限流：应用前方可信反向代理的跳数。
   # 0（默认）= 直接暴露；忽略 X-Forwarded-For（不可伪造）。
   # N > 0 = 取 X-Forwarded-For 从右数第 N 个地址。
   RATE_LIMIT_TRUSTED_PROXY_HOPS=0

   # CORS 配置
   CORS_ORIGINS=["http://localhost:3000","http://127.0.0.1:3000"]

   # 服务配置
   SERVER_HOST=0.0.0.0
   SERVER_PORT=7788

   # 日志配置
   LOG_FILE_NAME=app.log
   LOG_LEVEL=INFO
   LOG_FILE_SIZE=10485760
   LOG_BACKUP_COUNT=5
   ```

5. **运行应用**：
   ```bash
   pipenv run python api_server.py
   ```
   启动时会提示输入配置密码，用于解密敏感信息（JWT_SECRET、DATABASE_PASS）。
   对于非交互环境（systemd、Docker、CI），改用 `CONFIG_PASS` 环境变量提供密码：
   ```bash
   CONFIG_PASS=your_password pipenv run python api_server.py
   ```

## API 端点

| 方法 | 路径 | 认证 | 说明 |
|--------|------|------|-------------|
| GET | `/api/mock/hello` | 无 | 返回 "Hello World!" 消息 |
| POST | `/api/auth/login` | 无 | 用户登录，返回 JWT 令牌（限流：5 次/分钟） |
| POST | `/api/auth/refresh` | 无 | 刷新 JWT 令牌，旧令牌被吊销（限流：10 次/分钟） |
| POST | `/api/auth/logout` | Bearer | 登出，吊销当前令牌（限流：10 次/分钟） |
| GET | `/api/users/{user_id}` | Bearer | 获取用户信息 |
| POST | `/api/users` | Bearer | 创建新用户 |
| PUT | `/api/users/{user_id}` | Bearer | 更新用户信息 |
| DELETE | `/api/users/{user_id}` | Bearer | 删除用户 |

### 请求/响应示例

**登录**：
```json
POST /api/auth/login
{
  "username": "admin",
  "password": "admin123"
}
```
> **注意**：`admin/admin123` 是**仅限开发**的 mock 凭据。仅当 `MOCK_AUTH_ENABLED=true`
> （开发/测试默认值）时才被接受。生产配置强制 `MOCK_AUTH_ENABLED=false`，在接入
> 真实用户存储前会拒绝所有登录。

响应：
```json
{
  "access_token": "eyJhbGciOiJIUzI1NiIs...",
  "token_type": "bearer",
  "expires_in": 604800
}
```

**带认证的请求**：
```
GET /api/users/123
Authorization: Bearer eyJhbGciOiJIUzI1NiIs...
```

## 架构

### 中间件栈（由外到内）

1. **CORS 中间件** — 处理跨域请求
2. **错误处理中间件** — 捕获异常，返回通用 500 响应（不泄漏内部细节）
3. **数据库会话中间件** — 按请求管理数据库事务，成功提交、出错回滚，妥善处理连接池

### 认证流程

1. 客户端向 `/api/auth/login` 发送用户名/密码
2. 服务端校验密码（bcrypt），生成 JWT（HS256，7 天有效期）
3. 客户端在后续请求中携带 `Authorization: Bearer <token>`
4. 令牌校验同时检查 JWT 签名与 Redis 黑名单
5. `/api/auth/logout` 将令牌按剩余 TTL 加入 Redis 黑名单
6. `/api/auth/refresh` 吊销旧令牌并签发新令牌

### 加密

配置值使用启动时提供的配置密码，经 AES-256-GCM 加密：
- 通过 SHA-256 从配置密码派生 256 位密钥
- 每次加密使用 96 位随机 nonce（前置存储于密文）
- 认证标签（authentication tag）保证密文完整性

### 数据库自动重连

自定义的 `ReconnectMixinNew` 封装 Peewee 数据库驱动，在连接错误时自动重连（支持 MySQL/PostgreSQL/SQLite，带或不带连接池）。

### 后台线程

`ThreadManager` 管理具名守护线程，每线程带 `_stop_flag` 以支持单独优雅停止，并通过 `Application.global_stop` 支持整应用停机。

### Redis 拓扑

`RedisClient` 支持由 `REDIS_MODE` 选择的三种模式：

- **standalone**（默认）：通过 `REDIS_URL` 连接单节点，完全向后兼容。
- **sentinel**：通过 Redis Sentinel 实现高可用故障转移。设置 `REDIS_SENTINELS` 与 `REDIS_SENTINEL_MASTER`。密码**分离**：`REDIS_PASSWORD` 用于数据主节点，`REDIS_SENTINEL_PASSWORD` 用于哨兵自身。
- **cluster**：通过 `RedisCluster` 分片。设置 `REDIS_CLUSTER_NODES`。

后端宕机时构造不会导致启动崩溃：失败会被记录，操作降级（读取返回 `None`；限流器回退到内存存储）。停机走模式无关的 `close()`。

> **集群注意事项**：限流 Lua 脚本只操作单个 key，因此会在该 key 所属 slot 的节点上正确执行。集群下无法做跨 key 的*全局*限流（key 哈希到不同 slot）——每个 key 独立限流。

### etcd（可选）

`EtcdClient`（通过 `ETCD_ENABLED` 开启）是对 `etcd3-py` 的**同步**封装，使用 HTTP 网关（不依赖 grpcio）。它提供：

- **register(key, value, ttl)** — 授予租约并写入绑定租约的 key。
- **keep_alive(lease)** — 在后台 `NamedThread` 中续约（间隔约为 TTL/3）。
- **publish(topic, value, ttl)** — 在前缀下写入唯一的、绑定租约的 key（临时性，随租约过期）。
- **subscribe(prefix, callback)** — watch 一个前缀，将事件分发到 `callback(key, value, event_type)`。

发布/订阅基于**租约 + watch** 建模：一条消息是一个 `PUT`；其租约过期会表现为 `DELETE` 事件，因此订阅方应按 `event_type == "PUT"` 过滤。投递**不保证可靠**——在消息 TTL 过期之后才连上的订阅者将看不到它。KeepAlive 与 watch 运行在既有的 `thread_manager` 上；停机时先停止 watcher 与续约线程，再执行全局线程停止。

## 配置参考

| 变量 | 类型 | 默认值 | 说明 |
|----------|------|---------|-------------|
| USE_CONFIG | string | development | 环境选择器（`development`/`testing`/`production`） |
| CONFIG_PASS | string | - | 用于解密敏感信息的配置密码（环境变量，覆盖交互式输入） |
| JWT_SECRET | string | - | JWT 签名密钥（加密） |
| DATABASE_USER | string | - | 数据库用户名 |
| DATABASE_PASS | string | - | 数据库密码（加密） |
| DATABASE_HOST | string | localhost | 数据库主机 |
| DATABASE_PORT | int | 3306 | 数据库端口 |
| DATABASE_NAME | string | - | 数据库名 |
| DATABASE_CHARSET | string | utf8mb4 | 数据库字符集 |
| DATABASE_POOL_SIZE | int | 5 | 数据库连接池大小 |
| REDIS_MODE | string | standalone | Redis 拓扑：`standalone`/`sentinel`/`cluster` |
| REDIS_URL | string | redis://localhost:6379/0 | Redis 连接 URL（standalone 模式） |
| REDIS_PASSWORD | string | - | 数据节点密码（sentinel 的主节点、cluster 的各节点） |
| REDIS_SENTINELS | string | - | 哨兵地址 `host:port,host:port`（sentinel 模式） |
| REDIS_SENTINEL_MASTER | string | - | 被监控的主节点名（sentinel 模式） |
| REDIS_SENTINEL_PASSWORD | string | - | 连接哨兵自身的密码（sentinel 模式） |
| REDIS_CLUSTER_NODES | string | - | 集群节点地址 `host:port,host:port`（cluster 模式） |
| ETCD_ENABLED | bool | false | 启用 etcd 客户端 |
| ETCD_HOST | string | 127.0.0.1 | etcd 主机 |
| ETCD_PORT | int | 2379 | etcd 端口 |
| ETCD_PROTOCOL | string | http | etcd 协议（`http`/`https`） |
| ETCD_USERNAME | string | - | etcd 用户名（可选） |
| ETCD_PASSWORD | string | - | etcd 密码（可选） |
| ETCD_TIMEOUT | int | - | etcd 请求超时（秒，可选） |
| ETCD_LEASE_TTL | int | 10 | register/publish 的默认租约 TTL（秒） |
| RATE_LIMIT_TRUSTED_PROXY_HOPS | int | 0 | 用于提取客户端 IP 的可信反向代理跳数 |
| CORS_ORIGINS | list | ["http://localhost:3000"] | 允许的 CORS 来源 |
| SERVER_HOST | string | 0.0.0.0 | 服务绑定地址 |
| SERVER_PORT | int | 7788 | 服务端口 |
| LOG_FILE_NAME | string | app.log | 日志文件名 |
| LOG_LEVEL | string | INFO | 日志级别（DEBUG、INFO、WARNING、ERROR） |
| LOG_FILE_SIZE | int | 10485760 | 单个日志文件最大字节数 |
| LOG_BACKUP_COUNT | int | 5 | 日志备份文件数量 |

### 支持的环境

| 环境 | 配置文件 | 连接池大小 | 说明 |
|-------------|-------------|-----------|-------|
| 开发 | `.env.dev` | 5（默认） | 单连接或小连接池 |
| 测试 | `.env.testing` | 5（默认） | 隔离的测试数据库 |
| 生产 | `.env.prod` | 20 | 大连接池 |

### 指定环境

```bash
USE_CONFIG=production pipenv run python api_server.py
```

## 安全注意事项

- `admin/admin123` 登录是**仅限开发**的 mock；生产设置 `MOCK_AUTH_ENABLED=false`，在接入真实用户存储前拒绝所有登录
- 所有敏感配置值在写入 `.env` 文件前都应加密
- 配置密码在运行时输入，从不存储
- JWT 令牌默认 7 天过期
- 可在登出时通过 Redis 黑名单吊销令牌
- 密码在存储前使用 bcrypt 哈希
- 登录端点限流以防暴力破解
- 生产环境应限制 CORS 来源
- 错误响应从不泄漏内部异常细节

## 测试

```bash
# 运行全部测试
python -m unittest discover tests

# 运行指定测试文件
python -m unittest tests.test_auth_service
python -m unittest tests.test_password_tools
python -m unittest tests.test_user_service
```

## 许可证

本项目采用 MIT 许可证 —— 详见 LICENSE 文件。