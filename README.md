# Telegram Group Guard Bot

Telegram 群组管理机器人。支持数学题和 Cloudflare Turnstile 入群验证、违禁词与链接拦截、图片 OCR、关键词自动回复，以及中文 Web 管理后台。

## 快速开始

在 [BotFather](https://t.me/BotFather) 创建机器人。下载源码，在仓库根目录执行：

```bash
cp .env.example .env
```

首次部署请填写 `BOT_TOKEN`、`ADMIN_IDS` 和强 `ADMIN_PASSWORD`。配置后下载 Web 静态资源，再构建并启动：

```bash
bash download-web-assets.sh
docker compose up -d --build
```

仓库 Compose 将后台绑定到宿主机的 `127.0.0.1:18081`。把机器人加入群组，按启用的功能授予删除消息、限制成员及管理入群申请等权限。

- [文档目录](docs/README.md)
- [Docker 部署、更新和环境变量](docs/deployment/README.md)
- [Nginx 反向代理与客户端 IP](docs/deployment/reverse-proxy.md)
- [群组管理与后台使用](docs/guides/admin.md)
- [Cloudflare Turnstile 入群验证](docs/CLOUDFLARE_TURNSTILE_VERIFICATION.md)

## 项目结构

- `app/` 包含机器人和 Web 后台。后端使用 Python、Flask 与 SQLite。
- `docs/` 包含部署、功能和历史说明。
- `tests/` 包含回归测试。

## 支持项目

如果这个项目对你有帮助，欢迎请作者喝杯咖啡。

![打赏码](assets/donation.jpg)

## 许可证

[MIT](LICENSE)
