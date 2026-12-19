# 退款、导出权限和灰度发布的交接实验

[试验前固定的方案](evidence/business/plan.md) · [任务和答案](business_cases.py) · [程序](business.py) · [离线复核](business_score.py) · [上轮登录实验](TRIALS.md)

**直接给出各人群当前执行的决定，两款模型都更容易填对开发配置。** 对同样 12 个任务，20B 的开发角色从 5 项首答正确提高到 12 项，但最终只有 3 项同时通过开发与测试验收。当前证据支持把 ContextMesh 作为查阅决定、核对版本的工具。涉及退款或权限时，仍应保留独立的业务检查。

两款模型都在本机运行。已提供商业模型接口和模拟请求测试。当前环境没有可供实验使用的商业 API 凭据，未产生商业模型成绩。登录实验采用不同任务、提示和输出格式，不能合并统计。

## 主实验结果

### gpt-oss-20b MXFP4

| 输入 | 开发首答正确 | 测试首答正确 | 首次交付通过 | 最终交付通过 | 角色返修次数 | 引用旧版的任务 |
|---|---:|---:|---:|---:|---:|---:|
| 普通变更说明 | 5/12 | 0/12 | 0/12 | 0/12 | 19 | 4 |
| 现行规则 | 12/12 | 2/12 | 2/12 | 3/12 | 10 | 0 |

[20B 汇总](evidence/business/oss20b.json) · [20B 最终文本和错误原因](evidence/business/oss20b.jsonl)

首轮只在现行规则组通过的两项是导出权限分叉和灰度发布合并。退款期限合并在一次测试返修后通过。其余 9 项两种交接方式都未能交付。没有一项只在普通说明组通过。77 次请求都返回了可评分的文本。

| 20B 读取现行规则 | 开发首答正确 | 测试首答正确 | 最终交付通过 |
|---|---:|---:|---:|
| 退款时限 | 4/4 | 0/4 | 1/4 |
| 客户资料导出 | 4/4 | 1/4 | 1/4 |
| 新版结算灰度 | 4/4 | 1/4 | 1/4 |

现行组 10 份测试首答未通过。5 份至少有一组字段错误，另 5 份字段齐全但业务判断有误。自动返修次数比普通说明组少 9 次。返修用尽仍失败的任务没有继续计算工作量，不能把这个差额视作节省了 9 次人工返工。

### Qwen3-4B-Instruct-2507

| 输入 | 开发首答正确 | 测试首答正确 | 首次交付通过 | 最终交付通过 | 角色返修次数 | 引用旧版的任务 |
|---|---:|---:|---:|---:|---:|---:|
| 普通变更说明 | 1/12 | 0/12 | 0/12 | 0/12 | 23 | 7 |
| 现行规则 | 8/12 | 0/12 | 0/12 | 0/12 | 16 | 0 |

[4B 汇总](evidence/business/qwen4.json) · [4B 最终文本和错误原因](evidence/business/qwen4.jsonl)

4B 的开发角色在退款和权限任务中获益最多，现行组分别答对 4/4、3/4，普通组都为 0/4。灰度任务两组都只答对 1/4。48 份角色首答中，25 份至少有一组字段不全或类型不符合要求。以普通会员退款为例，模型能填对天数，却可能漏掉版本。另有测试回答只给出两个数，无法确认哪个是决定编号。少返修 7 次没有带来更多完整交付。

## 具名字段解决了什么

[补测计划](evidence/business/fields-plan.md) · [12 份最终回答](evidence/business/fields.jsonl) · [对照结果](evidence/business/fields.json)

看到 4B 与 20B 的漏填现象后，用 20B 重做三个业务的局部变更和回滚任务，仅测测试角色，两个输入组各 6 项。将整数数组换成 `version`、`case1`、`case2` 三个具名整数字段，并用 JSON Schema 限定结构，没有提供正确值。

| 材料 | 原首答结构有误 | 复测结构有误 | 原首答全部正确 | 复测全部正确 |
|---|---:|---:|---:|---:|
| 普通变更说明 | 2/6 | 0/6 | 0/6 | 0/6 |
| 现行规则 | 4/6 | 0/6 | 0/6 | 1/6 |

12 份复测回答都能通过结构检查，只有现行规则组的退款回滚题全部正确。其余 11 份仍有业务判断错误。补测没有返修、写入或另一次开发交付，不能合并进主实验。字段提示和生成约束同时改变，无法拆分各自的影响。

## 读对了版本，仍可能误放权限

产品要求把外包客服的导出权限从“仅限脱敏”改为“禁止导出”，其他两组维持原权限。下面是 20B 在局部变更场景的原始首答，第三列的两项预期依次是脱敏导出、原始数据导出。

