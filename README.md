# ContextMesh

**团队里的 AI 助手，共用一份有出处、分人群的项目决定。** 成员 A 确认需求，成员 B 在另一个会话检索。两人的项目凭据不同，查询的是同一个服务；换机器无需复制决定文件。

## 看它解决哪一次返工

最初所有用户都用短信登录。产品经理后来只把企业试点改成邮箱。测试人员接手时，前两条用例仍引用初版，第三条漏填了决定 ID。把这三条交给 ContextMesh，接手者就知道该把时间花在哪一条上。

| 用例 | 适用对象 | 服务返回 | 接手者看到的当前依据 |
|---|---|---|---|
| T-17 | 企业试点 | needs_review | 查到邮箱规则和新评审来源 |
| T-18 | 公众注册 | current | 初版短信规则仍有效 |
| T-19 | 公众注册 | missing_evidence | 补上决定 ID 后再核对 |

### 本机运行真实双人演示

在仓库根目录使用 Python 3.10+。以下是 macOS / Linux 命令，Windows 可将 .venv/bin/python 替换为 .venv/Scripts/python.exe。

~~~sh
python -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python examples/demo.py
~~~

演示使用临时 SQLite 库、真实 HTTP MCP 服务和两位成员的独立客户端连接。它会先发布旧版本，再只修改一个人群，最后由 Bob 一次提交三条用例的引用，打印汇总和逐条依据。运行结束即清理演示数据。服务端无需模型 API Key。

## 给团队开一个持久项目

在同一目录运行以下命令。首次授权时创建项目。每条 grant 输出一枚成员专属 token，在客户端的凭据配置中使用。对同名成员再次 grant 会轮换 token；revoke 会使该身份的凭据失效。

~~~sh
.venv/bin/contextmesh grant login alice
.venv/bin/contextmesh grant login bob
.venv/bin/contextmesh serve
~~~

默认地址为 http://127.0.0.1:8787/mcp ，数据保存在当前目录的 contextmesh.sqlite3。可以在子命令前用 --db 指定持久文件路径。所有进程使用同一个数据库文件。另一台电脑可通过 SSH 端口转发访问同一服务（在成员电脑执行，替换 team-host 为实际 SSH 主机）：

~~~sh
ssh -N -L 8787:127.0.0.1:8787 team-host
~~~

也可以在服务前配置带 TLS 的反向代理，转发至回环地址并传递认证头；若使用 SDK 的本地主机校验，转发给后端的 Host 设为 127.0.0.1:8787。团队成员通过 HTTPS 端点连接。项目成员可以发布和更新本项目的共享结论，只有发布者可以撤回自己的记录；撤回从生效查询剔除，项目历史保留。

## 接入 WorkBuddy

