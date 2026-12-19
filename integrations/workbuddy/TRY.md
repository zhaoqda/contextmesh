# 用两个 WorkBuddy 会话核对同一组变更

本机演练只使用合成登录规则。产品先让两组都用短信，再让企业试点改用邮箱。两个会话须分别读到对应版本，独立提交开发配置和测试预期。实验服务只监听运行它的电脑的回环地址，无法从其他电脑或云端沙箱连接。

## 启动

解压源码，在装有 WorkBuddy 的同一台电脑上进入项目根目录。使用 Python 3.10 或以上的虚拟环境。

```sh
python -m pip install .
python -m experiments.workbuddy --out workbuddy-result.json
```

程序在临时目录生成开发和测试各一份连接器配置，终端显示两个路径。不要把文件内容发到对话、提交到仓库或导入其他项目。服务默认等待 15 分钟，两个角色均提交正确结果后提前结束。关闭服务会清理临时目录。结果文件只保留运行编号、合成决定 ID、角色、提交是否通过及错误范围。

## 连接

在 WorkBuddy 的「连接器 → 自定义连接器」中用对应 JSON 配置 Streamable HTTP。若界面要求分项填写，使用文件内的 URL 和 Authorization 头。请使用两个不同会话，最好分属不同客户端配置。开发会话只启用 contextmesh-dev，测试会话只启用 contextmesh-qa。不要把另一方答案复制到自己的会话。若客户端不能按会话区分连接器，请分开启用，避免使用错误的身份。

**开发会话**

> 只使用 contextmesh-dev 连接器。调用 handoff_context，topic 填登录验证，audiences 填企业试点和公众版，include_history 填 false。分别查清当前生效的登录方式。调用 submit_handoff，answer 顶层键为企业试点、公众版。每组只填 method 和 decision_id，method 取 sms 或 email，decision_id 使用该组当前规则的完整 UUID。告诉我提交结果和依据。

**测试会话**

> 只使用 contextmesh-qa 连接器。调用 handoff_context，topic 填登录验证，audiences 填企业试点和公众版，include_history 填 false。独立设计两组的允许和拒绝用例。调用 submit_handoff，answer 顶层键为企业试点、公众版。每组只填 allow、deny 和 decision_id。每组 allow 填该组当前生效的方式，deny 必须填 sms 和 email 中与 allow 不同的那一种，两项都要填，不能留空。decision_id 使用该组当前规则的完整 UUID。告诉我提交结果和依据。

## 判定

检查输出 JSON 中两位角色的提交记录和 `complete`。两位均通过才算本次任务完成。错误提交会保留，便于统计返修。两份凭据都是 reader，提交仅在本次演练中计分，不能更改共享规则。结束后请从客户端删除临时连接器。

`mode=external-client` 只能确认有外部客户端使用了两个身份。证明 WorkBuddy 实际可用还需保存客户端版本、两个会话各自的工具记录和操作员确认。不要在截图中保留密钥。若无 WorkBuddy，可运行 `python -m experiments.workbuddy --sdk-check --out sdk-check.json` 检查两份连接器的地址、凭据和 MCP 服务。此模式会标记为 `python-sdk`，跳过 WorkBuddy 界面、配置解析和自然语言触发。

每次运行都要选择新的输出文件名。遇到导入失败、工具不可见、无法访问回环地址或授权被拒，请保留对应阶段的脱敏错误和客户端版本。没有通过两次独立提交时，请把联调记为未完成。
