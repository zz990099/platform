# command_platform 工程协作规则

适用于整个仓库。使用中文汇报。先确认用户本次授权范围，单独的分析、预检或审查任务不得自行扩大为实施、提交或合并。

## GitHub 操作

1. 所有 GitHub 平台操作只使用本地 Codex 已配置的 GitHub MCP。按当前会话实际工具发现服务与能力，先用只读操作核对登录主体、仓库全名、数字 ID 和目标分支。多个服务指向不同身份时不得猜测。不要读取配置中的令牌。
2. 仓库信息、权限、分支规则、Issue、PR、审查、Actions、检查日志、合并和结果回查均只通过 GitHub MCP 完成。禁止安装、调用或回退到 gh、gh api 或其他 REST/HTTP 客户端。不得用 MCP 远程文件写入模拟本地 Git push。
3. Git 网络操作只使用本仓库配置的本地 SSH key。fetch、pull、push 和远端引用核对通过 SSH remote 完成，实际使用前核对 origin 的读取与推送地址和 SSH 身份均为 GITHUB_LOGIN。私钥、本机路径和 SSH 细节只留在仓库本地 Git 配置或本机 SSH agent，不改全局 SSH 配置，不写入公开文件、提交或报告。
4. MCP 未连接、缺少所需工具、PAT scope/资源权限不足或返回不完整时，记录具体缺口并暂停依赖该能力的步骤，向用户说明需要补齐的最小 MCP/PAT 权限。不得切换工具、账号或权限绕过，不得用 gh、gh api、浏览器登录或直接 HTTP 请求替代。认证不符、权限拒绝和分支保护不得绕过。写入超时先通过 MCP 回查状态，无法确定是否成功时暂停该写入，避免重复 PR、评论或合并。
5. 只允许 Squash and merge。只能使用能同时明确指定 squash 和已审 head 完整 SHA 的 MCP 合并工具，并按实际参数定义传值。MCP 缺少任一保证、工具不可用或权限被拒绝时停止合并并报告，不得用 gh 或其他通道代替。
6. Actions 运行、job 和日志必须通过 GitHub MCP 核验。需要时确认当前 MCP 已暴露 `actions_list`、`actions_get`、`get_job_logs`；远程 GitHub MCP 可通过 `X-MCP-Toolsets: default,actions` 启用 Actions 工具集。修改 MCP 配置后必须重载会话，未重载的旧工具列表不能代表新配置未生效，也不能作为切换工具通道的理由。当前工具中 `actions_list`/`actions_get` 的 `resource_id` 使用字符串传递，`get_job_logs` 使用数字 `job_id`；参数类型失败先纠正参数，不切换通道。
7. PAT 只保存在仓库外的本机环境变量或密钥注入中，不读取、打印或提交令牌。出现 403 时按实际失败操作核对目标仓库的最小权限：PR 创建、审查和合并通常需要 Pull requests 读写，MCP 提交合并结果通常需要 Contents 读写，检查与运行读取需要 Checks、Commit statuses、Actions 只读，规则与仓库设置读取通常需要 Administration 只读；涉及 `.github/workflows` 变更时按 GitHub 服务端要求补充 Workflows 权限。不得扩大账号权限或改用其他身份绕过。

## 工作方式

- 从 docs/README.md 进入，按需阅读 docs/design、docs/development、Phase 0 实测及对应阶段记录。预检通过后才开始正式工程实施。预检完成即停止，等待独立的实施指令。
- 每个切片明确依赖、边界、验收编号和验证命令。发现文档问题先在 docs/records/phaseN/N.phaseN-record.md 记录原文、复现、影响和最小建议，再按授权修订。公开契约、资源安全、权限、验收标准或范围改变须先取得用户决定。
- 保持单一实现。修改接口时同步迁移调用方、示例和测试，移除失效路径。不为历史实现增加兼容层，不为未确认需求预建抽象。删除本次范围内的死代码和废弃依赖，先核实动态注册、插件和公开导出。避免无关重构。
- 使用仓库锁定工具与 CI 相同入口。按切片检查格式、静态类型、契约、单元和集成测试、覆盖率及安装边界。异步路径覆盖取消、超时、竞态及清理。禁止降门槛、跳过失败或虚构实测。尚未建立的命令以实施方案为准，落地后更新本文件。
- 保护无关变更。禁止强推、破坏性清理、提交本机身份备忘、私有提示词、凭据和原始现场日志。公开 PR 和日志必须脱敏。

