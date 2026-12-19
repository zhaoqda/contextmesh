# 登录交接实验的验收与复现

[项目进展](../docs/ContextMesh-progress.md) · [模型实跑记录](evidence/login/run.json) · [请求结构](evidence/login/schema.json) · [应用工具](login_contract.py) · [自动化验收](../tests/test_delivery.py)

## 追加的 Qwen3-4B 运行方式

在[对照试跑说明](TRIALS.md)中启动 4B 后，可对最终答案启用 `--structured`。该模式使用 llama.cpp 支持的 `response_format.schema` 接口，要求开发和测试返回各自的必填字段。它只适用于这个固定的 D1/D2 登录示例。工具调用、人群选择、真实版本检查和提交验收照常进行。若后端不支持该格式，需更换兼容的推理服务。原始模式仍然可用。

```sh
python -m experiments.delivery --structured --model qwen3-4b-instruct-2507-q4_k_m --port 18967 --out login-constrained
```

下文保留早期的 1.5B 运行记录。要复核旧 `run.json` 中的源码哈希，可以在临时副本中先检出实验基线 `git checkout 8dc7f199e38495b9eb104e49b1defdd0a340d997`，再执行 `git apply experiments/evidence/before-structured.patch` 还原旧版交付和模型脚本。该副本只用于比对旧代码，后续实验依赖新版脚本。

## 从零复现

