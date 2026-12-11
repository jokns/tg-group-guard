# Web 静态资源

后台通过 Waitress 提供服务，Bootstrap 5.3.0 和 Bootstrap Icons 1.11.0 由容器本地提供。

首次从源码构建，或更新源码后缺少 `app/web/static/vendor/` 时，在仓库根目录运行：

```bash
bash download-web-assets.sh
docker compose up -d --build
```

[下载脚本](../../download-web-assets.sh) 会下载 Bootstrap 的 CSS、JavaScript 和图标字体。构建过程会检查所需文件是否存在且非空。

容器启动后可检查样式文件：

```bash
curl -I http://127.0.0.1:18081/static/vendor/bootstrap/css/bootstrap.min.css
```

预期返回 HTTP 200。若后台没有样式、图标或下拉菜单，检查构建是否包含这些文件。
