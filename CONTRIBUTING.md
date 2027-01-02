# 开发与协作入口

本仓库采用公开单仓。协作、GitHub MCP、SSH、PR 审查与合并规则以 [AGENTS.md](AGENTS.md) 为准，设计与验收以 [docs/README.md](docs/README.md) 为准。本文命令与包路径描述当前 Stage 1 实现。Stage 2 的设计已冻结，完整方案见 [阶段索引](docs/stage2/README.md)、[实施路线](docs/stage2/00.roadmap.md) 与[联合自审](docs/stage2/records/reviews/21.phase8-implementation-joint-review.md)。开工前先核实文档已合入实际 main、当前 CI、用户明确授权、对应 Phase 门禁；从 [Phase 0 实施方案](docs/stage2/implementation/00.phase0-repository-restructure.md) 开始，最终按 [Phase 8 实施方案](docs/stage2/implementation/08.phase8-reliability-and-delivery.md) 收口。未获得开工授权时只做文档或无外部副作用的设计验证。Phase 0 实际迁移时按切片同步更新本文和实际检查入口，不提前将目标目录当作现状。

## 本地环境

- Python 3.12（`.python-version` 固定为 `3.12.13`）
- uv `0.11.23`
- Buf `1.76.0`；Python/pyi 生成使用锁定 `grpcio-tools==1.86.1`（libprotoc 35.1），由 `scripts/protoc` 交给 Buf
- Docker Engine 与 Compose v2（隔离 Router 与后续部署使用）
- Node 18 与 pnpm（Web 阶段使用）

仓库工具版本记录在 [toolchain.lock.json](toolchain.lock.json)。先在宿主或固定镜像中安装工具，再在仓库根目录运行：

```bash
uv python install 3.12.13
uv sync --all-packages --locked
```

## 包边界

