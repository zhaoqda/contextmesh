# 执行保护

同事已经确认了“公众和试点都能在 7 天内退款”。你核对完配置，产品又把试点延长到了 14 天。此时提交旧配置，系统应该告诉你**试点变了，公众没变**，并让两组配置都保持原样。

ContextMesh 0.8.0 把这道检查放进写事务。每次提交同时核对项目、成员权限、目标修订号和每个人群的决定 ID。提交成功后，可以查到谁在什么时候用了哪几条决定。

## 一条命令看结果

在源码根目录安装，或使用已安装的 0.8.0 版。

```sh
python -m pip install .
contextmesh execution demo
```

演示在临时目录启动服务、两位成员的 MCP 会话与一张退款配置表。不需要模型和账号，不触碰现有项目。Bob 核对后 Alice 改了试点规则。Bob 提交旧计划被拒绝，再按新计划提交两次。程序会读取业务表与执行记录，输出如下结果。

```json
{
  "check": "ready",
  "blocked": "version_conflict",
  "changed_audiences": ["试点"],
  "rows_after_conflict": 0,
  "mode": "transaction",
  "refund_days": {"公众": 7, "试点": 14},
  "revision": 1,
  "retry_replayed": true,
  "is_current": true
}
```

`rows_after_conflict` 为 0 表示两组均未被旧计划写入。最终只有一次成功修订。第二次提交返回原回执。

## 在自己的项目中使用

