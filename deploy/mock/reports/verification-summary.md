# 候选包验证摘要（模板）

本文件随原始站点包交付，不写入实测凭据或原始现场日志。

| 项目 | 记录 |
|---|---|
| 包版本 | `<version>` |
| 包目录或归档 SHA-256 | `<bundle-digest>` |
| 候选提交 | `<source-commit>` |
| 镜像引用与 ID | `<image-ref>` / `<image-id>` |
| 验证主机系统与架构 | `<os-and-arch>` |
| Docker Engine / Compose 版本 | `<versions>` |
| 浏览器与版本 | `<browser>` |
| 访问模式 | `local` / `lan` |
| 脱敏配置差异 | `<differences-or-none>` |
| 前序自动化证据 | 引用原包 `SHA256SUMS`、CI 运行和报告路径 |
| 独立签收状态 | `NOT_RUN` / `BLOCKED` / `PASS` / `FAIL` |

验证者应保留原始包不变。实测记录、日志摘录和签收表单独存放，并引用原包 `SHA256SUMS` 的摘要。