- `middleware/sdk/`：通信 SDK，仅依赖 Zenoh 与 Protobuf，不依赖 Action 工具、空间工具或业务内部包。
- `modules/common/contracts/`：公共 geometry 与 TaskHeader 契约，仅依赖 Protobuf。
- `modules/device_manager/contracts/`：设备目录与导航契约及 DeviceCatalog 绑定，依赖 common contracts、SDK 与 Protobuf。
- `modules/resource_manager/contracts/`：资源 Claim 协议及纯校验绑定，依赖 SDK 与 Protobuf。
- `modules/task_control/contracts/`：通用任务状态与控制 Service 协议及绑定，依赖 SDK 与 Protobuf。
- `modules/task_control/tasks/builtin/contracts/`：内置任务参数契约，依赖 common contracts 与 Protobuf。
- `examples/phase1/contracts/`：独立教学协议，依赖 SDK 与 Protobuf；不得进入生产站点闭包。
- `applications/inspection/contracts/`：Stage 2 独立示例根契约，提供 `command_platform.inspection.v1` 与 `inspection/execute` 的公开 `ActionSpec`；只依赖 common contracts、SDK 与 Protobuf，不进入平台生产协议。
- `applications/inspection/server/`：Stage 2 独立示例 Server，构造时不读取 XML，以代码树和 `ActionNode` 调用 `navigation/navigate`；只依赖行为树、公开契约、SDK 与 `py_trees`，不依赖业务 Core、Mock、Web 或工作区源码。
- `modules/common/runtime/`：四个应用共用的站点本地接纳与关闭控制、日志和指标包，仅依赖 Python 标准库。SDK、契约、工具、空间包与插件不依赖该包，见[交付设计](docs/stage1/design/09.mock-delivery.md)。
- `modules/common/behavior_tree/`：Stage 2 行为树公共包，提供组合式 `BtActionServer`、异步 `ActionNode` 叶节点、每 Goal 的 Blackboard、作用域/操作生命周期、ExecutionContext 与执行引擎；只依赖公开 SDK、Protobuf、`py_trees` 与标准库，不导入业务契约、业务 Core、Mock 或 Web，SDK 也不依赖它。
- `middleware/utils/`：建立在公开 SDK 之上的 Action 工具，提供 `SimpleActionServer` 与抢占协调，不依赖 contracts、空间工具、runtime、DevKit、Mock、Core 或业务服务。
- `modules/common/spatial/`：建立在公共 common 契约与静态 PyYAML 解析之上的空间工具，提供几何类型、校验与 `FrameGraph`，不依赖 SDK、runtime、DevKit、Mock、Core 或业务服务。
- `modules/device_manager/devkit/`：公开设备插件接口包，依赖 SDK、common/device contracts 与 Protobuf，不依赖 Device Manager Core 或具体 Mock。
- `modules/device_manager/server/`：Device Manager Core，依赖 SDK、common/device/resource contracts、Device DevKit、runtime、PyYAML 与 Protobuf，不依赖具体 Mock 实现。
- `modules/resource_manager/server/`：Resource Manager 内存仲裁与独立服务包，依赖 SDK、resource contracts、runtime 与静态 PyYAML 配置解析，不依赖 common/device contracts、Action 工具、空间工具、DevKit、Device Manager Core 或具体 Mock。
- `modules/device_manager/adapters/mock/`：Mock 插件包，依赖 SDK、common/device contracts、DevKit 与 Protobuf，不导入 Device Manager Core。
- `modules/web_gateway/contracts/`：Stage 2 Web 公共契约包，定义 Gateway 错误、只读资源摘要、设备聚合、Frames、WorkbenchInfo 与公共事件信封；只依赖 common/device contracts 与 Protobuf，允许导入自身 `command_platform.web`，其他发行包不得导入该命名空间。
- `modules/web_gateway/server/`：Web Gateway 应用包，依赖 SDK、common/device/resource/task/builtin-task contracts、按切片接入的 web-gateway contracts、spatial、runtime 与 FastAPI/Pydantic/Uvicorn/`websockets`/PyYAML/Protobuf；禁止导入 example contracts、Action 工具、服务内部实现、Task 插件执行层和 `ActionClient`。
- `web/`：React/TypeScript 工作台静态工程，只经 Gateway HTTP/WS 访问平台数据，不连接 Zenoh；开发与生产构建使用同源 `/api/v1`。
- `modules/device_manager/contracts/src/command_platform/devices/v1/bindings.py` 是 DeviceCatalog 查询与 `devices/state` 的唯一公共绑定来源；Device Manager 与 Gateway 共用 `devices/list`、`devices/get`。
- `modules/task_control/devkit/`：公开任务插件边界，仅依赖 SDK 与 Protobuf；`modules/task_control/tasks/builtin/plugin/` 依赖 Task DevKit、SDK、builtin-task contracts 与 device contracts。二者不依赖业务 Core 或 runtime。
- `modules/task_control/server/`：Task Control 应用包，依赖 SDK、common/task contracts、Task DevKit、runtime、静态 PyYAML 与 Protobuf，不依赖其他业务内部实现。业务服务不得把私有模块暴露成插件 API。

依赖方向由 `scripts/check_import_boundaries.py` 检查，并配有负例测试。

## 验证入口

在同一 Bash 会话中设置本次实际评审的完整 `BASE_SHA`。`buf-contracts` hook 不传位置参数，因此导出同值 `BASE_REF`，使 pre-commit、直接契约检查和覆盖率使用同一基线。普通验证拒绝非空 `BASE_PROTO_DIR`（其优先级高于位置参数和 `BASE_REF`），先确认并清除继承值再执行。仅在明确授权的专项离线比较中，单独传入经核实且与同一 `BASE_SHA` 对应的基线目录；不替代常规验证。