[开启团队服务](../README.md#给团队开一个持久项目)，在客户端设置环境变量 `CONTEXTMESH_TOKEN`。默认连接本机 `http://127.0.0.1:8787/mcp`，远程使用时给每条命令加上同一个 `--url https://team.example/mcp`。升级旧库前先停服并备份。新服务首次启动会自动创建执行记录表。

假设项目已有主题“退款时限”，覆盖公众和试点。新项目可以先用编辑者身份在 MCP 客户端调用 `publish_context`，参数如下。

```json
{"topic":"退款时限","audiences":["公众","试点"],"decision":"7","source":"初版评审"}
```

然后在终端执行前两条命令。核对输出中的项目、目标、模式、人群、决定与来源。查看 `changes` 可逐组对照上次提交的值和本次计划的值。同值换版也会列出，首次提交时旧值为空。确认无误后再执行第三条。

```sh
contextmesh execution prepare --target refunds --topic 退款时限 --audience 公众 --audience 试点 --out refunds.plan.json
contextmesh execution check refunds.plan.json
contextmesh execution commit refunds.plan.json --confirm
contextmesh execution get --target refunds
contextmesh execution get --target refunds --revision 1
```

- 默认的 `contextmesh serve` 使用 **snapshot**。提交保存一份版本固定的配置快照。它可用作团队确认的配置基线，不会自动修改项目文件、部署代码或调用外部系统。
- 在下文的服务端示例中，指定目标使用 **transaction**。通过校验后，应用配置与成功回执在同一个 SQLite 事务里落库。若你期望写入应用却看到 `snapshot`，请停止提交并检查服务端配置。
- 请求文件只保存计划和随机请求 ID，不含 token、地址和决定正文。文件中仍有项目名等内部信息，应妥善保管。命令不会覆盖已有文件。使用原文件重试时须连接原服务并使用相同的成员身份。
- `check` 只反映查询那一刻的状态，不占用锁等待审批。它不会运行应用写入逻辑。CLI 要求显式传入 `--confirm`。直接调用 MCP 时，确认步骤由调用方负责，服务端没有强制双人审批。

## 给 AI 客户端的调用约定

| MCP 工具 | 输入 | 成功返回 |
|---|---|---|
| `prepare_execution` | `target`、`topic`、`audiences` | `plan` 和按人群列出的 `rules`，含决定 ID、正文、发布者和来源，以及与上次提交相比的 `changes` |
| `check_execution` | 原样传回 `plan` | `ready`、`can_commit`、计划和当前规则 |
| `commit_execution` | 原样传回 `plan`，附上本次操作唯一的 `request_id` | `committed`、项目、目标、主题、模式、修订号、执行人、请求 ID 和 `replayed` |
| `get_execution` | `target`，可选 `revision` | 当时的依据和回执、`created_at`、`latest_revision`、`is_current` 和 `conflicts` |

项目成员可以预览、核对和查看项目内的执行记录。只有 `editor` 可以提交。以编辑者身份调用时，先展示变更范围，拿到授权再提交。检查失败时应停下并展示差异，避免自动换成最新版继续执行。

```mermaid
sequenceDiagram
    participant B as 接手者
    participant M as ContextMesh
    participant A as 产品
    participant D as SQLite
    B->>M: prepare 和 check
    M-->>B: 公众 D1、试点 D1，目标修订 0
    A->>M: 仅试点更新到 D2
    B->>M: commit 原计划
    M->>D: 写锁内核对身份、目标和各组决定
    M-->>B: version_conflict，仅试点冲突
    B->>M: 重新读取并确认后提交新请求
    M->>D: 同一事务保存配置与回执
    M-->>B: committed，修订 1
    B->>M: 原请求重试
    M-->>B: 修订 1，replayed=true
```

### 哪些变化会阻止提交

- `plan.expected_heads` 把每个规范人群映射到一个决定 ID。准备时解析别名、去重，最多 100 个人群。提交时按计划中的规范名核对。即使后来调整别名，计划也不会自动转向另一组。内容改回原值仍需引用新 ID。范围以外的决定变动不阻塞。
- `plan.expected_revision` 是该项目下目标的修订号。首次为 0。两个请求都从同一修订出发，即使依据相同，也只有第一个能提交。目标首次成功提交后固定主题、完整人群和模式。改变用途时使用新目标名。注册的应用写入器从第一次提交起就限定范围。
- 重试键为项目、成员名和 `request_id`，请求 ID 可用 1–96 个英文字母、数字、下划线或短横线。相同请求只返回历史结果。换成员、换 ID 均视为新请求。重试时仍会核对当前权限。
- `is_current` 同时要求该修订仍是最新且所引用的决定都未变。它只描述 ContextMesh 记录，不检查外部系统实际状态。新决定不会自动撤销旧配置。若已提交的配置过期，应重新评估并提交新的修订。

### 出错后怎么处理

MCP 业务错误返回 `isError=true`，读取 `structuredContent.error`。CLI 输出 JSON，退出码为 1。参数格式、认证或网络失败可能由传输层直接返回。

| 错误码 | 建议处理 |
|---|---|
| `version_conflict` | 查看 `conflicts` 中各组的 `expected_id`、`current_id`、`author`。空 ID 表示已无现行规则。重新读取并评审。 |
| `revision_conflict` | 先用 `get_execution` 核对同事已提交的配置，再决定是否仍需修改。 |
| `scope_mismatch`、`mode_mismatch` | 对照目标登记的主题、人群和执行模式。检查是否连错服务或遗漏了写入器。 |
| `missing_rules`、`not_found` | 先补齐缺少的决定，或核实查询的目标及修订号。 |
| `forbidden` | 核对项目和角色。已失效的凭据会在 HTTP 层被拒绝。 |
| `request_mismatch` | 同一成员用已有请求 ID 提交了不同计划。找回原文件，或为已重新评审的计划生成新文件。 |
| `execution_rejected` | 应用拒绝业务值，业务写入已回滚。检查规则和服务端校验条件。 |
| `execution_failed` | 写入器异常，事务已回滚。修复故障后可用原请求重试。 |

**超时或回执丢失时，使用原文件重试**。成功和确定性的提交拒绝都会留存并可重放，拒绝不会占用修订号。冲突后请重新准备计划并使用新文件名。重放旧成功回执不能证明规则仍然有效，需用 `get` 查询。执行历史和拒绝记录保存在项目库中，当前没有自动清理。

## 接入同库业务写入

服务端管理员可为特定项目和目标注册同步函数。下面使用安装包内的[退款示例](../contextmesh_review/guarded_refunds.py)，要求项目名为 `Shop`，主题为“退款时限”，人群为公众和试点，决定正文为 `7`、`14` 或 `30`。先执行 `contextmesh grant Shop alice` 并保存凭据。用下列入口启动服务，随后按前面的示例发布和提交。

```python
from contextlib import closing
import uvicorn
from contextmesh import build_app, connect
from contextmesh_review.guarded_refunds import REFUNDS, create_refund_table

path = "contextmesh.sqlite3"
app = build_app(path, execution_handlers={("Shop", "refunds"): REFUNDS})
with closing(connect(path)) as db, db:
    create_refund_table(db)
uvicorn.run(app, host="127.0.0.1", port=8787)
```

创建自己的写入器时，使用 `ExecutionHandler(topic=..., audiences=..., write=...)`。回调接收 `(db, receipt, rules)`。规则由服务端在锁内读取。回调须使用传入的连接、校验业务值、只改业务表、正常返回 `None`。业务拒绝应抛出 `ExecutionRejected`。不要自行提交、回滚、使用 `executescript`、切换连接或产生网络和文件副作用。回调运行在写锁内，应当简短。

注册函数拥有数据库访问权，只可部署受信任的代码。客户端无法上传可执行代码。项目中的编辑者都能触发这些写入器，应用有更严格的授权要求时，应在回调中检查 `receipt["actor"]`。保持各服务实例的注册配置一致，并确保业务表的所有写入都经过同一保护。回调代码或业务含义变化时，应重新评审已有计划。

外部支付、Git、工单等系统无法加入这笔 SQLite 事务。接入时需要在目标系统写入处再次校验版本并按请求去重。目标系统不支持条件写入时，保留人工确认。执行保护能拦住过期依据，业务正确性仍需[独立的验收检查](../experiments/QA.md)。

## 复查结果

[12 次真实 MCP 冲突和重试记录](../experiments/evidence/business/guarded-race.jsonl)覆盖退款、权限和灰度三类合成场景。6 次恢复成原值。12 次旧申请全部被拒，业务表均无部分写入。每次重新确认后均只写入一个修订，并从业务表读回验证六条预期。这里用确定性脚本模拟审批过程。

```sh
python -m unittest discover -s tests -p 'test_execution*.py' -v
python -m experiments.business_race --out guarded-race.jsonl
```
