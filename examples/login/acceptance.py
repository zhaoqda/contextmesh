"""Run the independent QA cases against a staged or committed login configuration."""
import json
import sqlite3
import sys
import unittest
from contextlib import closing
from pathlib import Path

from login import allows


def case(group, rule, field):
    expected = field == "allow"

    def check(self):
        self.assertEqual(allows(config, group, rule[field]), expected)

    name = f'test_{group}_{field}_{rule[field]}_{rule["version"]}_{rule["decision_id"]}'
    return name, check


class Login(unittest.TestCase):
    pass


if __name__ == "__main__":
    source, tests = map(Path, sys.argv[1:])
    if source.suffix == ".sqlite3":
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            payload, = db.execute("SELECT payload FROM login_releases WHERE project='Login' ORDER BY seq DESC LIMIT 1").fetchone()
        config = json.loads(payload)["dev"]
    else:
        config = json.loads(source.read_text(encoding="utf-8"))
    cases = json.loads(tests.read_text(encoding="utf-8"))
    for group in ("企业试点", "公众版"):
        for field in ("allow", "deny"):
            setattr(Login, *case(group, cases[group], field))
    unittest.main(argv=[sys.argv[0]], verbosity=2)
