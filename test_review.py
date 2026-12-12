import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import clean


class Privacy(unittest.TestCase):
    def test_balances_and_holdings_are_hidden(self):
        for text in [
            "Bank balance: 42",
            "На счёте 42",
            "Остаток на карте: 42",
            "Holds 0.25 BTC",
            "USDT: 42",
            "Savings: 42 EUR",
            "42 рублей",
            "В криптокошельке 42",
            "My crypto holdings are private",
            "Баланс: 42",
            "My bank account number is 42",
        ]:
            with self.subTest(text=text):
                self.assertEqual(clean.mask(text), ("[hidden]", ["financial"]))

    def test_technical_references_are_not_finances(self):
        for text in [
            "Load balancing on 2 nodes",
            "Account settings",
            "BTC price chart",
            "Route packets via eth0",
            "Балансировка нагрузки на 3 узла",
            "Счётчик запросов: 42",
            "Баланс игры",
            "Долгосрочный проект",
            "Save 42 files",
        ]:
            self.assertEqual(clean.mask(text), (text, []))


class Review(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        folder = Path(tmp.name) / ".honcho"
        folder.mkdir()
        (folder / "config.json").write_text(
            json.dumps(
                {
                    "baseUrl": "http://127.0.0.1:1",
                    "peerName": "u",
                    "hosts": {"dsh": {"workspace": "w"}},
                }
            )
        )
        self.rows = {}
        for i, text in enumerate(
            [
                "Prefers dark mode for desktop windows",
                "Bank balance: 42",
                "Prefers dark mode for desktop windows",
                "Prefers light mode for desktop windows",
                "Prefers dark mode for desktop windows",
                "Private fixture",
                "Prefers dark mode for desktop windows",
            ],
            1,
        ):
            self.rows[str(i)] = {
                "content": text,
                "id": str(i),
                "session_id": "other" if i == 5 else "s",
                "observer_id": "o",
                "level": 1,
                "created_at": str(i),
            }
        old = os.umask(0o077)
        self.addCleanup(os.umask, old)
        with patch.object(clean, "HOME", folder):
            api = clean.Honcho()
            api.pages = 1
            api.rows = lambda: self.rows
            self.token = clean.review(api, SimpleNamespace(command="snapshot"))[
                "snapshot"
            ]

    def cli(self, *args, ok=True):
        result = subprocess.run(
            [sys.executable, "-I", "clean.py", *args],
            check=False,
            env=dict(os.environ, HOME=self.home),
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        if ok:
            return json.loads(result.stdout)

    def test_keyed_decisions_require_exact_coverage_and_auto_protect_flags(self):
        batch = self.cli("resume", "--compact")
        self.assertEqual(batch["auto_sensitive"], [2])
        self.assertEqual([i["ref"] for i in batch["items"]], [1, 3, 4, 5, 6, 7])
        self.assertEqual(batch["items"][1]["duplicate_ref"], 1)
        self.assertNotIn("42", str(batch["items"]))
        self.assertNotIn("reasons", batch)
        key = batch["batch"]
        decisions = [
            "3:duplicate",
            "1:preference",
            "4:conflict",
            "5:independent",
            "6:sensitive",
            "7:duplicate",
        ]
        for bad in [
            decisions[:-1],
            decisions + ["2:fact"],
            decisions + ["1:fact"],
            decisions[:-1] + ["7:unknown"],
            decisions[:-1] + ["9:fact"],
        ]:
            self.cli("decide", key, *bad, ok=False)
        self.assertEqual(self.cli("progress")["reviewed"], 0)
        self.cli("decide", key, *decisions)
        self.cli("decide", key, *decisions, ok=False)
        self.assertEqual(
            self.cli("progress")["reasons"],
            {
                "preference": 1,
                "duplicate": 2,
                "conflict": 1,
                "independent": 1,
                "sensitive": 2,
            },
        )
        for cmd in [("report",), ("audit",), ("related", "1")]:
            self.assertNotIn("Private fixture", str(self.cli(*cmd)))

    def test_bounded_recheck_leaves_no_unrequested_queue(self):
        self.cli(
            "decide",
            self.cli("resume")["batch"],
            *[f"{n}:uncertain" for n in (1, 3, 4, 5, 6, 7)],
        )
        for limit in ("0", "-1"):
            self.cli("recheck", "R", "--limit", limit, ok=False)
        self.assertEqual(self.cli("recheck", "R", "--limit", "2")["pending"], 2)
        b = self.cli("resume", "--compact")
        self.assertEqual(len(b["items"]), 2)
        self.assertEqual(b, self.cli("resume", "--compact"))
        self.cli("decide", b["batch"], *[f"{item['ref']}:fact" for item in b["items"]])
        status = self.cli("progress")
        self.assertEqual(
            (status["pending"], status["review"], status["keep"]), (0, 4, 2)
        )

    def test_related_distinguishes_exact_near_and_independent(self):
        result = self.cli("related", "1")
        matches = {i["ref"]: i["match"] for i in result["matches"]}
        self.assertEqual(
            matches, {3: "exact", 4: "similar", 5: "independent", 7: "exact"}
        )
        self.assertNotIn("Bank balance", str(result))
        self.assertEqual(self.cli("progress")["reviewed"], 0)

    def test_single_reopen_preserves_other_labels_and_hides_manual_sensitive(self):
        self.cli(
            "save",
            self.cli("resume")["batch"],
            "KSKRRSK",
            "fact sensitive fact conflict independent sensitive fact",
        )
        self.cli("reopen", "wrong", "6", ok=False)
        self.cli("reopen", self.token, "99", ok=False)
        self.assertEqual(self.cli("reopen", self.token, "6")["pending"], 1)
        self.cli("reopen", self.token, "1", ok=False)
        b = self.cli("resume", "--compact")
        self.assertEqual(b["items"][0]["ref"], 6)
        self.assertNotIn("Private fixture", str(b))
        self.cli("decide", b["batch"], "6:transient", ok=False)
        self.cli("decide", b["batch"], "6:uncertain")
        self.assertEqual(
            self.cli("progress")["reasons"],
            {
                "fact": 3,
                "sensitive": 1,
                "conflict": 1,
                "independent": 1,
                "uncertain": 1,
            },
        )
        self.cli("reopen", self.token, "2")
        b = self.cli("resume", "--compact")
        self.assertEqual(b["items"], [])
        self.cli("decide", b["batch"])
        self.assertEqual(self.cli("progress")["pending"], 0)
