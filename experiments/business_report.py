"""Create a self-contained, script-free Chinese comparison from regraded trial logs."""
import argparse
import json
from html import escape
from pathlib import Path

from .business_cases import ARMS, CASES, GROUPS, ROLES, render
from .business_fields import grade
from .business_score import score

TITLES = {"note": "普通变更说明", "current": "现行规则"}
PATTERNS = {"single": "局部变更", "split": "先后分叉", "rollback": "部分回滚", "merge": "重新统一"}
LABELS = {"scope": "适用范围不符", "fields": "字段不完整或类型错误", "behavior": "测试预期有误",
          "version": "版本不符", "stale": "引用旧版", "parameter": "参数有误"}
PAGE = """<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>ContextMesh · 交接实验</title><style>
:root{color-scheme:light dark;--bg:#fff;--fg:#242422;--muted:#696965;--border:#e4e4e1;
--soft:#f6f6f4;--green:#13724a;--bad:#ae4928}
@media(prefers-color-scheme:dark){:root{--bg:#202020;--fg:#eee;--muted:#b1b1aa;--border:#414141;
--soft:#292929;--green:#73d6ae;--bad:#ffab83}}
*{box-sizing:border-box}
body{margin:0 auto;padding:40px 24px 80px;max-width:1020px;color:var(--fg);background:var(--bg);
font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
nav,footer,.hint,small{color:var(--muted)}nav{display:flex;gap:22px;flex-wrap:wrap}a{color:inherit}
h1,h2,h3,b,strong{font-weight:600}h1{margin:32px 0 6px;font-size:26px}h2{margin:36px 0 8px;font-size:18px}
h3,p{margin:6px 0}h3{font-size:14px}.hint{max-width:54em}section{scroll-margin-block:18px}
table{border-collapse:collapse;width:100%}th,td{text-align:right;padding:9px 8px;border-bottom:1px solid var(--border)}
th{font-weight:400;color:var(--muted)}th:first-child,td:first-child{text-align:left;padding-left:0}
.over{overflow:auto}table{white-space:nowrap}.ok{color:var(--green)}.bad{color:var(--bad)}
summary,.labels{display:grid;grid-template-columns:1.4fr 1fr 1fr;align-items:center;padding:11px 4px;gap:8px}
summary{cursor:pointer;list-style:none}summary::-webkit-details-marker{display:none}
summary:hover{background:var(--soft)}summary b:before{content:"＋";margin-right:8px;color:var(--muted)}
details[open] summary b:before{content:"−"}details{border-top:1px solid var(--border)}
.labels{margin-top:16px;color:var(--muted);font-size:13px}
.pane{padding:12px 18px 18px;background:var(--soft);border-radius:10px;margin-bottom:10px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.grid>div{min-width:0}
code{font:13px/1.5 ui-monospace,Consolas,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.cases{margin:12px 0;display:block}.answer{margin:8px 0;padding:10px 12px;border:1px solid var(--border);
border-radius:8px;background:var(--bg)}.answer code{display:block;margin-top:4px}
footer{border-top:1px solid var(--border);margin-top:34px;padding-top:16px}
@media(max-width:660px){body{padding:22px 14px;font-size:13px}h1{font-size:22px}.grid{grid-template-columns:1fr}
summary,.labels{grid-template-columns:1.2fr 1fr 1fr}summary b:before{margin-right:3px}.pane{padding:10px}
nav{gap:12px}th,td{padding:7px 5px}.labels{font-size:12px}}
@media print{details{break-inside:avoid}}
</style><body>"""


def compact(obj):
    return escape(json.dumps(obj, ensure_ascii=False, separators=(", ", ":")))


def status(entry):
    calls = [x["calls"] for x in entry["roles"].values()]
    if any("error" in seq[-1] for seq in calls):
        return '<span class="bad">未计分</span>'
    if not entry["writes"]:
        return '<span class="bad">未通过</span>'
    if any(len(seq) == 2 for seq in calls):
        return "<span>返修后通过</span>"
    return '<span class="ok">首次通过</span>'


def detail(case, arm, row):
    parts = [f"<div><h3>{TITLES[arm]}</h3><p>{escape(render(case, arm))}</p>"]
    for role, title in zip(ROLES, ("开发", "测试")):
        for i, reply in enumerate(row["roles"][role]["calls"]):
            failures = reply.get("failures", [])
            label = "、".join(LABELS[e] for e in failures) or ("未计分" if "error" in reply else "正确")
            raw = reply.get("raw", "")
            try:
                text = compact(json.loads(raw))
            except ValueError:
                text = escape(raw or reply.get("error", ""))
            if "derived" in reply:
                text = f"模型依据　{text}<br>策略预期　{compact(reply['derived'])}"
            css = "ok" if label == "正确" else "bad"
            step = "返修" if i else "首答"
            parts.append(f'<div class="answer">{title}{step}　<span class="{css}">{label}</span>'
                         f'<code>{text}</code></div>')
    return "".join(parts) + "</div>"


