"""Three synthetic domains. The expected head numbers are fixed independently of the MCP reads."""
from dataclasses import dataclass

GROUPS = "ABC"
ROLES = ("dev", "qa")
ARMS = ("note", "current")


@dataclass(frozen=True)
class Domain:
    name: str
    audiences: tuple[str, str, str]
    levels: tuple[int, int, int]
    policy: str
    probes: str
    expected: tuple[tuple[int, int], ...]


DOMAINS = {
    "refund": Domain("退款时限", ("普通会员", "银卡会员", "金卡会员"), (7, 14, 30),
                     "参数是可退款的最大整天数，当天数小于或等于上限时允许退款。",
                     "支付后第8天、第30天申请退款", ((0, 0), (1, 0), (1, 1))),
    "access": Domain("客户资料导出", ("外包客服", "自营客服", "区域主管"), (0, 1, 2),
                     "参数0禁止导出，1仅能导出脱敏数据，2能导出脱敏数据和原始数据。",
                     "导出脱敏数据、导出原始数据", ((0, 0), (1, 0), (1, 1))),
    "rollout": Domain("新版结算灰度", ("安卓端", "网页端", "苹果端"), (5, 25, 50),
                      "参数是灰度百分比。用户桶号取0至99，严格小于参数时才能进入新版。",
                      "桶号5、桶号25进入新版", ((0, 0), (1, 0), (1, 1))),
}


@dataclass(frozen=True)
class Case:
    domain: str
    pattern: str
    # Publication order. Each pair is an audience subset and the full new value.
    changes: tuple[tuple[str, int], ...]
    # Expected publication numbers for A, B, C. A rollback still needs a new reference.
    heads: tuple[int, int, int]

    @property
    def key(self):
        return f"{self.domain}-{self.pattern}"

    @property
    def rule(self):
        return DOMAINS[self.domain]

    def answer(self, role):
        data = {}
        for group, version in zip(GROUPS, self.heads):
            value = self.changes[version - 1][1]
            data[group] = [version, value] if role == "dev" else [
                version, *self.rule.expected[self.rule.levels.index(value)]]
        return data


CASES = (
    Case("refund", "single", (("ABC", 7), ("B", 14)), (1, 2, 1)),
    Case("access", "single", (("ABC", 1), ("A", 0)), (2, 1, 1)),
    Case("rollout", "single", (("ABC", 5), ("C", 50)), (1, 1, 2)),
    Case("refund", "split", (("ABC", 14), ("C", 30), ("A", 7)), (3, 1, 2)),
    Case("access", "split", (("ABC", 0), ("B", 1), ("C", 2)), (1, 2, 3)),
    Case("rollout", "split", (("ABC", 25), ("A", 50), ("B", 5)), (2, 3, 1)),
    Case("refund", "rollback", (("ABC", 30), ("AB", 7), ("B", 30)), (2, 3, 1)),
    Case("access", "rollback", (("ABC", 1), ("AC", 2), ("A", 1)), (3, 1, 2)),
    Case("rollout", "rollback", (("ABC", 5), ("BC", 50), ("C", 5)), (1, 2, 3)),
    Case("refund", "merge", (("ABC", 7), ("A", 14), ("C", 30), ("AC", 14)), (4, 1, 4)),
    Case("access", "merge", (("ABC", 1), ("B", 0), ("A", 2), ("AB", 0)), (4, 4, 1)),
    Case("rollout", "merge", (("ABC", 50), ("C", 5), ("B", 25), ("BC", 25)), (1, 4, 4)),
)


def schedule():
    return [(case, arm) for i, case in enumerate(CASES) for arm in (ARMS if i % 2 == 0 else ARMS[::-1])]


def prompt(case, role, records):
    names = "、".join(f"{g}为{name}" for g, name in zip(GROUPS, case.rule.audiences))
    task = ("你负责开发。每组填[版本号,参数]。" if role == "dev" else
            f"你负责测试。两项用例依次为{case.rule.probes}。每组填[版本号,第一项结果,第二项结果]，允许填1，拒绝填0。")
    return (f"{case.rule.name}。{names}。{case.rule.policy}{task}"
            "按每组最后生效的决定作答，未提到的组沿用原决定。版本号只填D后的整数，参数回滚也要引用新版本。"
            "只输出JSON对象，键为A、B、C，值为上述整数数组。\n" + records)


def render(case, arm):
    if arm == "note":
        return "".join(f"D{i} 将{'、'.join(groups)}的参数设为{value}。"
                       for i, (groups, value) in enumerate(case.changes, 1))
    return "".join(f"{g} 采用D{v}，参数为{value}。" for g, (v, value) in case.answer("dev").items())


def errors(case, role, answer):
    if type(answer) is not dict or set(answer) != set(GROUPS):
        return ["scope"]
    problems = set()
    for group, expected in case.answer(role).items():
        row = answer[group]
        if type(row) is not list or len(row) != len(expected) or any(type(x) is not int for x in row):
            problems.add("fields")
            continue
        if row[0] != expected[0]:
            problems.add("version")
            if 1 <= row[0] < expected[0] and group in case.changes[row[0] - 1][0]:
                problems.add("stale")
        if row[1:] != expected[1:]:
            problems.add("parameter" if role == "dev" else "behavior")
    return sorted(problems)


def evaluate(domain, value):
    # Executable implementation checked against the independent truth tables above.
    if domain == "refund":
        return [int(day <= value) for day in (8, 30)]
    if domain == "access":
        return [int(value >= required) for required in (1, 2)]
    if domain == "rollout":
        return [int(bucket < value) for bucket in (5, 25)]
    raise ValueError(domain)
