# 候选包验证摘要（外层实测报告模板）

本文件是随原包交付的空白模板。请将模板复制到原包之外的独立交付目录填写，
不要改写已经验证过的原包或重新计算后继续沿用旧校验值。所有字段均只填写脱敏信息，
并只引用同一候选的制品与验收证据。

当前本机 Mock 阶段只要求本机单容器部署、本机浏览器访问和三台 Mock 设备。A8-01、真实异机 A8-03/A8-06、A8-08 属于完整外场扩展验收，当前阶段不要求；填写本机阶段报告时应在未决项中注明，不能计为已通过。

## 候选与制品身份

| 字段 | 记录 |
|---|---|
| 最终结论 | `PASS` / `FAIL` / `BLOCKED` / `NOT_STARTED` |
| 包版本 | `<version>` |
| 候选提交 | `<40-character source commit>` |
| `manifest.json` SHA-256 | `<digest>` |
| `SHA256SUMS` SHA-256 | `<digest>` |
| `command-platform.tar` SHA-256 | `<digest>` |
| 镜像引用与 ID | `<image-ref>` / `<image-id>` |
| 目标平台 | `linux/amd64` |
| 前序同候选报告 | `<external paths and hashes>` |
| 外部实测报告目录 | `<path outside the immutable package>` |

## 验证环境

| 字段 | 记录 |
|---|---|
| 部署主机系统、版本与架构 | `<os-and-arch>` |
| Docker Engine / Compose 版本 | `<versions>` |
| 浏览器名称、版本与运行主机 | `<browser-and-host>` |
| 访问模式 | `local` / `lan` |
| 异机主机关系与来源限制 | `<second-host identity, address, firewall>` |
| 断网与空缓存条件 | `<confirmed / not confirmed / not applicable>` |
| 脱敏配置差异 | `<differences from bundled templates, or none>` |

## 验收结果

| 范围 | 通过 | 阻塞或未运行 | 说明 |
|---|---:|---:|---|
| 同候选 Phase 7（A7-01–A7-10） | `<n>` | `<n>` | A7-10 必须对实际候选镜像和正常站点配置留证 |
| Phase 8（A8-01–A8-08） | `<n>` | `<n>` | 当前本机阶段不要求 A8-01、真实异机 A8-03/A8-06 和 A8-08；完整外场交付时才需各自现场证据 |
| Phase 8（A8-09 五个变体） | `<n>` | `<n>` | 五个变体分别登记，不能以一个总数替代 |

完整逐项结果、命令、退出码和证据位置填写在 `evidence-index.md`；完整外场交付的独立操作员签收填写在
`independent-signoff.md`。`BLOCKED`、`NOT_RUN`、跳过项和缺证据项不得计入通过；当前阶段范围外或未执行的扩展项必须明确标注。

## 复现命令与退出码

| 命令或操作 | 主机 | 退出码或结果 | 证据 |
|---|---|---:|---|
| `sha256sum -c SHA256SUMS` | | | |
| `docker load --input command-platform.tar` | | | |
| `bash bin/preflight` | | | |
| `docker compose ... up -d --no-build --pull never` | | | |
| `bash bin/status --wait 60` | | | |
| `bash bin/stop-site` | | | |
| 浏览器 `local` 流程 | | | |
| 浏览器 `lan` 流程（第二台主机） | | | |
| `test_isolated_site.py` | | | |

## 范围外项与边界

| 项目 | 状态 | 具体原因 | 解除条件 |
|---|---|---|---|
| A8-01 目标主机离线导入 | 当前阶段不要求 | 仅完整外场扩展需要 | 断网空缓存 Ubuntu 22.04 目标主机 |
| A8-03/A8-06 真实异机访问 | 当前阶段不要求 | 仅完整外场扩展需要 | 第二台获准主机 |
| A8-08 独立人员签收 | 当前阶段不要求 | 仅完整外场扩展需要 | 独立操作员 |
| A7-10 最终候选镜像复验 | | | |
| 其他 | | | |

本报告只证明所列候选、环境和配置的结果，不将受保护的单机 Mock 演示外推为真实设备、
跨重启恢复、公网部署或多用户授权已经验收。