```bash
set -euo pipefail
: "${BASE_SHA:?set actual reviewed base SHA}"
git rev-parse --verify "${BASE_SHA}^{commit}"
if [[ -n "${BASE_PROTO_DIR:-}" ]]; then
  printf '%s\n' 'Unexpected BASE_PROTO_DIR; unset it before normal validation.' >&2
  exit 1
fi
export BASE_REF="$BASE_SHA"
uv sync --all-packages --locked
mkdir -p .artifacts
DIST_DIR="$(mktemp -d "$PWD/.artifacts/verify.XXXXXXXX")"
uv build --all-packages --out-dir "$DIST_DIR"
git diff --exit-code -- uv.lock
uv run --locked pre-commit validate-config
uv run --locked pre-commit run --all-files --show-diff-on-failure
uv run --locked python scripts/check_site_packages.py \
  --roots-file deploy/mock/roots.toml \
  --dist-dir "$DIST_DIR" \
  --workspace-root . \
  --deploy-dir deploy/mock
uv run --locked python scripts/check_negative_gates.py
uv run --locked python scripts/check_protos.py "$BASE_SHA"
uv run --locked python scripts/check_contract_type_gates.py
uv run --locked python scripts/check_contract_install.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_behavior_tree_delivery.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_behavior_tree_plugin_delivery.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_inspection_delivery.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_phase2_delivery.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_task_plugin_delivery.py \
  --dist-dir "$DIST_DIR"
uv run --locked python scripts/check_web_protocol_samples.py
uv run --locked pytest -q modules/web_gateway/server/tests tests/integration/web_gateway
bash scripts/run_coverage_checks.sh "$BASE_SHA"
python3 scripts/check_docs.py
docker compose -f infra/router/compose.yaml config --quiet
```

