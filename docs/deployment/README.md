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

## 保留数据升级现有部署

仓库的 Compose 配置从当前目录的 `.env` 加载配置，并把宿主机的 `./data/` 挂载到容器的 `/data`。升级时保留这两项，原有设置、违规记录和 SQLite 数据会继续使用。以下步骤适用于该挂载方式。

1. 在旧部署目录确认 `.env` 和 `data/` 存在。停止容器后，将两项一起备份到 Web 站点目录之外，尤其是部署在宝塔网站目录下时。下面的备份命令适用于仓库默认的容器名称：

   ```bash
   docker stop tg-group-guard
   backup_dir="$(mktemp -d /var/tmp/tg-group-guard-backup.XXXXXXXX)" &&
     cp -a -- .env data "$backup_dir/" &&
     printf '备份目录：%s\n' "$backup_dir"
   ```

   确认命令成功后再继续。如果容器已停止，可直接运行备份部分。如果使用自定义数据库路径或挂载位置，先确认并备份实际的数据目录。

2. 更新源码。在原目录更新时保留原有 `.env` 和 `data/`。如果换到新目录部署，先将备份中的 `.env` 和完整的 `data/` 复制到新目录的 Compose 文件旁。新目录缺少 [Web 静态资源](web-assets.md) 时，先执行 `bash download-web-assets.sh`。

3. 在更新后的部署目录执行以下命令。只有确认 `tg-group-guard-backup` 是可以删除的旧容器时，才执行删除它的那一行。`docker builder prune -af` 会清理当前 Docker 构建器的所有未使用缓存，包括其他项目的缓存。只想为本项目无缓存重建时，可以跳过该行。

   ```bash
   docker stop tg-group-guard 2>/dev/null || true
   docker rm -f tg-group-guard 2>/dev/null || true
   docker rm -f tg-group-guard-backup 2>/dev/null || true
   docker builder prune -af
   docker compose build --no-cache --pull bot && \
     docker compose up -d --no-deps bot
   ```

4. 运行 `docker compose logs --tail=100 bot`，确认机器人和 Web 后台启动。登录后检查原有设置和违规记录。若构建或启动失败，保留已备份的 `.env` 和 `data/`，排查错误后再重试。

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
