# ContextMesh 交接试跑

[WorkBuddy 双会话操作说明](../integrations/workbuddy/TRY.md) · [现有实验的应用保护与验收规则](DELIVERY.md)

**本次最有用的发现**　在 4B 模型上，给测试角色写清楚如何填写拒绝用例后，使用 ContextMesh 现行规则的四个任务全部首次通过。使用普通变更说明时，两项首次通过，两项仍按旧规则做。故障恢复的本机演练通过。双会话只完成 MCP 预检，还缺 WorkBuddy 桌面端实测。

后续在[退款、权限和灰度任务](BUSINESS.md)中扩大了业务范围。新任务需要不同的字段和测试判断，结果单列。

## 只改一句话，实际交付有什么变化

测试角色原来看到“deny（拒绝另一方式）”。初测后，只在测试要求中加了下面这句话。这里沿用普通 JSON 输出，没有启用后文的结构约束。

> 每组 allow 填该组当前生效的方式，deny 必须填 sms 和 email 中与 allow 不同的那一种，两项都要填，不能留空。

| 4B 使用的输入 | 原提示首次通过 | 修改后首次通过 | 修改后返修次数 | 修改后最终通过 |
|---|---:|---:|---:|---:|
| 普通变更说明 | 0/4 | 2/4 | 3 | 2/4 |
| 按人群筛出的现行规则 | 0/4 | 4/4 | 0 | 4/4 |

两种输入各做四种变更。每个通过的任务都运行了提交前后的正反测试。普通说明组失败的两项都涉及短信改为邮箱。一个具体例子是产品只改了企业试点，开发已正确改成邮箱，测试还要求试点用短信，并引用了 D1。即使允许返修一次，两人仍然没有达成一致。程序拒绝了这次交付。

**适合下一步试点的组合**是按人群给出现行规则，明确要求同时写出正例和反例，最后独立核对版本与测试结果。现有对照来自同一个登录案例，提示经过针对性调整，每个场景只运行一次。要验证节省人力的幅度，还需要换未参与调试的业务，记录首次评审后的人工返修、补测和重新确认时间。

[补测方案](evidence/comparison/clarity-plan.md) · [逐任务日志](evidence/comparison/qwen4-explicit.jsonl) · [补测前后对照](evidence/comparison/clarity.json)

## 换模型之后，哪一步有改善

**同样的提示、同样的 8 个任务，首次答对的角色从 1.5B 的 2/16 上升到 4B 的 8/16。** 但 4B 没有一项任务能让双方首次都通过。最常见的问题出在反向用例。比如试点已改成邮箱，测试知道应允许邮箱，却没写明应拒绝短信。缺一条负向断言，整个任务就不能交付。

[三款模型的匹配结果](evidence/comparison/upgrade.json) · [追加模型的计划](evidence/comparison/upgrade-plan.md) · [4B 原始回答与验收记录](evidence/comparison/qwen4.jsonl)

| 模型 | 输入 | 首次答对的角色 | 双方首次通过 | 限次返修后累计通过 | 角色返修次数 |
|---|---|---:|---:|---:|---:|
| Qwen2.5 0.5B | 普通变更说明 | 0/8 | 0/4 | 0/4 | 8 |
| Qwen2.5 0.5B | 现行规则 | 0/8 | 0/4 | 0/4 | 8 |
| Qwen2.5 1.5B | 普通变更说明 | 2/8 | 0/4 | 0/4 | 6 |
| Qwen2.5 1.5B | 现行规则 | 0/8 | 0/4 | 0/4 | 8 |
| Qwen3 4B | 普通变更说明 | 4/8 | 0/4 | 1/4 | 4 |
| Qwen3 4B | 现行规则 | 4/8 | 0/4 | 0/4 | 4 |

四个场景交叉改变“谁改了”和“从哪种方式改到哪种方式”。普通说明是预先写好的短句，例如“D1 两组都用 sms。D2 仅把企业试点改为 email，另一组仍按 D1。”现行规则由 ContextMesh 的 `handoff_context` 按人群筛选。两组都拥有足够的信息。每次用全新项目，开发和测试各有自己的 MCP 身份，程序查询后按实验组构造输入，两个角色看不到对方的答案。

一个角色必须同时答对两个人群的版本、方式和全部必填字段。每个角色最多调用两次模型，第一次出错只反馈错误类别。只有双方都答对，程序才绑定真实决定 UUID，运行四条正反用例，核对版本后整笔提交，再从临时库重跑四条。返修次数只统计模型重新提交的次数。这里没有测量真人修改代码或反复确认的时间。

同样 8 个任务，0.5B、1.5B 和 4B 的单任务中位耗时分别为 3.15、11.15 和 18.39 秒。4B 比 1.5B 少了 6 次自动返修，总耗时多了 55.70 秒。这是本机四线程的结果，不能直接用来估算线上调用成本。

