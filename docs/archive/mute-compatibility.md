# 禁言兼容性修复记录

> 历史版本说明。当前部署步骤见 [Docker 部署指南](../deployment/README.md)。

修复 ChatPermissions 不兼容参数 can_send_media_messages，改为细分媒体权限；增加禁言及验证入口日志。
注意：禁言失败时为防止广告仍会移出用户，需确认机器人拥有“限制成员/封禁成员”权限。
备份现有 .env 与 data，不要用压缩包覆盖它们。