def section(path, index):
    report = score(path)
    title = escape(report["params"].get("model", "脚本校验"))
    qa_hint = "测试填写 [版本号, 结果一, 结果二]"
    if report.get("qa_policy"):
        title += " · 模型提取与测试策略"
        qa_hint = "测试模型独立提取版本和参数，测试策略生成 [版本号, 结果一, 结果二]"
    entries = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    records = {(r["case"], r["arm"]): r for r in entries}
    parts = [f'<section id="model{index}"><h2>{title}</h2><div class="over"><table><thead><tr>'
             '<th>输入</th><th>开发首答</th><th>测试首答</th><th>首次通过</th><th>最终通过</th><th>角色返修</th><th>引用旧版</th>'
             '<th>中位耗时</th></tr></thead><tbody>']
    for arm in ARMS:
        a = report["arms"][arm]
        time = "—" if a["median_model_seconds"] is None else str(a["median_model_seconds"]) + " 秒"
        parts.append(f'<tr><td>{TITLES[arm]}</td><td>{a["roles_first"]["dev"]}/{a["scored"]}</td>'
                     f'<td>{a["roles_first"]["qa"]}/{a["scored"]}</td><td>{a["first"]}/{a["scored"]}</td>'
                     f'<td>{a["final"]}/{a["scored"]}</td><td>{a["reworks"]}</td><td>{a["stale"]}</td>'
                     f'<td>{time}</td></tr>')
    pair = {k: len(v) for k, v in report["pairs"]["first"].items()}
    parts.append(f'</tbody></table></div><p class="hint">首轮只在现行规则组通过 {pair["current_only"]} 项，'
                 f'只在普通说明组通过 {pair["note_only"]} 项。两组都通过 {pair["both"]} 项，'
                 f'都未通过 {pair["neither"]} 项。未完成的对照有 {pair["incomplete"]} 项。</p>'
                 '<div class="labels"><span>展开查看回答</span><span>普通变更说明</span><span>现行规则</span></div>')
    for case in CASES:
        rows = [records[case.key, a] for a in ARMS]
        names = "　".join(f"{k} {v}" for k, v in zip(GROUPS, case.rule.audiences))
        parts.extend([f"<details><summary><b>{case.rule.name} · {PATTERNS[case.pattern]}</b>",
                      *(status(row) for row in rows), '</summary><div class="pane">',
                      f"<strong>{names}</strong><p>{case.rule.policy}测试依次判断{case.rule.probes}。</p>",
                      f'<p class="hint">开发填写 [版本号, 参数]，{qa_hint}。1 表示允许，0 表示拒绝。</p>',
                      f'<code class="cases">开发标准答案　{compact(case.answer("dev"))}<br>'
                      f'测试标准答案　{compact(case.answer("qa"))}</code><div class="grid">',
                      *(detail(case, a, row) for a, row in zip(ARMS, rows)), "</div></div></details>"])
    return f'<a href="#model{index}">{title}</a>', "".join(parts) + "</section>"


def diagnostic(source, fields):
    result = grade(source, fields)
    title = escape(score(source)["params"]["model"])
    html = [f'<section id="fields"><h2>测试字段复测 · {title}</h2>',
            '<p class="hint">沿用每个业务的单组变更与回滚任务。用具名整数字段代替数组，并约束对象结构。'
            '每个角色只答一次。此处只核对测试答案，不计入上方交付结果。</p>',
            '<div class="over"><table><thead><tr><th>输入</th><th>原首答正确</th><th>复测正确</th>'
            '<th>原结构错误</th><th>复测结构错误</th></tr></thead><tbody>']
    for arm in ARMS:
        data = result[arm]
        original, revised = data["before"], data["after"]
        html.append(f'<tr><td>{TITLES[arm]}</td><td>{original["correct"]}/{data["scored"]}</td>'
                    f'<td>{revised["correct"]}/{data["scored"]}</td><td>{original["bad_shape"]}</td>'
                    f'<td>{revised["bad_shape"]}</td></tr>')
    return "".join(html) + "</tbody></table></div></section>"


def build(paths, fields=None):
    links, sections = zip(*(section(path, i) for i, path in enumerate(paths)))
    extra = diagnostic(paths[0], fields) if fields else ""
    return (PAGE + "<nav><strong>ContextMesh</strong>" + "".join(links) + "</nav>"
            "<h1>换一种交接方式，AI 能少返工吗？</h1>"
            '<p class="hint">12 个合成任务各跑两次。普通说明列出全部变更，现行规则给出每个人群现在执行的决定。'
            "只有开发和测试都答对，且写入前后的六项检查均通过，才计一次成功。</p>" + "".join(sections) + extra
            + "<footer>每个角色最多返修一次。旧版按首答中引用本组已被替换版本的任务计数。"
            "耗时只计算每项任务的推理请求，含返修。未完成任务单列。"
            "这些数据描述本地实验，不能直接换算为团队节省的时间。</footer></body></html>")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--fields", type=Path, help="Optional diagnostic log matching the first model.")
    args = parser.parse_args()
    html = build(args.files, args.fields)
    with args.out.open("x", encoding="utf-8") as out:
        out.write(html)
