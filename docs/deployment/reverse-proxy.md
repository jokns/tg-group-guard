# 反向代理下记录客户端 IP

如果宿主机上的 Nginx 通过 Docker 映射端口访问后台，登录日志可能显示 Docker 网关地址。先确认该地址是容器看到的代理连接来源，再在 Compose 使用的 `.env` 中配置：

```dotenv
TRUSTED_PROXY_IP=172.20.0.1
```

将示例地址换成实际代理 IP，并让后台的 Nginx 转发规则设置客户端地址：

```nginx
proxy_set_header X-Forwarded-For $remote_addr;
```

后端端口使用仓库 Compose 的本机绑定 `127.0.0.1:18081:8080`。如果 Nginx 前面还有 CDN 或其他代理，先在 Nginx 配置其可信来源，使 `$remote_addr` 代表访客地址。应用只信任配置的单个代理 IP，登录锁定和新日志都使用解析出的客户端地址。已有日志会保留原来记录的地址。

如果后台显示 Cloudflare 节点 IP，在 Nginx 的站点配置中设置 `real_ip_header CF-Connecting-IP;`，并通过 `set_real_ip_from` 添加 Cloudflare 官方 IPv4 和 IPv6 网段。[Cloudflare 官方 IP 网段](https://www.cloudflare.com/ips/)

用 `nginx -t` 检查配置，验证通过后重载 Nginx。如果修改了 `.env`，运行 `docker compose up -d` 让容器加载新配置。通过域名重新登录，在「系统与操作日志」查看新记录。
