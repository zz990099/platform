# Phase 8 交付包验收

本目录的 `phase8_acceptance` 用例从已构建的离线包启动真实站点，并在容器外运行系统 Chrome。它们不向运行镜像加入测试开关、控制目录或 Playwright；常规覆盖率作业通过 marker 排除这些外部验收用例，正式验收必须显式运行。

## 输入与前置条件

- `BUNDLE_DIR` 指向不可修改的离线包目录；包内应有 `SHA256SUMS`、`manifest.json` 和 `command-platform.tar`。
- 本机已安装 Docker Engine、Compose v2、Google Chrome、Node/pnpm 与仓库锁定依赖。
- `test_browser.py` 的 `--site-url` 指向已按包说明准备好的运行站点；`local` 模式要求回环地址，`lan` 模式要求显式非回环地址。
- A8-01 只在独立、断外网、空镜像缓存的全新 Ubuntu 22.04 x86_64 主机上执行；操作者确认条件后设置 `PHASE8_A8_01_TARGET=1`。未设置时该测试保持跳过，不计为通过。

临时 CA 与角色证书只在测试临时目录生成，容器角色 UID 由目标镜像设置；结束后先恢复临时目录所有权再删除，不写入包、仓库或提交。

## 运行入口

先验证离线包与 A8-02 启动前正负例：

```bash
uv run --locked pytest -q \
  tests/integration/phase8/test_bundle.py \
  --bundle-dir "$BUNDLE_DIR" -k 'not a8_01'
```

在确认满足空缓存离线目标主机条件后执行 A8-01：

```bash
PHASE8_A8_01_TARGET=1 uv run --locked pytest -q \
  tests/integration/phase8/test_bundle.py \
  --bundle-dir "$BUNDLE_DIR" -k a8_01
```

用交付包启动隔离站点，运行浏览器、指标、日志、停站重装与五种进程退出：

```bash
uv run --locked pytest -q \
  tests/integration/phase8/test_isolated_site.py \
  --bundle-dir "$BUNDLE_DIR" -s
```

对已运行站点只执行外部浏览器流程：

```bash
uv run --locked pytest -q \
  tests/integration/phase8/test_browser.py \
  --site-url "$SITE_URL" --access-mode local -s

uv run --locked pytest -q \
  tests/integration/phase8/test_browser.py \
  --site-url "$LAN_SITE_URL" --access-mode lan -s
```

浏览器脚本只调用正式 HTTP、WS、页面交互和同源静态资源，不依赖 `PHASE6_CONTROL_DIR` 或任何测试端点。脚本记录 WS `ready` 必须先于首次四组只读响应，检查三设备、三视图与跨系坐标，执行导航成功、冲突、协作取消、再次执行、刷新和断线重连，并确认重连不产生额外任务 POST。

## 与验收编号的关系

- `test_bundle.py`：A8-01 目标主机离线导入；A8-02 正例、旧站点拒绝、缺失 `.env`/凭据、校验篡改、错误镜像、通配绑定、端口占用、非法 frames 与错误平台。
- `test_browser.py`：对显式站点执行 A8-03 至 A8-06 的浏览器与同源链路；在可信局域网异机上运行 `lan` 模式并由操作者记录主机身份，才满足 A8-06 的异机证据。
- `test_isolated_site.py`：在包外脚本可控的独立包副本上另核对内部 Prometheus 和日志关联、A8-07 停站/重装、A8-09 五个进程异常退出。该脚本读取容器内部指标和日志，不开放额外宿主端口。

测试结束后的 `main` 与验收状态由阶段记录引用 JUnit/本地证据目录填写；跳过项和缺少外部主机的项必须保持 `BLOCKED`/`NOT_RUN`，不得用本机结果替代独立签收。

## 外层报告与独立签收

随包的 `reports/verification-summary.md`、`reports/evidence-index.md` 和
`reports/independent-signoff.md` 是不可变原包内的空白模板。正式验收时将模板复制到原包
之外的报告目录填写，登记原包 `manifest.json`、`SHA256SUMS` 与镜像摘要，并关联同一候选
的 A7-01–A7-10 与 A8-01–A8-09。不得修改已测原包后继续引用旧摘要。

`A8-01` 的目标主机条件、第二台获准主机上的 `A8-06` 真实写入与重连，以及 `A8-08`
独立人员签收各有独立证据要求。自动化测试、本机显式局域网 IP 和同机标签页都不能替代
这些外部条件；缺少证据时对应结果保持 `BLOCKED` 或 `NOT_RUN`。