1. 在两位成员的客户端安装 [WorkBuddy Skill](dist/contextmesh-decisions.zip)，为普通任务提供何时查、何时写、如何引用的说明。
2. 在「专家·技能·连接器 → 连接器 → 自定义连接器」添加 Streamable HTTP MCP 服务。按 [配置示例](integrations/workbuddy/mcp.example.json) 填写端点和各自的 Authorization 头，在任务中启用该连接器。配置中的地址适合服务同机运行或已建立上述隧道的桌面端；云端执行需使用可达的 HTTPS 地址。[WorkBuddy 官方连接器说明](https://open.workbuddy.cn/docs/connector)
3. A 在自己的会话中输入：“发布到 login 项目：登录验证，企业试点和公众注册均使用短信验证码，来源是初版评审。” 核对共享摘要后确认，再输入：“企业试点改邮箱，公众不变，来源是周三评审。”
4. B 新建会话输入：“按项目决定，分别给企业试点和公众注册写登录验收用例，附当前决定 ID 和出处。” 交接时可以直接说：“检查这份验收清单，告诉我哪条引用过时，哪条缺依据，并列出最新决定的出处。” Skill 从本地清单提取条目编号、人群和决定 ID，调用批量核对工具后再对照原文。自然触发依赖客户端；也可显式选中技能和连接器。

本版验证了官方 MCP Python SDK 客户端的端到端读写，WorkBuddy 桌面客户端尚待真人联调。原来的[本地清单示例](dist/contextmesh-demo.zip)仍可在无连接器时作为文件模式试用；文件模式使用各自已有的文件权限。

## 已实现的 MCP 工具

| 工具 | 行为 |
|---|---|
| publish_context | 发布确认的主题、结论、来源和明确的人群；替代时携带各目标人群的现行 ID 数组，只更新指定人群。与现行版本不符时拒绝覆盖。 |
| search_context | 按子串和可选的人群过滤当前决定。每页最多 50 个决定。active_audiences 列出该决定仍生效的全部人群，audiences 记录发布时范围。 |
| check_reference | 按旧 ID 和人群判定当前、待复核、人群不符、无当前规则或未知引用。 |
| review_checklist | 一次核对 1–100 条引用，按输入顺序返回每项结果、三类计数，以及按 ID 去重的现行决定和来源。 |
| recent_context | 分页读取项目历史、发布人、替代关系、撤回标记及当前有效人群。 |
| withdraw_context | 撤回自己的一条决定。旧版不会自动复活。 |

每枚 token 只绑定一位成员及一个项目，数据库只保存 token 摘要。人群标签是业务规则的适用范围；项目成员均能读取项目内的共享记录。首版采用发布即生效、精确人群标签和文本检索。跨项目搜索、后台订阅通知、语义搜索与自主任务分派属于后续设计。

### 分叉后如何统一

假设 D1 规定公众和试点都用短信，后来 D2 单独把试点改为邮箱。统一时用一次 `publish_context` 同时提交两个旧 ID。示例中的 D1 和 D2 应替换为服务返回的实际 ID。

```json
{"topic":"登录验证","audiences":["公众","试点"],"decision":"统一用邮箱","source":"周三评审","replaces":["D1","D2"]}
```

首次发布可省略 `replaces`，单版本更新仍接受字符串。服务在同一写事务中核对目标人群所有非空现行 ID，允许同时加入尚无规则的人群。少报或多报旧版本都会整笔拒绝。返回记录的 `replaces` 统一为数组，历史记录也采用这一形状。相同作者、内容、人群及父版本的重试，在该决定仍覆盖全部目标时返回已有 ID。

冲突调用返回 `isError: true`，程序可直接读取 `structuredContent.error`。例如提交后有人把试点改成 D3，客户端会收到如下数据：

```json
{"code":"version_conflict","topic":"登录验证","current_heads":[
  {"audience":"公众","current_id":"D1","author":"Alice"},
  {"audience":"试点","current_id":"D3","author":"Bob"}
],"unexpected_ids":["D3"],"unused_replaces":["D2"]}
```

`current_heads` 列出此次请求的全部目标人群。暂无规则时 ID 和作者均为 null。对照变化后再提交。校验粒度为旧版本 ID 集合；如需核实每个人群与 ID 的对应关系，可根据返回的现行范围重新确认。

### 检索、分页和升级

- `search_context` 的 `offset` 以决定为单位。即使按人群过滤，每个命中仍包含完整的 `active_audiences`。分页按创建时间降序、ID 升序排列。在两次请求间发生新发布或撤回时，偏移量可能变化。
- 搜索在主题、结论、来源和当前适用人群中执行字面子串匹配。三个及以上字符用 FTS5 trigram 筛选候选，再核对原文。例如“验证码”走索引，“短信”走 `instr`，空查询直接列出现行决定。排序仍按时间。索引为每条决定发布时覆盖的每个人群保存一份可搜索文本，增加磁盘和写入开销。
- 0.5.0 首次打开旧库时，在事务中迁移单父版本历史并回填索引。升级时先停止旧服务，用 SQLite 备份工具保存数据库，再运行新版。写入 WAL 后应把库放在服务端本机磁盘；团队成员通过 MCP 访问。WAL 允许读快照与写事务并行，写事务仍然串行。
- 新库所在的 SQLite 缺少 FTS5 或 trigram 时，服务回退到字面扫描。已有 trigram 索引的数据库应使用支持该索引的 SQLite 打开。旧客户端升级时，把逐行读取 `active_audience` 改为遍历 `active_audiences`，并按数组读取 `replaces`。

### 从自己的客户端核对清单

调用 `review_checklist` 时，参数只需清单条目的定位信息。将下面的占位符替换为 `publish_context` 返回的真实 ID。缺失的字段可以省略。

```json
{"items": [
  {"item_id": "T-17", "audience": "企业试点", "reference_id": "<初版决定 ID>"},
  {"item_id": "T-18", "audience": "公众注册", "reference_id": "<初版决定 ID>"},
  {"item_id": "T-19", "audience": "公众注册"}
]}
```

同一批次读取同一个数据库快照。先看 `counts`，再按 `items` 定位条目；用条目的 `current_id` 从 `decisions` 取结论和出处。引用过时归入 `needs_review`，引用有效归入 `current`。其余均计为 `unresolved`，条目会区分缺字段（`missing_evidence`）、本项目查不到引用（`unknown_reference`）、人群不符（`scope_mismatch`）或目前没有生效规则（`no_current_rule`）。核对结论针对引用版本。判断验收文字是否真的需要修改，仍要读原句，例如“拒绝短信登录”可能是正确的反向测试。

## 验证与设计

~~~sh
.venv/bin/python -m unittest discover -s tests -v
~~~

GitHub Actions 在 Python 3.10–3.13 上安装项目、检查 CLI、运行 Ruff 和 unittest。本地运行 Ruff 可先安装 `pip install ".[dev]"`。测试涵盖分叉合并、冲突响应、旧库迁移、分页边界、中文检索、WAL 快照、重启恢复及项目权限。

[图解产品提案](docs/proposal.html) · [Skill 源码](skills/contextmesh-decisions/SKILL.md) · [Apache-2.0 许可证](LICENSE)
