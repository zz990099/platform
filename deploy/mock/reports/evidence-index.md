# 验证证据索引（外层实测报告模板）

将本表复制到原包之外填写，原包及其 `SHA256SUMS` 保持不变。每项必须引用同一候选的
`manifest.json`、镜像 ID、原包 `SHA256SUMS` 摘要及实际输出；不得用后续提交、不同镜像或
本机结果替代缺失的外部证据。

## 候选身份

| 字段 | 记录 |
|---|---|
| 候选提交 | `<source commit>` |
| 镜像引用与 ID | `<image-ref>` / `<image-id>` |
| `manifest.json` SHA-256 | `<digest>` |
| `SHA256SUMS` SHA-256 | `<digest>` |
| `command-platform.tar` SHA-256 | `<digest>` |
| 脱敏配置差异 | `<differences-or-none>` |

## 同候选前序验收

| 验收项 | 结果 | 责任切片 | 执行时间 | 主机/浏览器 | 关键证据与校验值 | 备注 |
|---|---|---|---|---|---|---|
| A7-01 提交未知与判重 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-02 | | | | |
| A7-02 记录过期与占用保留 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-02 | | | | |
| A7-03 结果等待与过期 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-02 | | | | |
| A7-04 取消与停止未确认 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-03 | | | | |
| A7-05 同任务独立引用 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-03 | | | | |
| A7-06 容量触顶与控制进展 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-04 | | | | |
| A7-07 慢连接与快照恢复 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-04 | | | | |
| A7-08 正常关闭边界 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-05 | | | | |
| A7-09 角色权限与调用边界 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-05 | | | | |
| A7-10 连续 3600 秒混合运行 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P7-06 | | | | 使用实际候选镜像与正常站点配置 |

## Phase 8 验收

| 验收项 | 结果 | 责任切片 | 执行时间 | 主机/浏览器 | 关键证据与校验值 | 备注 |
|---|---|---|---|---|---|---|
| A8-01 Ubuntu 22.04 空缓存断网导入 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-04 | | | | 未在目标主机执行时保持 `BLOCKED` |
| A8-02 启动前检查正负例 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-02、P8-04 | | | | |
| A8-03 全站启动、只读就绪与访问模式 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-02、P8-05 | | | | 含默认异机不可达与显式可信局域网访问 |
| A8-04 浏览器导航成功 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-05 | | | | |
| A8-05 冲突、取消与再次使用 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-05 | | | | |
| A8-06 异机刷新、重连与诊断 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-05 | | | | 必须来自第二台获准主机上的实际写入与重连 |
| A8-07 活动任务停站与重装 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-03、P8-05 | | | | |
| A8-08 独立人员按说明复现 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-06 | | | | 填写独立签收表路径；禁止开发者代签 |
| A8-09 五进程异常退出 | `<PASS/FAIL/BLOCKED/NOT_STARTED>` | P8-03、P8-05 | | | | 五个变体分别列出证据 |

## 逐项命令与输出

| 验收项 | 实际命令或操作 | 退出码或结果 | 证据路径与 SHA-256 | 脱敏检查 |
|---|---|---|---|---|
| | | | | |

## 缺口登记

| 验收项 | 状态 | 缺口 | 所需外部条件或后续动作 |
|---|---|---|---|
| | `BLOCKED` / `NOT_STARTED` | | |

结果为 `PASS` 时必须有可复查的原始输出或报告、对应候选身份和命令上下文。跳过、缺少目标
主机、缺少第二台主机或缺少独立签收均不能登记为 `PASS`。
