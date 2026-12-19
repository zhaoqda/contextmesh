"""QA extracts decision references independently. Domain policies derive the case assertions."""
from .business_cases import DOMAINS, GROUPS


def policy_prompt(domain, records):
    rule = DOMAINS[domain]
    names = "、".join(f"{g}为{name}" for g, name in zip(GROUPS, rule.audiences))
    return (f"你负责核对{rule.name}的测试依据。{names}。"
            "提取每组最后生效的版本和参数。只更新指明的人群，回滚也引用新版本。"
            "只输出JSON对象，键为A、B、C。每组version填D后的整数，value填该组的参数原值。\n" + records)


def policy_format():
    """Enforce structure only. Neither heads nor valid parameter values enter this schema."""
    def obj(fields):
        return {"type": "object", "required": list(fields), "properties": fields, "additionalProperties": False}

    group = obj({"version": {"type": "integer"}, "value": {"type": "integer"}})
    return {"type": "json_schema", "json_schema": {
        "name": "decision_evidence", "strict": True, "schema": obj(dict.fromkeys(GROUPS, group))}}


def assertions(domain, value):
    """An independent test specification. Never inspect the developer's output or the scoring table."""
    if type(value) is not int or value not in DOMAINS[domain].levels:
        raise ValueError("unknown policy value")
    if domain == "refund":
        eligible_days = range(0, value + 1)
        return [int(day in eligible_days) for day in (8, 30)]
    if domain == "access":
        permitted = {0: (), 1: ("masked",), 2: ("masked", "raw")}[value]
        return [int(operation in permitted) for operation in ("masked", "raw")]
    if domain == "rollout":
        enrolled = range(value)
        return [int(bucket in enrolled) for bucket in (5, 25)]
    raise ValueError("unsupported domain")


def derive(domain, evidence):
    """Never infer a missing value or silently correct a bad decision reference."""
    if type(evidence) is not dict or set(evidence) != set(GROUPS):
        return None
    answer = {}
    for group, row in evidence.items():
        if (type(row) is not dict or set(row) != {"version", "value"} or type(row["version"]) is not int
                or type(row["value"]) is not int or row["value"] not in DOMAINS[domain].levels):
            answer[group] = None
        else:
            answer[group] = [row["version"], *assertions(domain, row["value"])]
    return answer