### 把字段限制住，模型会选对吗

[诊断方案](evidence/comparison/probe-plan.md) · [4B 逐条输出](evidence/comparison/qwen4-schema.jsonl) · [评分器](score_trials.py)

看到字段错误后，用同样的首轮输入和种子重跑，额外限定 JSON 结构、字段名和可选值。两个角色各答一次，没有返修或写入。每组都可以选 sms 或 email、D1 或 D2，约束没有指定每组的正确值，也没有禁止允许和拒绝选同一个值。下表统计两个角色同时答对的任务。

| 受约束的输出 | 普通变更说明 | 现行规则 |
|---|---:|---:|
| Qwen2.5 0.5B | 0/4 | 0/4 |
| Qwen2.5 1.5B | 0/4 | 0/4 |
| Qwen3 4B | 3/4 | 4/4 |

1.5B 在现行规则组的四份开发配置全对，但四份测试都把允许和拒绝写反了。4B 在同组八份回答都正确。普通说明组的失误发生在公众版从短信改到邮箱时，开发沿用了 D1。这一项之差值得在新任务上复查。样本太少，无法确认现行规则普遍优于清楚的变更说明。

### 把约束接入实际交付

[无约束运行](evidence/login-qwen4/run.json) · [复测方案](evidence/comparison/structured-plan.md) · [受约束的运行](evidence/login-qwen4-structured/run.json) · [提交后验收](evidence/login-qwen4-structured/committed.log)

再用原来固定的交付脚本做了一次单独对照。两个模型会话先提出查询请求，程序调用 MCP，然后将查询结果分别交回各自会话。4B 在原模式下正确查出两条决定、填写了正确的允许方式和版本，但两组 `deny` 都给了空字符串。校验失败，未发出写入申请。

启用新增的 `--structured` 后，保持工具选择、提示、采样和校验逻辑不变，只在最终回答时约束字段及候选值。4B 按预期给出试点允许邮箱、拒绝短信，公众版允许短信、拒绝邮箱。候选配置和提交后的四条用例均通过，两种故意误改各触发对应人群的两条失败。重试只拿到原回执，后续试点升至 D3 时旧申请被拦下，最终只有一条业务记录。

这次复用了早期的固定任务，不能并入上方 4/4。该选项仅接入[示例交付命令](DELIVERY.md)，未改变团队 MCP 服务和用户的 WorkBuddy 全局模型设置。

### 原始 48 个任务

[原计划](evidence/comparison/plan.md) · [完整分组结果](evidence/comparison/summary.json) · [0.5B 记录](evidence/comparison/qwen05.jsonl) · [1.5B 记录](evidence/comparison/qwen15.jsonl) · [脚本对照](evidence/comparison/control.jsonl)

最初两款模型各测 6 种输入，除了上表的两种，还测了旧快照、完整历史、标明生效状态的历史、现行规则加可选历史查询。48 个任务中没有一项完成交付，96 份角色首答中 78 份的人群或字段不合格。总计 189 次调用，含 3 次补查和 90 次自动返修。无基础设施错误。因为不完整的字段无法判定是否沿用了旧决定，旧版本错误数不能单独用来排名。相同的四个场景由确定性脚本读取现行规则时，4/4 均通过写入前后的用例。

第三款模型是观察到上述结果后追加的，只复测了表中两种输入。三款模型首轮提示、种子和预算已逐项核对。不同代际的模型分词器和训练过程也有差异，无法把提升单独归因于参数量。早期[单模型 3/3](README.md)用了另一种提示和同一份固定快照，不能与这次四种变更路径直接合并。

## 客户端预检

在这台 Linux 环境中没有找到 WorkBuddy 桌面端或可操作它的插件。[两个 Python SDK 会话](evidence/sdk-check.json)读取各自临时连接器配置中的地址与凭据，并发连接同一 MCP 服务，分别提交带 UUID 的开发配置和验收预期。服务用不同身份检查两份回答。两位均通过。这覆盖本机协议与权限，不覆盖桌面端导入、自动选用工具、账号登录和真实协作。

## 真实故障恢复

[故障轨迹](evidence/recovery.json) · [可重跑脚本](recovery.py)

本轮使用独立的服务进程和两个 Python MCP 客户端进程。产品脚本在 D1 之后加入 50 条无关主题，再发布试点变更 D52，使关键变更落在第二页。此处 D 后的数字是项目内发布事件序号。测试用确定性规则生成配置，隔离模型波动。每次只终止实验自己创建的子进程。