## 工程命令与边界

- 工具版本记录在 `toolchain.lock.json`，Python 固定在 `.python-version`，全部 Python 依赖由根 `pyproject.toml` 与 `uv.lock` 锁定。
- 当前公共包为 `sdk/`、`contracts/`、`utils/`、`device_devkit/`、`device_manager/`、`adapters/mock/`。SDK 只依赖 Zenoh 与 Protobuf，不依赖 contracts/utils 或业务内部包；contracts 只承载公开协议，可依赖 SDK 的公共 `platform.contract.v1` 定义，不依赖业务服务或 Core；utils 只依赖公开 SDK、公共 contracts 与静态 YAML 解析，不依赖 DevKit/Mock/Core；DevKit 仅依赖 SDK 与公共 contracts；Device Manager Core 可依赖 DevKit，但禁止导入具体 Mock 实现；Mock 对 DevKit/SDK/contracts 依赖，禁止导入 Device Manager Core。边界由 `scripts/check_import_boundaries.py` 检查，负例不得删减。
- 基础同步、构建和检查入口：`uv sync --all-packages --locked`、`uv build --all-packages --out-dir .artifacts/phase1/dist`、`uv run --locked pre-commit run --all-files --show-diff-on-failure`、`uv run --locked pytest -q`、`uv run --locked python scripts/check_negative_gates.py`、`uv run --locked python scripts/check_protos.py [BASE_REF]`、`uv run --locked python scripts/check_contract_type_gates.py`、`uv run --locked python scripts/check_contract_install.py --dist-dir .artifacts/phase1/dist`、`bash scripts/run_coverage_checks.sh [BASE_REF]`、`python3 scripts/check_docs.py`、`docker compose -f infra/router/compose.yaml config --quiet`。包内单元测试放在各包 `tests/` 下；跨进程测试放 `tests/integration/`，故障注入放 `tests/fault/`，并标明对应 pytest marker。
- 本地 Git 为 2.25.1，`pre-commit` 固定在兼容的 4.2.0；不得直接升级到会调用 `git ls-files --deduplicate` 的版本，除非同步升级项目 Git 环境并复验。
- Protobuf 工具链固定 Buf 1.76.0，并通过 `scripts/protoc` 调用锁定 `grpcio-tools==1.86.1` 内置 libprotoc 35.1；不得依赖 CI 宿主上的任意 `protoc` 版本。`buf.yaml` 的命名与目录例外只用于冻结契约名和 Python 包布局，不得继续扩大。
- `*_pb2.py` 与 `*_pb2.pyi` 是 Buf 调标准生成器的产物，禁止手改或交给 Ruff 重排；Pyright 使用其中存根校验调用方，覆盖率不统计生成物。`scripts/check_protos.py` 负责 Buf lint、临时目录生成一致性、Buf breaking 与自定义 Action 选项兼容检查；Buf `FILE` 规则不会单独捕获 MethodOptions 值变化，故必须保留该自定义检查。首个契约提交前使用 `tests/fixtures/proto/phase1-initial` 作为固定基线，之后对比目标分支。
- `coverage-policy.json` 与 `scripts/check_coverage.py` 强制 SDK、utils 行 ≥90%/分支 ≥85%，状态机和抢占协调模块各 ≥95%/≥95%，变更可执行行 ≥90%。缺报告、零语句或零测试不得通过；分支覆盖率必须由 JSON 中的分支出口单独判定，不能用行覆盖率替代。状态机或抢占模块落地时，必须把对应 scope 的 `required` 改为 `true`。`device_devkit`、`device_manager`、`mock_adapter` 按独立 scope 报告行/分支覆盖率，Phase 2 当前不额外设最低百分比，但仍受变更可执行行 ≥90% 约束。
- pytest 夹具 `isolated_router` 每轮使用临时回环端口、独立 Compose 项目或本地 `zenohd` 进程，并通过 TCP 就绪探测和上下文收尾清理；`isolated_client` 与 `isolated_server` 启动独立 worker 进程，通过显式就绪文件连接该 Router，并在退出时要求正常终止；`manual_clock`、`ControllableSleep` 与 `execution_barrier` 用于可控时钟和确定性时序，禁止用 sleep 猜测竞争次序。CI 无本地二进制的环境默认走 `ROUTER_BACKEND=compose`。
- `Node` 只借用调用方创建的共享 Zenoh Session，不关闭外部 Session；`create_*` 实体按创建顺序登记并在关闭时逆序释放，已关闭 Node 不再派发回调。UID 必须原样通过具体 Zenoh key 校验，拒绝空值、通配符和尾斜杠；Action 固定派生 `submit`、`cancel`、`get_result`、`feedback`、`status` 五个端点，其中第三个是 `get_result`。订阅回调使用直接原生回调接入有界队列并合并 asyncio 唤醒，禁止每次原生回调直接向事件循环无界排队。
- 公共契约当前分为 `command_platform.common.v1`（`geometry.proto`、`task.proto`）与 `command_platform.devices.v1`（`device.proto`、`navigation.proto`）；`Navigate` 使用标准 Action MethodOptions，设备查询通过 `DeviceCatalog` 与 `Navigation.GetLimits`。`TaskHeader.task_id` 与 Goal 顶层 `device_id` 分离；`DeviceState.pose`/`battery_percent` 保持可选存在性；`ListDevicesReply.devices` 为 repeated，`GetDeviceReply`/`GetLimitsReply` 单对象分支与 `platform.contract.v1.Error` 使用 oneof。诊断事件契约只允许放在后续 Mock 专属契约，不混入平台设备契约。
- `command_platform_utils.FrameGraph` 使用纯 Python SE(3)，配置按 `Rz(yaw) · Ry(pitch) · Rx(roll)` 和列向量约定解析 `configs/frames.yaml`，输出 xyzw 四元数并规范 `w >= 0`。`lookup_transform(source,target)` 返回 source→target；同名合法未配置 Frame 为单位变换，异名只允许同树，否则 `FrameUnavailable`。构造时拒绝空/首尾空白 ID、未知字段、自环、重复边、多父、环和非有限数；`transform_position`/`transform_pose` 接受生成消息且不原地修改，缺省朝向保持缺省，非法/非单位四元数（容差 `1e-6`）拒绝。共享验收向量位于 `tests/fixtures/geometry/transforms.json`，Python 与后续 TypeScript 不得各自生成期望值。
- `Service` 使用精确 UID 与原生 Queryable/Querier：请求/回复 payload 保持生成消息字节，契约全名经带版本的 Query/Reply `attachment` 双向核对；客户端固定 `QueryTarget.ALL` + `ConsolidationMode.NONE`，每次 `call` 使用显式 timeout、单一有界回复入口和独立取消令牌，禁止自动重试。唯一有效回复返回类型化响应；远程结构化拒绝、无匹配服务、超时/结果不明、多回复与错误契约/类型分别抛出对应 SDK 错误。服务端直接回调只检查关闭与容量并调度事件循环，默认 64 并发，容量耗尽回 BUSY，handler 异常或返回错型回 INTERNAL；关闭时取消在途 handler 并释放 Query。
- LIVE 复用原生 Pub/Sub 与单一有界回调入口，不增加第二层 Ring/FIFO，不保存历史、快照或最新值；客户端按内部 Goal ID 使用 `LiveRouter` 管理临时同步 handler，未知键消息直接丢弃并计数。反馈与状态各共用一个独立通道。满队列逐出最旧项并计数，关闭先清队列并拒绝迟到回调，再注销原生订阅；ActionClient 在提交前登记临时反馈/状态路由，接纳前 LIVE 直接丢弃且不缓存，拒绝、提交未知、终态或关闭时清理。
- 普通 `ActionServer` 每 UID 只维护一张 `dict[UUID, GoalRecord]`，仅暴露 `max_goals` 与 `result_timeout` 两个记录管理参数；`on_submit`/`on_cancel` 必须是同步快速函数且仅精确 `True` 视为同意，`on_execute` 必须异步。接纳顺序为清理过期终态、判重、容量检查、同步决策与提交，普通 Server 默认每个 Goal 独立 asyncio Task；进入用户回调前自动转 `EXECUTING`，待执行取消跳过回调并提交 `CANCELED`。`request_stop` 只记录首个原因和单调时刻，终态只能提交一次，业务 `Outcome` 的成功 Result 缺失或错型按 `ABORTED / EXECUTION_ERROR` 处理。`AcceptedGoal` 是工具包使用的受支持调度句柄，不得读写私有 Goal 表；`Node.close()` 存在 `ACCEPTED`/`EXECUTING`/`CANCELING` Goal 时整次拒绝且不关闭任何实体，仅剩终态记录时可关闭。
- `SimpleActionServer` 在 utils 中组合普通 ActionServer，仅通过 `Node.create_action_server(..., scheduler=...)` 的 `AcceptedGoal` 使用单执行、单 pending 与一个当前执行任务，不复制 SDK Goal 表或终态通知。空闲立即启动，占用时按“替换旧 pending → 同步 `allow_preempt` → 提交首个停止原因/直接中止未启动 Goal → 等待真实执行任务退出 → 启动有效 pending”交接；只有旧终态提交且执行任务退出后才启动 pending。`allow_preempt` 必须同步且只精确 `True` 允许，异常或非法返回只中止新请求。拒绝原因默认 `DEVICE_BUSY` 以满足 U01/U15，普通工具可传 `preemption_denied_reason="PREEMPT_DENIED"`；`max_goals` 至少为 3。交接期限固定从原 current 的 `stop_requested_at + handoff_timeout_s` 计算，替换 pending 不延长，计时器按原 Goal 对象身份核对，超时只中止 pending，禁止强杀执行任务。用户 execute 抛错才算清理失败；成功收尾的业务失败保留旧终态并让 pending 正常复验，清理失败则以 `PREDECESSOR_CLEANUP_FAILED` 中止 pending 且不执行。`SimpleActionServer` 接受同源 `clock`/`sleep` 仅用于确定性时间测试并透传同一 clock 给 ActionServer；`Node.create_action_server` 因此保留可选 `clock` 参数。
- Action 五端点固定为 `submit`/`cancel`/`get_result` Query 与 `feedback`/`status` LIVE；三个查询请求以消息内 `contract` 字段核对 `ActionSpec.contract`，不另造附件前缀，正常回复为 `SubmitReply`/`CancelReply`/`GetResultReply`，未知或过期 Goal 用 `GetResultReply.error(UNKNOWN_GOAL)`。`ActionClient` 每次 `send_goal` 生成新 UUID，不提供公开按 ID 操作；无法确认提交结果时抛 `SubmissionUnknown`，只有接纳句柄可 `result`/`cancel`。每次显式 `result(timeout)` 只发一条 `get_result` 并由服务端共享终态 Future 回复；单等待者超时、取消或客户端关闭不取消远端、不影响其他等待者且不自动重试。
- ActionServer 的终态结果等待者有固定 64 个内部上限（不是额外 Goal 配置参数）；超出时返回 `ERROR_CODE_BUSY / RESULT_WAITERS_EXHAUSTED`，不影响已有等待者或独立取消通道。只读 `result_waiter_count` / `result_waiter_capacity` 用于观测，`SimpleActionServer` 透传同名属性。ServiceClient/ActionClient 使用 `query_transport.NativeReplyCollector`：原生 `Callback` 按线程安全方式收集最多 64 条 Reply，`drop` 回调在正常结束、上限取消或取消令牌触发时经 `call_soon_threadsafe` 完成 asyncio Future；禁止恢复为每个 Query 阻塞 `asyncio.to_thread` 的线程模型，否则结果等待会耗尽默认线程池并拖死取消通路。
- R03 的 mTLS/ACL 测试只在临时目录由 OpenSSL 生成短效 CA/角色证书，退出删除；禁止提交私钥、把证书路径当作公开身份或假定 Query 能提供可信调用角色。Router ACL 的方向语义是：调用方 `query` ingress / `reply` egress，接收方 `declare_queryable` ingress / `query` egress / `reply` ingress；ServiceClient 的 `is_matching` 还需要调用方收到 `declare_queryable` egress。Pub/Sub：发布方 `put` ingress、订阅方 `put` egress、订阅方 `declare_subscriber` ingress，SDK `Publisher` 还依赖 Router 将 `declare_subscriber` egress 传播到发布方兴趣；正向发送/接收对照使用不同 UID，避免同一客户端同时订阅并发布同一 UID 的 Zenoh 1.10.2 回环干扰。自定义 Compose TLS Router 只读挂载临时证书目录，沿用固定 `eclipse/zenoh:1.10.2`，不改全局 Docker 配置。
- R04 运行记录由 `tests/support/observability.py` 生成脱敏 JSON，至少关联 UID、调用 ID、操作、耗时、峰值与错误；pytest 用 `record_property("run_record_json", ...)` 写入上传的 `tests.xml` testcase 属性（默认 xunit2 下的已知兼容性提示仅在该测试局部过滤），并校验不含 PEM/私钥配置标记。不得把真实私钥、原始未脱敏日志或本机路径写入记录。
- Phase 1 独立交付以三包 wheel 与 sdist 为制品。`scripts/check_contract_install.py` 检查归档中的 `py.typed`、生成 `*.pyi` 和敏感文件边界，在仓库外清空 `PYTHONPATH` 的隔离 venv 中先只安装 SDK+contracts 运行标准示例，再安装 utils 运行抢占示例，并验证三包 sdist 可安装；报告记录公开源提交、干净状态、版本、SHA-256 与 `site-packages` 相对模块来源，不写入本机绝对路径。`examples/phase1/` 的两个脚本必须保持单文件、只导入公开包、显式接收 `--endpoint`，不得导入 `tests`、Core 或仓库相对模块；标准示例不得依赖 utils，抢占示例的 ActionClient 与契约保持不变。
- `tests/support` 会进入子进程覆盖率的 `PYTHONPATH`，其中不得放置名为 `coverage.py`（或会遮蔽第三方包顶级的同名模块）；覆盖率辅助模块使用 `coverage_gate.py` 等不冲突名称。
- 隔离 Router 使用 `infra/router/compose.yaml` 与同目录的 `router.json5`，仅绑定宿主机回环地址。测试只能使用隔离端口、临时配置和测试身份，不接触用户现有服务。
- 后续切片落地后，把真实命令、依赖变化、覆盖门槛和独立安装入口同步到本节；不得让文档示例脱离可执行配置。

