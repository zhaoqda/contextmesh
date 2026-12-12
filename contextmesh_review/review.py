"""Conservative literal checks. Free-form interpretation stays with the reviewer."""
import re
from collections import Counter
from datetime import datetime, timezone

from .retrieval import rank

COLUMNS = ("用例", "适用对象", "验收动作")
LABELS = {"review": "需复核", "aligned": "短语一致", "unknown": "待确认"}
UNSPECIFIED = {"", "未标明", "未指定", "待定", "未知", "-", "—", "?"}
NEGATIVE = re.compile(r"不|未能|拒绝|禁止|无法|失败|无效|禁用|拦截|未通过|未成功|不得")
UNCERTAIN = re.compile(r"除非|或者|[或若?？]|可能|例外|仅限|取消|尚未|不必|无需|并非|不需要|不拒绝|未禁止|允许.*同时")


def parse_checklist(text):
    rows = []
    header = None
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        marker = line[:3]
        if marker in ("~~~", "```"):
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence or "|" not in line:
            header = None
            continue
        cells = [value.strip().replace(r"\|", "|") for value in
                 re.split(r"(?<!\\)\|", line.removeprefix("|").removesuffix("|"))]
        if set(COLUMNS).issubset(cells):
            if any(cells.count(key) != 1 for key in COLUMNS):
                raise ValueError(f"第 {number} 行存在重复列名。")
            header = cells
            continue
        if not header or all(re.fullmatch(r":?-+:?", value) for value in cells):
            continue
        if len(cells) != len(header):
            raise ValueError(f"第 {number} 行列数不一致，请检查表格或转义竖线。")
        data = dict(zip(header, cells))
        rows.append({"item_id": data["用例"] or f"L{number}", "line": number,
                     "audience": data["适用对象"], "action": data["验收动作"]})
    if not rows:
        raise ValueError("找不到包含“用例、适用对象、验收动作”的 Markdown 表格数据。")
    return rows


def term(record):
    # Existing brief decisions can participate before a team starts specifying phrases.
    if record["phrase"]:
        return record["phrase"]
    text = record["decision"].strip("。 ")
    short = re.sub(r"^(?:使用|改用|采用)", "", text)
    if re.fullmatch(r"[\w -]{2,30}", short) and not NEGATIVE.search(short):
        return short
    return ""


def inspect_rule(action, rule):
    current = term(rule)
    previous = [(term(p), p) for p in rule["previous"] if not p["withdrawn"]]
    old = {word: p for word, p in reversed(previous) if word and word != current and word in action}
    has_current = bool(current and current in action)
    if not old and not has_current:
        return None
    evidence = {"current": {k: v for k, v in rule.items() if k != "previous"},
                "previous": [p | {"phrase": word} for word, p in old.items()], "phrase": current}
    if (not current or UNCERTAIN.search(action) or len(old) > 1 or
            NEGATIVE.search(rule["decision"]) or any(NEGATIVE.search(p["decision"]) for p in old.values())):
        return evidence, "unknown", "原文有多种解释，请对照决定确认。", ""
    clauses = [s for s in re.split(r"[。；;！!\n]", action) if s]
    now = [s for s in clauses if current in s]
    positive = bool(now) and all(not NEGATIVE.search(s) for s in now)
    if not old:
        if positive:
            return evidence, "aligned", "原文包含当前规则的关键短语。", ""
        return evidence, "unknown", "当前短语出现在否定语句中，请确认测试目的。", ""
    prior = next(iter(old))
    before = [s for s in clauses if prior in s]
    if prior in current or current in prior or any(current in s for s in before):
        return evidence, "unknown", "新旧表述重叠，需结合原句判断。", ""
    if all(NEGATIVE.search(s) for s in before) and positive:
        return evidence, "aligned", "新方式用于正向验证，旧方式用于反向验证。", ""
    if has_current or any(NEGATIVE.search(s) for s in before):
        return evidence, "unknown", "旧表述可能用于反向测试，请核对预期结果。", ""
    return evidence, "review", "原文沿用了被替代的表述。", action.replace(prior, current)


def review(rows, snapshot, filename, model=None):
    findings = []
    for row in rows:
        group = snapshot["audiences"].get(row["audience"])
        rules = [r for r in snapshot["rules"] if r["audience"] == group]
        matches = [match for r in rules if (match := inspect_rule(row["action"], r))]
        status, suggestion = "unknown", ""
        if not group:
            reason = "请确认这条用例适用于哪一组用户。"
        elif not rules:
            reason = "该人群在所选范围内没有生效决定，请确认名称或补充依据。"
        elif not matches:
            reason = "没有匹配的关键短语，请人工核对相关决定。"
            for hit in rank(row["action"], rules, model, limit=3):
                rule = hit.pop("record")
                evidence = {"current": {k: v for k, v in rule.items() if k != "previous"},
                            "previous": [], "phrase": "", "retrieval": hit}
                matches.append((evidence, "unknown", "", ""))
            if matches:
                reason = "找到了可能相关的决定。请核对含义和适用条件，暂不建议替换。"

        elif len(matches) > 1:
            reason = "原文命中多个主题，请确认适用的决定。"
        else:
            _, status, reason, suggestion = matches[0]
        findings.append({**row, "canonical": group, "status": status, "reason": reason,
                         "suggestion": suggestion, "evidence": [hit[0] for hit in matches]})
    counts = Counter(item["status"] for item in findings)
    return {"retrieval": "BGE + 关键词" if model else "关键词",
            "file": filename, "project": snapshot["project"], "member": snapshot["member"],
            "created": datetime.now(timezone.utc).isoformat(), "cursor": snapshot.get("cursor"), "items": findings,
            "counts": {key: counts[key] for key in LABELS}}