| 故障点 | 实际结果 |
|---|---|
| 开发进程在查询前被强制终止 | 重启后从游标 1 读取两页，分别含 50 和 1 条事件，找到 D52 |
| 测试进程在查询后被强制终止 | 未确认的进度没有提前保存。重启后重读两页，结果完全一致 |
| 开发进程在持久化请求后、提交前被终止 | 产品在中断期间发布 D53。旧申请只在试点发生冲突，业务表仍为空。双方从游标 1 重读 50 和 2 条事件 |
| 提交后延迟响应 | 另一连接确认成功记录可见后，服务延迟发送响应。客户端在 1 秒期限触发 MCP 408 超时，游标仍为 1 |
| 提交后强制终止服务并重启两客户端 | 新凭据可用，旧测试凭据返回 HTTP 401。开发凭同一请求号重试，收到原回执。三次申请仅一次生效，双方游标均更新到 53，再查询没有遗漏或重放 |

本轮是一次连续故障演练。进程确实被终止，超时由本地服务刻意延迟响应触发。没有断电或跨设备故障，没有测量线上故障率。客户端通过临时文件、原子替换和本地请求号实现恢复。生产环境仍需要持久存储、设备身份管理和独立的恢复演练。

## 如何复现

本地 Python 3.12 完成 [46 项自动化测试](evidence/trials-tests.log)和 Ruff 检查。测试会用存档重新评分，覆盖进程中断、超时恢复及错误输出拦截。重新推理需另行启动对应模型。

在项目根目录执行。脚本使用临时库和随机本机端口，请为结果选择新文件名。

```sh
python -m pip install -e .
python -m experiments.workbuddy --sdk-check --out sdk.json
python -m experiments.recovery --out recovery.json
python -m experiments.score_trials
python -m experiments.score_trials --upgrade
python -m experiments.score_trials --clarity
```

最后三条命令只校验、重算已保存的结果。重新推理请参考[本地模型启动说明](README.md)。三款模型均用 Q4_K_M 量化，使用 llama.cpp b6500、4 个 CPU 线程、上下文 2048、单槽。先运行 1.5B，再运行 0.5B，最后追加 4B。模型文件和推理引擎未打包。

| 模型和下载位置 | SHA-256 |
|---|---|
| [1.5B Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf) | `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e` |
| [0.5B Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf) | `74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db` |
| [Qwen3-4B-Instruct-2507](https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF/resolve/main/Qwen3-4B-Instruct-2507-Q4_K_M.gguf) | `3605803b982cb64aead44f6c1b2ae36e3acdb41d8e46c8a94c6533bc4c67e597` |

```sh
mkdir trial
cp experiments/evidence/comparison/*plan.md trial/
python -m experiments.comparison --control --output trial/control.jsonl
python -m experiments.comparison --model qwen2.5-1.5b-instruct-q4_k_m --port 18965 --output trial/qwen15.jsonl
python -m experiments.comparison --model qwen2.5-0.5b-instruct-q4_k_m --port 18966 --output trial/qwen05.jsonl
python -m experiments.format_probe --source trial/qwen15.jsonl --port 18965 --output trial/qwen15-schema.jsonl
python -m experiments.format_probe --source trial/qwen05.jsonl --port 18966 --output trial/qwen05-schema.jsonl
python -m experiments.score_trials trial
```

每个推理服务启动时传入匹配的模型文件、`-a` 模型名及上述端口。日志为合成样例，保留全部提示、响应、校验结果、耗时和 Token。不同硬件及引擎版本可能影响复跑结果。

### 单独运行 4B

将上表中的 4B 文件下载到仓库外。核对校验值后，在模型所在目录启动 llama.cpp。

```sh
llama-server -m Qwen3-4B-Instruct-2507-Q4_K_M.gguf -a qwen3-4b-instruct-2507-q4_k_m -c 2048 -t 4 -np 1 --host 127.0.0.1 --port 18967
```

另开终端回到项目根目录。如果只复跑 4B，可以新建 `trial`，复制上面的方案文件和已附的 `qwen05*.jsonl`、`qwen15*.jsonl` 作为对照。

```sh
python -m experiments.comparison --model qwen3-4b-instruct-2507-q4_k_m --port 18967 --focus --output trial/qwen4.jsonl
python -m experiments.format_probe --port 18967 --source trial/qwen4.jsonl --output trial/qwen4-schema.jsonl
python -m experiments.score_trials --upgrade trial
python -m experiments.comparison --model qwen3-4b-instruct-2507-q4_k_m --port 18967 --focus --explicit --output trial/qwen4-explicit.jsonl
python -m experiments.score_trials --clarity trial
python -m experiments.delivery --structured --model qwen3-4b-instruct-2507-q4_k_m --port 18967 --out trial/login-qwen4-structured
```

要复现未约束的固定任务，去掉最后一条命令中的 `--structured` 并选择新的输出目录。本次未约束运行因为两个空的 `deny` 在写入前退出，退出码非零。脚本在退出时仍会保存 `run.json`。