## PR 与交接

- 仅明确授权的空仓文档基线允许直推 main。后续从最新 origin/main 创建短分支，每个切片默认一个 PR。只暂存本次路径，检查完整差异和 git diff --cached --check，先自测、自审再提交。
- 提交后重新读取实际 PR 差异，逐项核对验收、风险和测试。以 COMMENT 记录所审 SHA 和结论。同账号自审不能替代规定的独立批准。修复后重新审查。`chatgpt-codex-connector[bot]` 等自动 Codex 审查评论可能因额度或服务状态失败，不属于仓库必需检查或正式审批；应以 MCP 返回的 check runs、review threads、分支规则和实际审批为准。
- 合并前复核目标、base、head、审批、讨论、冲突与预期检查。仅合并获授权且实际通过的 PR。基线或 head 改变后重新验证。禁止管理员绕过。合并后通过 MCP 回读 merge SHA、单父、合并参数和 `main` push CI，并用 SSH fetch 核对 merge tree 与已审 head tree、共同父版本及 `origin/main` 包含关系，再快进同步本地 `main`。PR 检查绿色不能代替 `main` 合并后检查。
- Squash 合并后源分支通常不再是 `main` 的祖先。只有确认为同一 fork/仓库、对应 PR 已精确合并、源 head 无追加提交且 squash tree 已完整进入 `main` 后，才可删除源分支：先通过 SSH 删除远端分支，再 prune 并删除本地分支，保留 `main`。不得删除来源不明或未确认合并的分支。
- 阶段记录保留失败、修正与证据。预检和持续实施的本地检查点必须放在真实 Git 公共目录的 `command-platform/` 下，不纳入版本库。兼容旧 Git 时用 `git rev-parse --git-common-dir` 并对相对路径相对仓库根解析，禁止假设 `--path-format=absolute` 可用；写入后核对路径确在 Git 元数据目录，且 `git status --porcelain` 不为状态文件产生未跟踪项。恢复时核验远端实际状态，区分已合并、自动验证通过和现场验收通过。
