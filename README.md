# ContextMesh

[![CI](https://github.com/zhaoqda/contextmesh/actions/workflows/ci.yml/badge.svg)](https://github.com/zhaoqda/contextmesh/actions/workflows/ci.yml)

**让接手的 AI 查到现行决定，在写入前拦住过期版本。** ContextMesh 是可自托管的团队决定库。成员通过 MCP 共享已确认的结论，保留适用人群、发布人、来源和版本历史。命令行支持审查 Markdown 清单和提交经过版本核对的配置。

[执行保护](docs/execution.md) · [测试角色的独立验收](experiments/QA.md) · [WorkBuddy 接入](#接入-workbuddy) · [MCP 工具](#已实现的-mcp-工具)

## 试试执行保护

Bob 刚核对完两组用户的 7 天退款配置，Alice 把试点改成了 14 天。即使 Bob 的预检已经通过，旧计划仍会在提交时被整笔拒绝。下面的演示使用临时数据库和两个 MCP 客户端，不需要模型密钥。

```sh
uvx --from git+https://github.com/zhaoqda/contextmesh.git contextmesh execution demo
```

已安装 0.8.0 的用户直接运行 `contextmesh execution demo`。先看 `rows_after_conflict` 是否为 0，再看重新确认后的 `refund_days`。公众仍是 7 天，试点变成 14 天。最后用相同请求重试，只产生一次修订。

默认服务保存可追溯的配置快照。演示额外注册了同一 SQLite 库中的业务写入函数。接入外部系统时，仍需在目标系统的写入点做版本校验和请求去重。[命令行用法、错误处理和业务接入](docs/execution.md)

## 审查一份交接清单

Alice 把企业试点的登录方式从短信改为邮箱。Bob 接到一份旧清单，上面写的是“首批企业客户”，也没有决定 ID。团队已把这个名称登记为企业试点的别名。Bob 跑一次审查，就能看到哪些措辞值得复核。

| 清单 | 审查结果 | 原因 |
|---|---|---|
| T-17 · 首批企业客户 | 需复核 | 原文仍要求短信登录，现行规则要求邮箱。 |
| T-18 · 公众注册 | 短语一致 | 短信规则仍在这个范围生效。 |
| T-19 · 未标明 | 待确认 | 需要补充适用对象。 |
| T-20 · 企业试点 | 短语一致 | 邮箱用于登录，短信用于验证拒绝路径。 |
| T-21 · 企业试点 | 待确认 | 安装中文语义模型后，“电子信箱收到一次性口令”可找到邮箱规则，保留给接手者判断。 |

![ContextMesh 离线报告，左侧筛选清单，右侧对照修订和来源](docs/review.png)

[项目进展](docs/ContextMesh-progress.md) · [退款、权限和灰度交接实验](experiments/BUSINESS.md) · [登录对照与故障恢复](experiments/TRIALS.md) · [WorkBuddy 双会话试用](integrations/workbuddy/TRY.md) · [登录验收与冲突测试](experiments/DELIVERY.md)

在源码根目录运行 `python -m experiments.workbuddy --sdk-check --out sdk.json` 可用两个独立的 Python MCP 会话做本地预检。接入 WorkBuddy 时，请按试用说明分别配置开发和测试会话。运行 `python -m experiments.score_trials --upgrade` 可离线复核三款模型在相同任务上的表现。

在[测试角色复测](experiments/QA.md)中，Qwen3-4B 独立提取版本和参数，由测试策略生成边界及拒绝用例。12 个合成任务中，开发和测试一起读现行规则时交付通过 9 项，读普通变更说明时通过 1 项。现行规则组有两次漏填灰度阈值和一次引用错误的权限版本，均未写入样例表。

要逐项查看原纯模型回答和新测试策略的结果，可在源码根目录生成一份离线报告。命令重算存档中的结果，不会请求模型。

```sh
python -m experiments.business_report experiments/evidence/business/oss20b.jsonl experiments/evidence/business/qwen4.jsonl experiments/evidence/business/qa-paired.jsonl --fields experiments/evidence/business/fields.jsonl --out business.html
```

在源码根目录安装依赖后，运行 `python -m experiments.delivery --out login-run` 可在临时库中演示四条登录路径、两种故意误改和过期申请拦截。请使用新的输出目录。默认使用脚本，真实模型模式另见实验说明。

### 生成离线报告

Python 3.10+，在虚拟环境中运行。已装 uv 的用户也可以直接执行第一条命令。

```sh
uvx --from git+https://github.com/zhaoqda/contextmesh.git contextmesh demo --html review.html
```

从仓库源码安装可用以下命令。Windows 使用 `.venv/Scripts/` 下的可执行文件。

```sh
python -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/contextmesh demo --html review.html
```

打开 `review.html`，点选 T-17 和 T-20 查看同一个旧词在两条用例中的不同作用。用前后按钮逐条核对，关闭前导出进度。演示创建临时 SQLite 库、一个回环 HTTP MCP 服务和两个客户端，Alice 从[对话](contextmesh_review/discussion.txt)中提取已确认的变更并在演示库里模拟批准，Bob 以只读身份检查[示例文件](contextmesh_review/sample.md)。不需要模型密钥。演示结束时清理临时数据库。报告是独立文件，可离线筛选、搜索、复制建议、导出完整审查记录。

## 把对话中的决定交给同事

在源码目录安装并激活虚拟环境。第一次预览可离线运行。摘录、主题、人群和来源中出现常见的密钥赋值、Bearer 凭据或私钥标记时，提取流程会提前停止。此检查可能漏判或误判，提交前请人工删除敏感信息。

```sh
contextmesh capture contextmesh_review/discussion.txt
```

示例第 2 行讨论人脸识别，第 3 行决定企业试点改用邮箱，第 4 行仍在询问欢迎页。默认提取器按行识别中文确认措辞、动作和人群，只生成第 3 行的草稿。可用 `--topic 登录验证` 补充主题，或用 `--audience 企业试点` 补充缺失的人群。后续决定覆盖前文会将旧稿标为 superseded，撤回和局部覆盖会要求复核。含分享限制的摘录会被拦下。复杂口语、跨行指代以及隐含条件仍需人工检查。

服务启动并设置 `CONTEXTMESH_TOKEN` 后，用下方命令选择一条。此时先读取现行范围，展示项目、发布人、依据、父版本和拟共享内容。输入 `YES` 才会调用发布工具。其他输入取消。仅提交已确认的结论与来源定位，逐行原话留在本机。想让同事查到原始出处，可传 `--source` 指定可访问的会议记录名称或链接。

```sh
contextmesh capture contextmesh_review/discussion.txt --share 3
```

如需模型处理更自由的措辞，可以显式加 `--llm`。这会把选定文件全文和主题、人群提示发送给指定的 OpenAI 兼容 Chat Completions 接口。用 `CONTEXTMESH_CHAT_URL` 指定完整 HTTPS 地址或本机 HTTP 地址，`CONTEXTMESH_CHAT_MODEL` 指定模型名，按需设置 `CONTEXTMESH_CHAT_KEY`。接口需支持 JSON 输出。客户端核对行号、结论原文、短语和来源范围，仍需人工确认。请只选择有权发送的对话片段。

## 用自然语言找决定

基础安装按字面命中和中文双字词重合度排序。可选的中文向量模型在本机运行。需要在执行检索的环境中安装，MCP 查询使用服务端模型，Markdown 审查使用客户端模型。

```sh
python -m pip install ".[semantic]"
contextmesh setup-model
contextmesh demo --html semantic-review.html
```

安装命令从 Hugging Face 下载约 24 MB 的固定版本 [BGE small zh v1.5 量化模型](https://huggingface.co/Xenova/bge-small-zh-v1.5) 和分词器，校验 SHA-256 后加载。默认目录为 `~/.cache/contextmesh/bge-small-zh-v1.5`，可用 `CONTEXTMESH_MODEL_DIR` 指定。安装后重启已运行的服务。推理使用 CPU，无需向外部服务发送查询和决定。

```sh
contextmesh recall "退货后钱什么时候能到账" --audience 公众 --limit 3
```

`recall` 需要连接已有的项目服务并设置成员凭据。未指定人群时返回项目内的候选及生效范围。混合模式按字面命中、词项重合度和向量余弦相似度排序。缺少共同词时，向量相似度达到 0.55 才会列入候选，这是初始阈值。每次只对授权项目的生效决定打分，进程内缓存文档向量，首次查询的耗时随决定数量增加。通过 `--json` 查看各项的命中理由及检索模式。相似度不代表正确概率，审查报告中的语义候选一律待确认。

## 给团队开一个持久项目

在同一目录运行以下命令。首次授权时创建项目。每条 grant 输出一枚成员专属 token，在客户端的凭据配置中使用。对同名成员再次 grant 会轮换 token；revoke 会使该身份的凭据失效。

~~~sh
.venv/bin/contextmesh grant login alice
.venv/bin/contextmesh grant login bob --role reader
.venv/bin/contextmesh serve
~~~

默认地址为 http://127.0.0.1:8787/mcp ，数据保存在当前目录的 contextmesh.sqlite3。可以在子命令前用 --db 指定持久文件路径。所有进程使用同一个数据库文件。另一台电脑可通过 SSH 端口转发访问同一服务（在成员电脑执行，替换 team-host 为实际 SSH 主机）：

~~~sh
ssh -N -L 8787:127.0.0.1:8787 team-host
~~~

也可以在服务前配置带 TLS 的反向代理，转发至回环地址并传递认证头；若使用 SDK 的本地主机校验，转发给后端的 Host 设为 127.0.0.1:8787。团队成员通过 HTTPS 端点连接。新成员默认是 editor，可发布和更新本项目的共享结论、提交执行计划，只可撤回自己的记录。reader 可查询和追溯。对同名成员重新 grant 时省略角色会沿用原权限，指定角色会同时变更权限和轮换凭据。旧版成员在升级后仍为 editor。撤回会保留历史。

## 审查自己的文件

1. 在 MCP 客户端通过 `publish_context` 发布已确认的决定。可选的 `phrase` 从结论原文选取 2–120 个字符的正向关键短语。例如结论“使用短信验证码”对应“短信验证码”，新版本“使用邮箱验证码”对应“邮箱验证码”。服务校验短语确实包含在原文中。
2. 如有确定的同义称呼，在服务端数据库所在目录执行 `contextmesh alias login 首批企业客户 --to 企业试点`。目标必须是当前生效的人群，别名只在该项目使用。移除用 `contextmesh alias login 首批企业客户 --remove`。
3. 在接手者本机配置环境变量 `CONTEXTMESH_TOKEN`，值为其个人凭据。文件需包含“用例”“适用对象”“验收动作”三列，顺序不限。以下命令假设已激活虚拟环境。

```sh
contextmesh review acceptance.md --html handoff.html
contextmesh review acceptance.md --topic 登录验证 --json
```

客户端默认连接本机 8787 端口，可用 `--url https://team.example/mcp` 指定团队服务。只向服务提交去重后的人群名称和可选的精确主题，原文在本机比对。一次最多 100 个人群、200 条生效规则，超过时请按主题或清单拆分。HTML 包含清单原文和匹配的项目依据，写入时要求使用新文件名。

**审查边界**　默认按字面短语和常见中文否定句式检查。未指定短语时会尝试提取简短结论。多主题冲突、范围缺失和部分反向表达会交给人确认。“短语一致”只说明命中规则，完整语义仍需审阅。工具保留原清单，报告里的修订建议由接手者决定是否采用。



## 接入 WorkBuddy

1. 在两位成员的客户端安装 [WorkBuddy Skill](dist/contextmesh-decisions.zip)，为普通任务提供何时查、何时写、如何引用的说明。
2. 在「专家·技能·连接器 → 连接器 → 自定义连接器」添加 Streamable HTTP MCP 服务。按 [配置示例](integrations/workbuddy/mcp.example.json) 填写端点和各自的 Authorization 头，在任务中启用该连接器。配置中的地址适合服务同机运行或已建立上述隧道的桌面端；云端执行需使用可达的 HTTPS 地址。[WorkBuddy 官方连接器说明](https://open.workbuddy.cn/docs/connector)
3. A 在自己的会话中输入：“发布到 login 项目：登录验证，企业试点和公众注册均使用短信验证码，来源是初版评审。” 核对共享摘要后确认，再输入：“企业试点改邮箱，公众不变，来源是周三评审。”
4. B 新建会话输入：“按项目决定，分别给企业试点和公众注册写登录验收用例，附当前决定 ID 和出处。” 交接时可以直接说：“检查这份验收清单，告诉我哪条引用过时，哪条缺依据，并列出最新决定的出处。” Skill 可先用 handoff_context 找到适用规则及前序版本，再对已有的 ID 批量核对，最后回到原文判断。自然触发依赖客户端；也可显式选中技能和连接器。
5. 用测试身份独立读取各人群的现行版本，再写允许、拒绝和边界用例。若项目需要提交配置，让编辑者用 `prepare_execution` 和 `check_execution` 展示完整计划，经确认后提交。冲突时应停下来核对变化。[执行保护接入说明](docs/execution.md)

本版验证了官方 MCP Python SDK 客户端的端到端读写，WorkBuddy 桌面客户端尚待真人联调。原来的[本地清单示例](dist/contextmesh-demo.zip)仍可在无连接器时作为文件模式试用；文件模式使用各自已有的文件权限。

## 已实现的 MCP 工具

| 工具 | 行为 |
|---|---|
| extract_context | 从获准传给项目服务的对话摘录提取草稿，保留行号和原句。只预览，不写库。 |
| recall_context | 按自然语言问题召回当前生效的决定，支持人群限定和相关性排序。 |
| publish_context | 发布确认的主题、结论、来源和明确的人群；替代时携带各目标人群的现行 ID 数组，只更新指定人群。与现行版本不符时拒绝覆盖。 |
| search_context | 按子串和可选的人群过滤当前决定。每页最多 50 个决定。active_audiences 列出该决定仍生效的全部人群，audiences 记录发布时范围。 |
| handoff_context | 给定人群和可选主题，返回规范人群、当前规则、各人群至多五个前序版本和同一快照下的变更游标。传入 `include_history=false` 可跳过历史查询，返回空的 `previous` 数组。 |
| context_changes | 从 after 游标开始，每页按顺序读取最多 50 条发布、撤回事件。 |
| check_reference | 按旧 ID 和人群判定当前、待复核、人群不符、无当前规则或未知引用。 |
| review_checklist | 一次核对 1–100 条引用，按输入顺序返回每项结果、三类计数，以及按 ID 去重的现行决定和来源。 |
| recent_context | 分页读取项目历史、发布人、替代关系、撤回标记及当前有效人群。 |
| withdraw_context | 撤回自己的一条决定。旧版不会自动复活。 |
| prepare_execution | 按目标、主题和全部人群生成计划，固定各组决定 ID 及目标修订号。 |
| check_execution | 只读核对计划，返回本次依据和提交权限，不预留版本。 |
| commit_execution | 编辑者提交计划。写事务内重新核对权限和版本，按成员及请求 ID 去重。 |
| get_execution | 查最新或指定修订的回执与依据，确认哪些人群的规则后来又发生了变化。 |

每枚 token 只绑定一位成员及一个项目，数据库只保存 token 摘要。人群标签是业务规则的适用范围；项目成员均能读取项目内的共享记录。首版采用发布即生效、精确人群标签和文本检索。跨项目搜索、后台订阅通知与自主任务分派属于后续设计。

### 接手时只看新增变化

客户端保存 `handoff_context` 返回的项目和 `cursor`，下次对同一项目调用 `context_changes(after=cursor)`。处理完一页后保存返回的游标，若 `has_more` 为真则继续。撤回事件中的人群只包含撤回时仍受影响的范围。发布重试和重复撤回不会重复计数。事件从 0.6.0 升级时开始记录，只包含发布和撤回。别名映射和旧版本历史通过重新查询当前快照查看。跨设备同步游标由调用方负责。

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
- 首次打开旧库时，在事务中迁移单父版本历史并回填索引。升级时先停止旧服务，用 SQLite 备份工具保存数据库，再运行新版。写入 WAL 后应把库放在服务端本机磁盘；团队成员通过 MCP 访问。WAL 允许读快照与写事务并行，写事务仍然串行。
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