在源码根目录运行。推荐 Linux x86-64 和 Python 3.12，版本清单按本次运行环境生成。其他平台可直接用项目的开发依赖。默认只连接本机临时服务，不需要模型、凭据或现有项目库。每次必须给出一个新目录。

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r experiments/evidence/requirements.lock
python -m pip install -e . --no-deps
python -m experiments.delivery --out /tmp/login-scripted
python -m unittest discover -s tests -p test_delivery.py -v
```

要复现真实推理，请按[模型安装与启动说明](README.md)启动 llama.cpp b6500。这里用 Qwen2.5-1.5B-Instruct Q4_K_M、4 个 CPU 线程、上下文 2048、单槽、温度 0.2、种子 42、每次最多 160 个输出 Token。服务仅监听本机，模型文件 SHA-256 为 `6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e`。不同推理后端可能得到不同答案。

```sh
python -m experiments.delivery --model qwen2.5-1.5b-instruct-q4_k_m --port 18965 --out /tmp/login-model
```

复跑完整测试时，把 `CONTEXTMESH_MODEL_DIR` 指向已下载的 BGE 目录。若未安装本地语义模型，可用 `contextmesh setup-model` 安装，或保留可选测试跳过的标记。测试会重放已保存的回答并运行脚本实验，不会重新请求生成模型。

```sh
python -m unittest discover -s tests -v
ruff check .
```

## 一次交付如何判定

1. 产品脚本发布 D1，两个身份分别保存自己的待办和读取游标 1。产品仅为企业试点发布 D2。重启服务，验证旧版本批量发布被拒绝，公众版仍引用 D1。
2. 两个模型会话互相隔离。程序指定唯一可调用的只读工具，模型选择要查询的人群，程序验证参数并执行真实 MCP 查询。开发生成[配置](evidence/login/dev.json)，测试独立生成[验收用例数据](evidence/login/qa.json)。程序从各自的读取结果补齐 UUID，检查版本和字段，执行固定的 [Python 验收器](../examples/login/acceptance.py)。模型不能提交可执行代码。
3. 针对同一份测试，先运行正确配置，再分别替换公众版和试点的方式，恢复原配置后再跑。两次变异都必须恰好让该人群的正反两条断言失败。崩溃、少跑断言和错误人群失败均不合格。
4. 只有临时服务注册 `apply_login`。在同一 SQLite 写事务里，服务重验项目和编辑权限，对照每个人群的现行 UUID、发布序号、开发与测试产物和允许方式，成功时用一行保存完整配置与验收依据并写审计。任一人群冲突都拒绝整笔请求。拒绝时只记审计，不更新业务配置。
5. 写入后暂不推进客户端进度，模拟回执丢失。服务重启后用相同身份、请求号和内容重试，取回同一回执。验收器重新读取数据库里的配置并运行四条测试。只有确认成功后，各自的临时文件才保存游标 2。
6. 脚本模拟确认 D2/D1 后，产品把试点改成 D3。旧申请用新请求号提交，服务应只报告试点冲突。最后成功的配置仍为 D2/D1，双方从游标 2 都能查到待处理的 D3。后续需重新生成、复核和申请。决定变化不会自动切换业务配置。

## 故障和证据

实跑编号为 `bba94d612cff49f583d385294df85aa1`。记录内的 `attempts` 保留请求号、输入、响应和业务行数。每次尝试都逐行比较写入前后内容，`unchanged` 表示完全一致。审计记录单独保存身份、时间、请求号、内容指纹和结果。实验使用合成数据，日志会记录模型输入输出，请勿直接套用到真实会话。

| 前置状态与注入点 | 必须观察到的结果 | 复核位置 |
|---|---|---|
| D2/D1 分别生效 | 企业邮箱通过、短信拒绝，公众短信通过、邮箱拒绝 | [候选测试](evidence/login/candidate.log)、[落库后测试](evidence/login/committed.log) |
| 提交前故意让公众改用邮箱 | 公众两条失败，其余通过 | [变异配置](evidence/login/public_email.json)、[失败日志](evidence/login/public_email.log) |
| 提交前故意让试点仍用短信 | 试点两条失败，恢复后四条通过 | [变异配置](evidence/login/pilot_sms.json)、[失败日志](evidence/login/pilot_sms.log)、[恢复日志](evidence/login/restored.log) |
| 别的项目读取，或只读者写入 | 只看到凭据所属项目的数据，尝试写 Login 被拒 | `other_project`、`reader_write` |
| 方式为 2.0、缺人群、缺引用或缺 UUID | 拒绝并返回具体字段 | `invalid_method`、`missing_scope`、`missing_reference`、`missing_id` |
| 引用错位、正反例相同、两种跨范围误改 | 引用或业务内容不一致，配置不变 | `wrong_id`、`bad_denial`、`wrong_public`、`wrong_pilot` |
| 读到旧版本，或模拟确认后再变更 | 返回冲突人群，整笔拒绝 | `stale`、`at_confirmation`、`after_confirmation` |
| 已提交，客户端还没记住回执 | 相同请求返回原回执，改变内容复用请求号被拒 | `commit`、`lost_ack_retry`、`reuse_key` |
| 同一请求并发到达、撤回后再写、凭据轮换 | 仅一条记录，撤回后无可用版本，旧凭据返回 401 | [独立集成测试](../tests/test_delivery.py) |

正常执行的实跑中，15 次应用调用产生 15 条审计、1 条业务记录。13 次拒绝，1 次首次成功，1 次返回已有回执。幂等范围是项目、成员和请求号。重放成功回执只能证明原操作曾经成功，不能证明旧决定现在仍有效。请求指纹或应用记录均不代替权限检查。

### 不启动模型也能重放正反例

```sh
python examples/login/acceptance.py experiments/evidence/login/dev.json experiments/evidence/login/qa.json
python examples/login/acceptance.py experiments/evidence/login/public_email.json experiments/evidence/login/qa.json
python examples/login/acceptance.py experiments/evidence/login/pilot_sms.json experiments/evidence/login/qa.json
```

三次命令的预期退出码依次为 0、1、1。最后两条有意失败。完整重跑请执行上面的 `experiments.delivery` 命令。实验结束即清理临时数据库，`run.json` 保留最终记录和日志摘要。原始命令中的临时目录、动态端口、UUID、耗时和运行编号每次会变。

## 可复现基线

调整前把提交 `005962fa93cefe9c11c6e71acc63e748dec1da29` 和当时尚未提交的实验文件一起归档。单独检出该提交无法得到相同内容。[基线清单](evidence/baseline.json)列出各文件的 SHA-256、系统、CPU、Python、SQLite 和命令。[依赖清单](evidence/requirements.lock)固定当时的包版本。[归档校验值](evidence/baseline.sha256)对应另附的本地基线包，包内 `reproduction/` 包含 33 项测试和 Ruff 原始日志。没有将模型权重或成员凭据写入包中。

本轮模型实跑的 `source_sha256` 和 `output_sha256` 分别覆盖执行路径上的源文件与生成物。完整测试还覆盖项目隔离、撤销、查询与分页、并发更新、对话摘录、语义召回、离线审查和旧实验离线评分。

## 下一轮恢复验证

| 注入位置 | 预期行为 | 尚待验证 |
|---|---|---|
| 查询前，进程被终止 | 读取原检查点，重新鉴权，从旧游标取全部变化 | WorkBuddy 两个独立会话重新连接 |
| 查询后，尚未应用 | 不提前确认进度，重读后检测期间的新增决定 | 真实客户端进程中断和多页事件回放 |
| 确认后，写入前 | 携带原期望版本，冲突时不写入 | 本地已覆盖版本变化，待真人确认窗口测试 |
| 提交后，收回执前 | 保持同一请求号和内容，重试后只有一次效果 | 本地模拟丢弃回执，待真实网络超时和客户端重启 |

一次恢复成功要求没有漏掉相关变化、没有重复生效、没有跨项目访问，并能用请求号关联最终结果。遇到任何过期应用、部分写入或越权读取，直接判该次任务失败。