交付镜像的 A7-10 长测使用独立、不可修改的离线包副本，入口和固定 3600 秒时限见 [Phase 8 验收说明](tests/integration/phase8/README.md#交付镜像-a7-10-连续长测)。该入口不属于常规覆盖率作业，不得缩短时间、拼接短跑或在运行镜像中加入测试控制接口。

隔离 Router 配置位于 [infra/router/compose.yaml](infra/router/compose.yaml)，默认仅绑定宿主机回环地址。
`tests/conftest.py` 的 `isolated_router` 优先使用 `ZENOHD_BIN` 或本地 `.artifacts/toolchain/zenohd/bin/zenohd`，否则启动独立 Compose 项目；可用 `ROUTER_BACKEND=compose` 强制验证容器后端。`isolated_client` 与 `isolated_server` 分别启动独立 worker 进程，使用显式就绪文件确认已连接 Router，并在夹具退出时回收进程与临时目录。

包内单元测试放在 `middleware/sdk/tests/`、`middleware/utils/tests/`、`modules/common/contracts/tests/`、`modules/common/spatial/tests/`、`modules/device_manager/server/tests/`、`modules/resource_manager/server/tests/` 等各包测试目录；跨进程用例放在 `tests/integration/`，故障注入放在 `tests/fault/`，并设置对应的 pytest marker。`tests/support` 会被加入子进程覆盖率的 `PYTHONPATH`，其中不得创建名为 `coverage.py` 的模块，否则会遮蔽 `coverage` 包。

覆盖率策略定义在 [coverage-policy.json](coverage-policy.json)，检查器为 `scripts/check_coverage.py`。`scripts/run_coverage_checks.sh` 收集并合并 pytest 及其 Python 子进程的覆盖率，生成 JUnit、JSON、XML 与门禁摘要。

`buf.yaml` 当前管理 `middleware/sdk/proto`、8 个契约项目的 `proto/` 与 `modules/device_manager/adapters/mock/proto` 共十个模块，`buf.gen.yaml` 用 `protoc_builtin` 按领域输出标准 Python 与 pyi 生成器结果。生成物 `*_pb2.py`、`*_pb2.pyi` 必须提交且不得手改，不进入 Ruff 或覆盖率；`scripts/check_protos.py` 会在临时目录重新生成并逐文件比对，再执行 Buf breaking 与自定义 Action 选项兼容检查。目标分支尚无 Proto 时，仅使用 `tests/fixtures/proto/phase1-initial` 作为首个固定基线。`buf.web.gen.yaml` 使用锁定的 Protobuf-ES 为 common/device/task/builtin-task/Web 公共消息生成 `web/src/generated/**/*.ts`；生成文件不进入 Prettier、ESLint 或前端覆盖率，`scripts/check_web_protocol_samples.py` 会从临时目录重生成、比对并运行 Python/TypeScript 双向边界样本。

`Node` 接收一个共享原生 Zenoh Session，绝不关闭调用方 Session；其 `create_publisher` / `create_subscription` 资源按创建顺序登记并在关闭时逆序释放。UID 校验不修改输入，拒绝空值、通配符和尾斜杠；Action 端点固定为 `submit`、`cancel`、`get_result`、`feedback`、`status`。订阅回调由原生线程写入有界队列，再合并唤醒 asyncio 事件循环；队列与单条消息上限属于内部保护。

Service 客户端通过 `node.create_client(uid, spec)` 并使用 `await client.call(request, timeout=...)` 发起一元请求；Service 服务端通过 `node.create_service(uid, spec, handler, capacity=...)` 注册异步 handler。请求和正常回复使用生成类型与版本化 Query/Reply `attachment` 核对契约全名；原生错误回复走结构化 Error。客户端有界收集原生可见回复并区分唯一成功、明确拒绝、无匹配服务、超时/结果不明、多回复与协议错误，不自动重发写请求。wire 格式及错误映射见[SDK 设计 §4.2](docs/stage1/design/01.phase1-communication-sdk.md)。服务端默认每服务 64 个并发 handler，容量耗尽回 BUSY，handler 异常或返回错型回 INTERNAL；Node 改用 `AsyncExitStack` 管理 Service/Client 等异步资源，关闭时取消并回收在途 Query。

LIVE 使用 `node.create_publisher(uid, MessageType)` 与 `node.create_subscription(uid, MessageType, callback)`；需要按 Goal ID 分发时使用 `LiveRouter(node, uid, MessageType, key)`，通过 `register(key, callback)` / `unregister(key)` 管理临时同步路由，未登记键直接丢弃并计数，不保留历史或最新值。订阅回调入口为单一有界队列，容量和单条大小属于 Node 内部保护；满时逐出最旧项并计数，`Publisher.close()` / `Subscription.close()` 可重复调用，关闭后不再派发迟到回调。反馈和状态应分别使用独立共享通道，不按 Goal 创建端点。

## 空间模型与 FrameGraph

公共 `command_platform_spatial.FrameGraph` 读取并校验 `configs/frames.yaml`，也可从 Python mapping 或 YAML 文本构造。旋转按列向量约定计算 `Rz(yaw) · Ry(pitch) · Rx(roll)`，四元数统一为 xyzw 且输出规范到 `w >= 0`（`q` 与 `-q` 等价）。`lookup_transform(source, target)` 返回从 source 到 target 的刚体变换；相同合法 Frame ID 即使未配置也返回单位变换，异名 Frame 必须配置在同一静态树中，否则 `can_transform=False`、`lookup_transform` 抛 `FrameUnavailable`。自环、重复边、多父、环、未知字段、空 ID 与非有限数在启动时拒绝。

`transform_position` 与 `transform_pose` 接收生成的空间消息并返回新消息，不修改输入。缺省朝向保持缺省；显式零四元数、非有限分量或模长误差超过 `1e-6` 时抛 `InvalidQuaternionError`。地理坐标只保留消息往返能力，不纳入刚体变换。`to_gateway_dict()` 输出 Gateway 使用的规范平移和四元数。Python 与后续 TypeScript 共用 `tests/fixtures/geometry/transforms.json` 的验收向量。

## Web Gateway

`uv run --locked python -m web_gateway --config examples/web_gateway/mock.yaml` 启动单 Worker FastAPI/Uvicorn 进程。Gateway YAML 包含 `site_id`、`router.endpoint`、`frames_file`、`device_queries.{max_concurrency,single_timeout_ms,total_timeout_ms}` 与 `websocket.queue_capacity`；相对 `frames_file` 以配置文件目录为基准。启动时固定创建一个 Node、8 个 ServiceClient 与 2 个 LIVE Subscription，不创建 ActionClient。P6-02 提供 `/api/v1/frames`、`/api/v1/devices` 与 `/api/v1/devices/{device_id}`；设备聚合共享并发上限与每轮总期限，单项失败保留其他设备并以 `state_error`、`UNKNOWN`/`resource_error` 表达，目录不可用返回结构化错误。P6-03 新增 `/api/v1/task-types`、`/api/v1/tasks`、`/api/v1/tasks/{task_id}`、取消和显式结果刷新路由：提交先按 `tasks/list_types` 与本地公共契约严格编码 `Any`，单次调用不重发；后续 PR #62 增补按 request_id 的只读核实 `/api/v1/tasks/by-request/{request_id}`，不得重投；普通详情固定 `refresh_result=false`，显式刷新固定 `true`；FastAPI/SDK 错误统一返回 `code`、`message` 和按需 `field`，TaskInfo 中的 `FAILED`/UNKNOWN 保持正常 200/202 状态。P6-04 提供 `WS /api/v1/events`：先发 `ready`，再广播 `device.state`/`task.state`；每连接有界队列与独立发送协程，慢连接满队只关闭自身，迟到回调不重建队列，重连不重放历史。生产 `WebSocketHub` 在进程指标中导出连接数、当前待发帧、发送任务数及启动以来队列峰值，供真实镜像长测核对清退；该观测只读，不增加测试控制端点。真实 Uvicorn 进程依赖锁定的 `websockets==17.4` 提供 WebSocket 协议实现。

Stage 2 P4-4-01 已增加独立 `command-platform-web-gateway-contracts`、Python/pyi 与 Protobuf-ES TS 生成物，并把 Task Control 的参数 `Any` 校验收紧为规范 `type.googleapis.com/<full_name>`。该切片不切换线上入口；浏览器、Gateway HTTP/WS、探针和站点仍在 P4-4-02 一次性迁移到二进制 Protobuf。验证跨语言生成与边界样本使用 `uv run --locked python scripts/check_web_protocol_samples.py`；普通 `pnpm run test:coverage` 会环境跳过双向测试，专用脚本启用它并在干净临时目录重生成类型。

## Web 工作台

`web/` 固定 Node 18.20.8 与 pnpm 12.26.0，使用 React 18、TypeScript strict、Vite 6、Ant Design、TanStack Query、Zustand、Konva/react-konva 与 Vitest/React Testing Library。`pnpm run dev` 与 `vite preview` 都通过 `server.proxy`/`preview.proxy` 同时代理 `/api/v1` 的 HTTP 与 WebSocket 到 `GATEWAY_ORIGIN`（默认 `http://127.0.0.1:8080`）；生产构建写入 `web/dist/` 并从同源 `/api/v1` 取数。

服务端业务缓存由 TanStack Query 持有，HTTP 结果和 WS 事件统一经 `src/state/` 纯函数合并；Zustand 保存连接、选择与右栏详情模式、各 Frame 视口、选点草稿、任务表单速度和提交状态。根节点维护唯一 WebSocket，每次尝试换代使旧事件与旧查询回包失效；`ready` 后并行刷新四类快照，断线时保留旧数据并显示未同步。任务 revision 使用 BigInt 比较，设备连接与位姿独立合并，迟到 HTTP 快照不能覆盖更新实时连接状态，轨迹按设备保留最近 100 点并在离线、失去定位、切系或断线时开启新段。`src/geometry/` 消费 Gateway 规范化 xyzw，完成 Frame 变换、CSS 像素视口、设备/任务/轨迹投影与原始 Frame 选点校验；`src/map/` 用 Konva 分层绘制并由 `requestAnimationFrame` 合并场景更新。`src/tasks/` 用静态 `TASK_UI_REGISTRY` 约束后端类型、前端契约和设备支持操作的交集，提供 Move-To 表单、反馈/结果展示、一次性 UUID 提交、未知回执原请求保留、独立取消与显式恢复结果操作；无专用组件或载荷无法解码时保留通用 JSON 摘要。当前 UI 覆盖多视图、选点预览、草稿失效、任务提交与跟踪、取消/刷新、终态/UNKNOWN、空态、错误、过期、定位冲突和未同步。

前端门禁命令为 `cd web && pnpm install --frozen-lockfile && pnpm run format:check && pnpm run lint && pnpm run typecheck && pnpm run test:coverage && pnpm run build && pnpm run e2e`。Vitest 强制行/语句/函数 ≥90%、分支 ≥85%，并输出覆盖率 JSON 与 JUnit。Playwright 默认通过 `PLAYWRIGHT_CHANNEL` 使用系统 Chrome（缺省 `chrome`），未设置 `GATEWAY_URL` 时启动 Vite 开发服务；浏览器测试只注入网络层样本，不在产品代码增加测试开关。

P6-08 的三设备真实站点由 `tests/integration/phase6/` 驱动：测试夹具建立隔离 Router 与真实 Resource Manager、Device Manager、Task Control、Uvicorn Gateway，并以 `vite preview` 托管 `web/dist` 后通过同源代理运行 `web/e2e-real/`。入口为 `uv run --locked pytest -q tests/integration/phase6`（需先完成 Web 依赖安装；夹具会在会话内构建静态产物）。真实浏览器配置独立于 `playwright.config.ts`，测试通过显式文件屏障和虚拟时钟推进，不修改生产代码以暴露测试入口。

P6-09 的故障与指标入口为 `uv run --locked pytest -q tests/fault/phase6 tests/integration/phase6/test_two_page_metrics.py`。故障 worker 的 `--faults` 行为、结果调用/取消拒绝标记和 Gateway 队列采样都只存在于测试目录；单/双页面查询、并发和响应时间由浏览器网络层测量，G01–G08 与 W01–W12 的证据索引位于 [Phase 6 实施记录](docs/stage1/records/phase6/06.phase6-record.md)，可复现启动/退出顺序见 [Phase 6 示例](examples/phase6/README.md)。

## 独立交付与示例

`uv build --all-packages` 默认同时为当前 24 个 workspace 项目生成 48 个 wheel 与 sdist。`scripts/check_contract_install.py` 校验 SDK、七个领域/示例契约包、action-utils、spatial、Resource Manager 与 Web Gateway 共 12 包 24 个归档的 `py.typed`、生成 `*.pyi`、契约 `.proto` 源与敏感文件边界；每个契约域分别从 wheel 和重建 sdist 的 wheel 安装，运行序列化往返及严格 Pyright 正反例；正、逆序安装全部契约 wheel 后核对 RECORD 路径互斥，卸载并重装叶子示例域；通信环境先只装 SDK 创建 Node，再加入 action-utils 运行 Service、Action 与取消；空间、Resource Manager 和 Gateway 还各有 wheel/sdist 独立环境，Gateway 只经服务入口提交且禁止服务实现与 ActionClient 导入。传入 `--report` 可输出不含本机绝对路径的 SHA-256、版本与 `site-packages` 相对来源清单；CI 额外传入 `--require-clean` 关联干净候选提交。

`scripts/check_behavior_tree_delivery.py` 从同一候选归档校验 `command-platform-behavior-tree` 的 wheel 与重建 sdist wheel，核对精确的 SDK/Protobuf/`py_trees` 依赖、`py.typed`、`ActionNode` 等公开 API、仓外 `site-packages` 来源、无业务 Core 安装，以及最小树构造、setup、tick 与 stop 路径；传入 `--report` 输出标准制品和隔离环境探针摘要。

`scripts/check_behavior_tree_plugin_delivery.py` 从仓外临时副本构建五个独立插件的真实 wheel/sdist，并在清空 `PYTHONPATH` 的新 venv 中安装候选行为树 wheel、SDK 与插件。探针验证 `command_platform.bt_nodes` 安装发现、两个独立 `BtActionServer`、筛选/空列表/本地注册、惰性工厂、真实 XML 执行、卸载后新 Server 拒绝旧标签，以及入口重复、节点冲突、导入失败、注册异常和指定入口缺失的原子失败；`--report` 保存制品摘要与 `site-packages` 相对来源。

`scripts/check_inspection_delivery.py` 从同一候选归档校验 inspection 根契约与示例 Server 的 wheel、sdist 和 sdist 重建 wheel。两个隔离环境只安装行为树、SDK、common/device/inspection contracts 与示例 Server 的六个公开 workspace 包，不安装 Device Manager、Resource Manager、Mock、Task Control、设备 DevKit、runtime 或其他业务 Core；探针核对精确依赖、公开 API、`site-packages` 来源和缺失依赖负例，并在仓库外实际启动 `inspection-server`，确认 `inspection/execute` 根 Action 对真实 SDK 客户端可见。传入 `--report` 输出原归档、重建 wheel 与公开依赖 wheel 的 SHA-256 和脱敏来源清单。

[Inspection 示例目录](applications/inspection/README.md)说明独立配置、wheel/sdist 仓外安装和启动方式，以及单段/两段根 Goal 的公开行为。

[Phase 1 示例目录](examples/phase1/README.md)包含两个可复制到仓库外的单文件脚本。标准示例只依赖 SDK 与 example contracts，展示 Service、LIVE 和普通 Action；抢占示例使用同一 `ActionClient` 与 `ComputeSpec`，仅把服务端替换为可选的 `SimpleActionServer`。两个脚本均显式接收 `--endpoint`，不导入仓库测试夹具或 Core。

Phase 2 独立交付由 `scripts/check_phase2_delivery.py` 检查 SDK、common/device/resource contracts、runtime、DevKit、Device Manager 与 Mock 共八个包的 wheel/sdist，并从 Mock/Device Manager 根 wheel 按 METADATA 解析依赖闭包。仅插件 venv 不安装 Device Manager Core、resource contracts、action-utils、spatial 或 runtime，必须通过 entry points 构造 Mock Adapter；宿主 venv 再加载同一插件并运行 `DeviceManagerRuntime`，验证目录、Service、LIVE、离线快照、重连、正常关闭和零 Action 写端点。传入 `--report` 生成不含本机路径的制品摘要、版本、entry points 与 `site-packages` 来源清单；Workspace CI 使用同候选构建产物并上传 Phase 2 报告。[Phase 2 示例目录](examples/phase2/README.md)给出仓库外复制运行和跨进程 D12 验收命令。

Task 插件交付由 `scripts/check_task_plugin_delivery.py` 从外部插件根 wheel 解析其公开依赖并单独构造 Goal；随后在无 Core 的插件宿主同时加载内置与外部插件，在 Task Control 宿主运行后卸载外部插件并以新进程重启，确认内置类型与 Action 契约保持有效。宿主 wheel/sdist 环境同时验证 9 个正式包的依赖闭包与 `pip check`。

Phase 3 Resource Manager 提供独立配置与进程入口：`uv run --locked python -m resource_manager --config examples/resource_manager/mock.yaml [--ready-file <path>]`。示例配置与角色边界见 [Resource Manager 示例](examples/resource_manager/README.md)；服务自身不提供修改内存的调试端点，丢回复故障注入只在测试夹具中实现。

## 变更流程

从最新 `origin/main` 建立短分支，只暂存本切片路径。通过本地 SSH key 推送，PR 的创建、审查、检查和合并只使用已配置的 GitHub MCP。每个 PR 使用 Squash and merge 并锁定已审查的完整 head SHA；合并后核验 `main` 的 push CI，再清理源分支。
