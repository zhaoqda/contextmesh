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
        return evidence, "unknown", "仅凭这句话还无法判断该怎么改。请核对规则的适用条件。", ""
    clauses = [s for s in re.split(r"[。；;！!\n]", action) if s]
    now = [s for s in clauses if current in s]
    positive = bool(now) and all(not NEGATIVE.search(s) for s in now)
    if not old:
        if positive:
            return evidence, "aligned", f"清单和现行规则都用了“{current}”。", ""
        return evidence, "unknown", f"“{current}”出现在否定句里。这条用例要验证失败的情况吗？", ""
    prior = next(iter(old))
    before = [s for s in clauses if prior in s]
    if prior in current or current in prior or any(current in s for s in before):
        return evidence, "unknown", "新旧说法有重叠。请确认这条用例要验证哪一种。", ""
    if all(NEGATIVE.search(s) for s in before) and positive:
        return evidence, "aligned", f"“{current}”用于正向测试，“{prior}”用于反向测试。", ""
    if has_current or any(NEGATIVE.search(s) for s in before):
        return evidence, "unknown", f"这里提到“{prior}”，是为了测试失败的情况吗？", ""
    reason = f"{rule['audience']}已改用“{current}”，清单里还是“{prior}”。"
    return evidence, "review", reason, action.replace(prior, current)


def review(rows, snapshot, filename, model=None):
    findings = []
    for row in rows:
        group = snapshot["audiences"].get(row["audience"])
        rules = [r for r in snapshot["rules"] if r["audience"] == group]
        matches = [match for r in rules if (match := inspect_rule(row["action"], r))]
        status, suggestion = "unknown", ""
        if not group:
            reason = "请先补上适用对象，才能查到对应的规则。"
        elif not rules:
            reason = f"没查到适用于“{group}”的现行规则。请核对人群名称和查询范围。"
        elif not matches:
            reason = "没找到匹配的规则。请核对清单里的用词。"
            for hit in rank(row["action"], rules, model, limit=3):
                rule = hit.pop("record")
                evidence = {"current": {k: v for k, v in rule.items() if k != "previous"},
                            "previous": [], "phrase": "", "retrieval": hit}
                matches.append((evidence, "unknown", "", ""))
            if matches:
                reason = "找到了相似的说法。请核对相关规则是否适用于这条用例。"

        elif len(matches) > 1:
            reason = "这段话涉及多条规则。请先确认该按哪条核对。"
        else:
            _, status, reason, suggestion = matches[0]
        findings.append({**row, "canonical": group, "status": status, "reason": reason,
                         "suggestion": suggestion, "evidence": [hit[0] for hit in matches]})
    counts = Counter(item["status"] for item in findings)
    return {"retrieval": "BGE + 关键词" if model else "关键词",
            "file": filename, "project": snapshot["project"], "member": snapshot["member"],
            "created": datetime.now(timezone.utc).isoformat(), "cursor": snapshot.get("cursor"), "items": findings,
            "counts": {key: counts[key] for key in LABELS}}
