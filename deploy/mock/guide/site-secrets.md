# 站点角色身份材料

正式站点通过 `SITE_SECRETS_DIR` 只读挂载 CA 与五组身份材料。镜像内固定使用下列 UID；宿主目录须在启动前完成所有权与权限设置，`check-site --preflight` 会拒绝缺失、符号链接、错误所有者或过宽权限。

| 角色 | 容器用户与 UID | 目录 | 证书 CN / SAN |
|---|---|---|---|
| Router | `router` / 10001 | `router/server.pem`、`router/server.key` | `server` 证书 SAN 必须包含 `IP:127.0.0.1` |
| Resource Manager | `resource-manager` / 10002 | `resource-manager/client.pem`、`client.key` | `resource-manager` |
| Device Manager | `device-manager` / 10003 | `device-manager/client.pem`、`client.key` | `device-manager` |
| Task Control | `task-control` / 10004 | `task-control/client.pem`、`client.key` | `task-control` |
| Web Gateway | `web-gateway` / 10005 | `gateway/client.pem`、`client.key` | `gateway` |

共享 CA 位于 `ca.pem`。目录布局如下：

```text
site-secrets/
├── ca.pem
├── router/
│   ├── server.pem
│   └── server.key
├── resource-manager/
│   ├── client.pem
│   └── client.key
├── device-manager/
│   ├── client.pem
│   └── client.key
├── task-control/
│   ├── client.pem
│   └── client.key
└── gateway/
    ├── client.pem
    └── client.key
```

权限要求：

- `site-secrets/` 为 `0755`，不得允许组或其他用户写。
- `ca.pem` 为 `0444`。
- 每个角色目录为其对应 UID 所有、`0700` 或 `0500`，不得允许组或其他用户访问。
- 每个证书与私钥为其对应 UID 所有、`0400`；不得提交到仓库或打入镜像。

可在部署主机以 root 调整独立身份材料目录：

```bash
set -euo pipefail
: "${SITE_SECRETS_DIR:?set SITE_SECRETS_DIR}"
chown root:root "$SITE_SECRETS_DIR"
chmod 0755 "$SITE_SECRETS_DIR"
chown root:root "$SITE_SECRETS_DIR/ca.pem"
chmod 0444 "$SITE_SECRETS_DIR/ca.pem"
chown -R 10001:10001 "$SITE_SECRETS_DIR/router"
chown -R 10002:10002 "$SITE_SECRETS_DIR/resource-manager"
chown -R 10003:10003 "$SITE_SECRETS_DIR/device-manager"
chown -R 10004:10004 "$SITE_SECRETS_DIR/task-control"
chown -R 10005:10005 "$SITE_SECRETS_DIR/gateway"
chmod 0700 \
  "$SITE_SECRETS_DIR/router" \
  "$SITE_SECRETS_DIR/resource-manager" \
  "$SITE_SECRETS_DIR/device-manager" \
  "$SITE_SECRETS_DIR/task-control" \
  "$SITE_SECRETS_DIR/gateway"
chmod 0400 \
  "$SITE_SECRETS_DIR/router/server.pem" \
  "$SITE_SECRETS_DIR/router/server.key" \
  "$SITE_SECRETS_DIR/resource-manager/client.pem" \
  "$SITE_SECRETS_DIR/resource-manager/client.key" \
  "$SITE_SECRETS_DIR/device-manager/client.pem" \
  "$SITE_SECRETS_DIR/device-manager/client.key" \
  "$SITE_SECRETS_DIR/task-control/client.pem" \
  "$SITE_SECRETS_DIR/task-control/client.key" \
  "$SITE_SECRETS_DIR/gateway/client.pem" \
  "$SITE_SECRETS_DIR/gateway/client.key"
```

Router 配置在 `/run/site-secrets` 内只读取 `ca.pem` 与 `router/`；每个业务进程只读取共享 CA 和自己的 `client.pem`/`client.key`。私钥不得放到配置目录或通过环境变量传递。