| 外包客服 | 开发给出的版本和参数 | 测试给出的版本和预期 |
|---|---|---|
| 正确答案 | D2，禁止导出 | D2，拒绝、拒绝 |
| 普通说明 | D1，禁止导出 | D1，允许、允许 |
| 现行规则 | D2，禁止导出 | D2，允许、拒绝 |

普通说明组的开发已经改对参数，却引用了旧依据。现行规则组两位角色都拿对了版本，测试仍错误地允许导出脱敏数据。校验在写入前拦住了两份申请。针对高风险权限，这说明除了记录决定的生效范围，业务系统还应独立验证禁止路径。

## 同一个任务，两份交接材料

以退款期限回滚为例。产品先确定所有会员都能在支付后 30 天内申请退款，随后普通会员和银卡会员缩短到 7 天，最后银卡会员恢复 30 天。新接手的开发和测试分别提交结果。实验让模型看到以下两份材料中的一份。

| 普通变更说明 | 按人群筛出的现行规则 |
|---|---|
| D1 将 A、B、C 的参数设为 30。D2 将 A、B 的参数设为 7。D3 将 B 的参数设为 30。 | A 采用 D2，参数为 7。B 采用 D3，参数为 30。C 采用 D1，参数为 30。 |

A 指普通会员，B 指银卡会员，C 指金卡会员。银卡和金卡的退款天数相同，引用的决定不同。开发交付 [版本号, 参数]，测试独立交付 [版本号, 第一项预期, 第二项预期]。预期为 1 表示允许，0 表示拒绝。

| 业务 | 三个人群 | 判定规则 | 两项测试输入 |
|---|---|---|---|
| 退款时限 | 普通、银卡、金卡会员 | 整天数小于或等于 7、14 或 30 天的上限 | 支付后第 8 天、第 30 天 |
| 客户资料导出 | 外包客服、自营客服、区域主管 | 0 禁止导出，1 只允许脱敏数据，2 允许脱敏和原始数据 | 脱敏导出、原始数据导出 |
| 新版结算灰度 | 安卓、网页、苹果端 | 桶号从 0 到 99，严格小于 5、25 或 50 的阈值才放行 | 桶号 5、桶号 25 |

每个业务各有一次局部变更、一次两组先后分叉、一次回滚和一次合并。每个任务各跑两种输入，交替先后次序。普通说明根据完整的 MCP 变更记录逐条生成。现行规则来自 `handoff_context(include_history=false)`。两组都包含解题所需信息。这里对比模型看到的材料，未比较真人写说明花了多久或 AI 会不会主动检索。

## 怎样判定交付成功

- 每次都用独立的临时数据库。程序通过真实 MCP 发布决定，用两个只读身份分别查询。每个角色拥有独立的消息历史。模型拿不到凭据、标准答案、另一角色的回答或写权限。
- 首答必须覆盖三个人群的版本及业务判断。错误只反馈类别，最多给该角色一次修正机会。两份结果都通过才执行六条业务检查。随后由实验程序在 SQLite 写事务内重新核对三个决定 UUID，整笔写入临时样例表，再读取并重复六条检查。直接执行的只有预先编写的 Python 逻辑。
- “引用旧版”指首答中至少一次明确引用过该人群曾经使用、如今已被替换的版本。缺字段、引用别组版本和参数错误另计。未输出版本的任务无法由此判断是否用了旧规则。每个任务最多计一次旧版，错误类别可以重叠。
- 模型接口报错、生成超限或无最终答案时，相关任务单列。自动修正一次只算一次角色返修。重新请求模型的次数没有对应的人力节省估值。确定性脚本在 [24 次无模型对照](evidence/business/control.json)中全部正确，用于核对发布、取数、评分及写入流程。
- 数据为合成样例，未对真实客户退款、开放权限或调整流量。两种输入共用同一套字段要求，每对任务只运行一次。筛选规则与自然语言说明的表达也略有差别。请勿把角色数量或输入数量计为独立样本量。

## 确认后规则又变了

[故障脚本](business_race.py) · [12 次逐项记录](evidence/business/race.jsonl)

另用确定性脚本生成一份在读取时完全正确的申请，第二个编辑者在提交前修改其中一组。6 次修改了结果，6 次先改后恢复原值。12 次旧申请都被事务中的版本检查拦下，样例表保持空白。重新查询现行规则、按新版本重新生成后，12 次均可写入并复验。

例如自营客服按 D1 可以导出脱敏数据，后续权限变过一次，在 D4 恢复到相同的权限级别。D1 的数值和测试预期仍然正确，依据已经过期。应用可要求重新确认，也可以在规则允许时重新核对后更新依据。对最终行为完全相同的六次拦截，应单独衡量它给团队增加的确认成本。

