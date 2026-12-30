# command-platform Mock 离线站点包

本包提供一个预构建的 `linux/amd64` 站点镜像、单服务 Compose、站点配置模板、宿主机操作入口和现场说明。运行时不需要 Git 工作区、Python、uv、Node、pnpm 或联网下载。

## 包内文件

| 路径 | 用途 |
|---|---|
| `README.md` | 主机要求、首次安装、演示、停站和限制 |
| `command-platform.tar` | 单一站点镜像归档，导入后不需要在线拉取 |
| `compose.yaml`、`.env.example` | 单服务 Compose 与站点环境变量模板 |
| `config/` | Router、四个服务、三设备和唯一 `frames.yaml` 模板 |
| `guide/` | 身份材料准备、日常操作和异常诊断说明 |
| `bin/preflight` | 安装前校验包、镜像、端口、配置和身份材料 |
| `bin/status` | 有界等待并报告 `READY`、`STARTING`、`DRAINING`、`FAULT` 等状态 |
| `bin/stop-site` | 仅在业务服务有序收尾后停止 Supervisor 和容器 |
| `manifest.json` | 候选提交、镜像 ID、组件版本、插件清单和配置摘要 |
| `SHA256SUMS` | 除自身外全部包文件的相对路径校验值 |
| `reports/` | 外置验证摘要、证据索引和独立人员签收的空白模板 |

## 主机要求

- 当前阶段已在 Ubuntu 20.04.2 LTS x86_64、Docker Engine 24.0.7、Compose v2.35.1 上完成实测，镜像平台为 `linux/amd64`。
- 当前阶段只需本机回环网络与本机浏览器；可信局域网异机访问属于扩展配置。
- 原完整外场交付目标为断网、空镜像缓存的全新 Ubuntu 22.04 x86_64 主机；该扩展目标尚未执行。
- 操作主机和浏览器准备由操作者负责；包内不包含操作系统、容器运行时或浏览器。
- 首次部署前按 [身份材料说明](guide/site-secrets.md) 在包外准备站点 CA 与五个角色材料。包内不包含任何私钥。

## 首次安装

在全新解包目录中执行：

```bash
sha256sum -c SHA256SUMS
docker load --input command-platform.tar
docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' \
  "$(awk -F= '$1 == "PLATFORM_IMAGE" { print substr($0, index($0, "=") + 1) }' .env.example)"
test ! -e .env
cp .env.example .env
```

按 [身份材料说明](guide/site-secrets.md) 准备包外凭据，然后编辑 `.env`：

- `COMPOSE_PROJECT_NAME` 应为本站点唯一的小写项目名；包模板为 `command-platform`。
- `PLATFORM_IMAGE` 必须保持与 `manifest.json` 中的镜像引用一致，不得改成 `latest`。
- `WEB_BIND_IP` 默认 `127.0.0.1`。需要异机访问时填写本机在可信局域网中的明确 IP，并配合主机防火墙限制来源；不得使用 `0.0.0.0` 或 `::`。
- `SITE_SECRETS_DIR` 必须是包目录之外的绝对路径。
- `SITE_CONFIG_DIR` 默认 `./config`，也可指向操作者维护的配置副本。

执行安装前检查并启动：

```bash
bash bin/preflight
docker compose --env-file .env -f compose.yaml up -d --no-build --pull never
docker compose --env-file .env -f compose.yaml exec -T command-platform \
  /usr/bin/supervisorctl -c /etc/command-platform/supervisord.conf status </dev/null
bash bin/status --wait 60
```

只有 `sha256sum`、`bin/preflight` 和 `bin/status` 全部成功后才打开工作台。当前阶段默认本机地址为 `http://127.0.0.1:8080`；显式配置可信局域网地址后，使用该地址和同一端口访问。仅 Web Gateway 对外发布，Router、业务服务、指标端口和管理 socket 均不发布到宿主机。

## 演示、停站和换版

最短演示步骤和两种访问模式见 [操作说明](guide/operations.md)。排错、状态含义和未决操作处理见 [诊断说明](guide/diagnostics.md)。

正常停站：

```bash
bash bin/stop-site
docker compose --env-file .env -f compose.yaml down --remove-orphans
```

`bin/stop-site` 会在活动任务、占用资源或未核实清理存在时返回非零，并保持容器及下游服务可用。只有命令成功退出 0 后才执行 `compose down`。

换版前先保存脱敏配置和诊断结果并完成正常停站。新版本使用对应新包和其 manifest 中的镜像引用重新预检；本包不迁移 Task、Goal、Claim 或请求判重记录。

## 外层实测报告与独立签收

`reports/` 内的三个文件是原包自带的空白模板。实测时先将模板复制到原包之外的独立交付
目录，再填写候选提交、`manifest.json` 与 `SHA256SUMS` 的 SHA-256、镜像 ID、脱敏配置
差异、命令、退出码和证据位置。原包及其 `SHA256SUMS` 必须保持不变；不得回写已测原包后
继续沿用旧摘要。

当前本机 Mock 阶段只要求本机单容器部署、本机浏览器访问和三台 Mock 设备；A8-02、A8-04、A8-05、A8-07、A8-09 及 A8-03/A8-06 的本机范围已实测通过。`A8-01` 断网空缓存 Ubuntu 22.04、真实异机 `A8-03/A8-06` 和独立人员 `A8-08` 属于完整外场扩展验收，当前阶段不要求，未执行时不得写成通过。若进行完整外场交付，仍需按原条件补充证据。

## 已知限制

- 当前阶段在 Ubuntu 20.04.2 x86_64 上完成实测；仅支持 `linux/amd64` 单容器、单站点、单用户、单次连续内存运行。完整外场 Ubuntu 22.04 目标尚未执行。
- 无进程自动重启、运行态持久化、断点恢复、热升级、多站点调度或真实设备接入。
- 不提供页面登录或按人授权；可访问工作台的浏览器共享同一单用户操作能力。
- 站点配置、身份材料、运行状态、日志和实际验收报告不写入镜像或基础包；最终实测报告随原包另存，并引用原包校验值。
