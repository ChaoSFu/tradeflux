---
name: feedback-git-workflow
description: 验证后默认提交、推送 GitHub，并在交付时给出部署指令
metadata:
  type: feedback
---

代码改动验证通过后，默认提交本次任务的改动并推送到 GitHub。确认推送成功后，在最终回复附上提交链接、可直接复制的部署指令和验证方式；根据改动决定是否需要安装依赖、构建前端、迁移数据库或重启服务。

现有生产环境使用 `/opt/code/tradeflux`、`main` 分支和 `tradeflux` systemd 服务。默认只提供部署指令，不代为部署。仅文档改动不需要构建或重启，直接说明即可。

只提交本次任务范围内的改动。用户要求只分析、只给方案或暂不提交时，按当次要求执行。