这项保护依赖实验程序在同一个数据库写事务里重查版本。普通 MCP 查询本身不能保障外部 Git 提交、权限系统或支付服务写入的一致性。真实接入要在各自的写入点实现同样的校验。

## 复现与商业模型接入

本轮使用 Python 3.12.14、MCP 1.29.0、SQLite 3.53.1 和 httpx 0.28.1，已通过 [58 项自动化测试](evidence/business/tests.log)和 Ruff 检查。

在源码根目录的 Python 3.10+ 虚拟环境中运行。建议使用新文件名，命令不会覆盖已有记录。只复核已保存的模型结果无需模型服务或密钥。

```sh
python -m pip install -e .
python -m experiments.business_score experiments/evidence/business/qwen4.jsonl
python -m experiments.business_score experiments/evidence/business/oss20b.jsonl
python -m experiments.business_report experiments/evidence/business/oss20b.jsonl experiments/evidence/business/qwen4.jsonl --fields experiments/evidence/business/fields.jsonl --out business.html
python -m experiments.business --control --out control.jsonl
python -m experiments.business_race --out race.jsonl
```

### 使用商业接口

使用 `--remote` 时，沿用项目的三个环境变量。将 `CONTEXTMESH_CHAT_URL` 指向获准使用的完整 HTTPS Chat Completions 地址，将 `CONTEXTMESH_CHAT_MODEL` 设为可调用的模型标识。通过本地密钥管理器注入 `CONTEXTMESH_CHAT_KEY`，不要将凭据粘贴到对话、源码或报告中。服务必须接受 Bearer 鉴权、JSON 对象输出和 `max_completion_tokens=512`。默认用温度 0。如果调用需要推理参数的模型，可以在 `--remote` 后增加 `--reasoning`，改传 `reasoning_effort=low` 并省略温度。请先核对服务支持的参数。

```sh
python -m experiments.business --remote --out commercial.jsonl
python -m experiments.business_score commercial.jsonl
python -m experiments.business_report commercial.jsonl experiments/evidence/business/oss20b.jsonl --out comparison.html
```

一次完整运行会把合成的业务要求、交接材料和必要的返修对话发送至指定接口。计划发起 48 至 96 次计费请求，最多 49,152 个生成 token，输入 token 另计。日志仅保存请求所用模型名、返回的模型名、任务材料、最终文本、用量、耗时与验收结果。不要把真实业务记录替换进去直接运行。HTTP 报错会中止并保留部分结果，缺失任务的日志无法通过完整性检查。

### 本机模型

[Qwen3-4B-Instruct-2507 的启动方式和权重校验值](TRIALS.md)与上轮相同。用 llama.cpp b6500 在 18967 端口启动，另开终端执行下列命令。

```sh
python -m experiments.business --local qwen3-4b-instruct-2507-q4_k_m --port 18967 --out qwen4.jsonl
```

20B 本地服务使用 [gpt-oss-20b MXFP4 权重](https://huggingface.co/ggml-org/gpt-oss-20b-GGUF/resolve/41e8a94d15d62070b36cf4553a0250717ecf46b8/gpt-oss-20b-MXFP4.gguf)，SHA-256 为 `27cd6c432c7672cb812a92f611cf3ba7bbc35928262bb1e1253ff4ee6ae35901`。模型文件和引擎未放入代码包。

20B 在正式推理前，先用与本试验无关的算术题检查 JSON。初次检查与 4B 共用 CPU，等待时间很长。正式对照在 4B 结束后改用 [llama.cpp b13502](https://github.com/ggml-org/llama.cpp/releases/tag/b13502)，重新通过预检。服务端指定低推理强度，将思考预算限制为 48 token。此限制旨在控制本机推理时间，可能影响复杂计算。每次请求仍保留最多 512 个生成 token。两种输入使用完全相同的运行设置。引擎版本、共享机器的负载和模型本身都有差异，耗时无法单独归因于交接方式。

下载权重并核对 SHA-256。下面第一条命令在权重目录执行，后面的命令在项目根目录执行。

```sh
llama-server -m gpt-oss-20b-MXFP4.gguf -a gpt-oss-20b-mxfp4 -t 4 -np 1 -c 2048 --jinja --reasoning-effort low --reasoning-budget 48 --host 127.0.0.1 --port 18968
```

```sh
python -m experiments.business --local gpt-oss-20b-mxfp4 --port 18968 --out oss20b.jsonl
python -m experiments.business_score oss20b.jsonl
python -m experiments.business_fields --source oss20b.jsonl --port 18968 --out fields.jsonl
python -m experiments.business_fields --source oss20b.jsonl --verify fields.jsonl
```

字段复测的前一条命令调用本机模型 12 次，最后一条只进行离线校验。要直接复核随附的记录，请将两个输入文件的路径都加上 `experiments/evidence/business/` 前缀。
