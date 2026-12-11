# Docker 部署与更新

## 首次部署

需要 Docker、Docker Compose 和用于下载静态资源的 `curl`。在源码根目录复制配置模板：

```bash
cp .env.example .env
```

编辑 `.env`，填写 [BotFather](https://t.me/BotFather) 提供的 `BOT_TOKEN`、管理员的 Telegram 数字 ID 和首次启动使用的强密码。然后运行：

```bash
bash download-web-assets.sh
docker compose up -d --build
docker compose logs --tail=100 bot
```

仓库的 [Compose 配置](../../docker-compose.yml) 将后台映射到宿主机的 `127.0.0.1:18081`，并将 SQLite 持久化在项目的 `data/`。从外部访问后台时，可使用 [Nginx 反向代理](reverse-proxy.md)。

将机器人加入群组并授予删除消息、限制成员和封禁成员权限。使用申请入群验证时，还需要审核入群申请的权限。参见 [入群验证指南](../guides/join-verification.md)。

## 使用已发布的镜像

原部署说明中的镜像为 `ywsj/tg-group-guard`。使用前确认镜像标签包含所需功能。准备好同样的 `.env` 后，可运行：

```bash
docker run -d --name tg-group-guard --restart always \
  --env-file .env \
  -v "$PWD/data:/data" \
  -p 127.0.0.1:18081:8080 \
  ywsj/tg-group-guard:latest
```

已构建的镜像应包含所需的静态资源。从当前仓库部署改动时，使用上面的源码构建步骤。

## 升级现有部署

1. 备份 `.env` 和 `data/`。可通过后台导出数据库，或先停止容器再复制完整数据目录。
2. 更新源码并保留原有配置和数据。轮询模式下，同一个 Bot Token 同时只运行一个容器。
3. 如果新源码目录缺少 [Web 静态资源](web-assets.md)，先运行 `bash download-web-assets.sh`。
4. 运行 `docker compose up -d --build`，随后检查 Docker 日志和后台登录。

## 环境变量

| 变量 | 默认值 | 用途 |
| --- | --- | --- |
| `BOT_TOKEN` | 必填 | BotFather 提供的机器人 Token |
| `ADMIN_IDS` | 无 | 管理员 Telegram 数字 ID，多个用英文逗号分隔 |
| `ADMIN_PASSWORD` | 首次部署必填 | 初始化 Web 后台密码，首次部署禁止使用 `admin` |
| `WEB_SECRET` | 每次启动随机生成 | Web 会话密钥。可设置固定的随机值，使重启后已有会话继续有效 |
| `DB_PATH` | `/data/bot.db` | SQLite 数据库路径 |
| `ALLOWED_CHAT_IDS` | 无 | 群组白名单，多个群组 ID 用英文逗号分隔 |
| `VERIFY_TIMEOUT` | `60` | 通用验证超时设置的默认值，单位为秒 |
| `MAX_WARNINGS` | `3` | 默认警告上限 |
| `MUTE_DURATION` | `300` | 默认违规禁言时长，单位为秒 |
| `TRUSTED_PROXY_IP` | 无 | 容器看到的单个可信反向代理 IP |

依赖版本见 [requirements.txt](../../requirements.txt)。
