"""Offline checks for the Markdown incident journal."""
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
JOURNAL = ROOT / "docs" / "incidents"
REPORTS = (
    "2026-09-12-managed-core-protected-acl-windows_ru.md",
    "2026-11-22-bootstrap-core-help-installed-local-core_ru.md",
)
FIELDS = ("Статус", "Наблюдение", "Причина", "Безопасная проверка",
          "Результат", "Выпуск и узел", "Профилактика", "Источник")
SOURCE = (r"\[[^]\n]+\]\((?:https://github\.com/[\w.-]+/[\w.-]+/"
          r"(?:(?:issues|pull)/[1-9]\d*(?:#[\w-]+)?|blob/[\w./-]+)"
          r"|[\w.-]+\.md)\)")


def check_journal(text):
    without_year_headings = re.sub(r"(?m)^## [0-9]{4}\n", "", text)
    intro, *cards = without_year_headings.split("\n### ")
    if not cards or "](TEMPLATE.md)" not in intro:
        raise ValueError("missing journal or template link")
    seen = set()
    for card in cards:
        title, *lines = card.strip().splitlines()
        key = " ".join(title.casefold().split())
        if key in seen or not re.fullmatch(r".+ — .+", key):
            raise ValueError(f"duplicate or invalid title: {title}")
        seen.add(key)
        fields = [line for line in lines if line.strip()]
        if len(fields) != len(FIELDS):
            raise ValueError(f"field count: {title}")
        values = {}
        for label, line in zip(FIELDS, fields):
            prefix = f"- **{label}** — "
            if not line.startswith(prefix) or not line[len(prefix):].strip():
                raise ValueError(f"{title}: {label}")
            values[label] = line[len(prefix):].strip()
        if values["Статус"] not in {"Ревью", "Сообщение", "Наблюдение"}:
            raise ValueError(f"status: {title}")
        for link in values["Источник"].split(", "):
            if not re.fullmatch(SOURCE, link):
                raise ValueError(f"source: {title}")
    for report in REPORTS:
        if text.count(f"]({report})") != 1:
            raise ValueError(f"report: {report}")
    for target in re.findall(r"\]\(([^)]+)\)", text):
        if not target.startswith("https://github.com/") and (
            not re.fullmatch(r"[\w.-]+\.md", target) or not (JOURNAL / target).is_file()
        ):
            raise ValueError(f"missing local file: {target}")


class IncidentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (JOURNAL / "README.md").read_text(encoding="utf-8")

    def test_journal(self):
        check_journal(self.text)
        self.assertIn("](docs/incidents/README.md)", (ROOT / "README.md").read_text(encoding="utf-8"))

    def test_template(self):
        template = (JOURNAL / "TEMPLATE.md").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^- \*\*(.+?)\*\* — .+", template, re.M), list(FIELDS))

    def test_reject_broken_entries(self):
        last = self.text.rsplit("\n### ", 1)[1]
        for broken in (
            self.text + "\n### " + last,
            self.text.replace("**Причина**", "**Пропуск**", 1),
            self.text.replace("**Статус** — ", "**Статус** — ? ", 1),
            re.sub(r"\*\*Источник\*\* — .*", "**Источник** — ?", self.text, count=1),
            self.text.replace(REPORTS[0], "missing.md"),
            self.text + "\n### example — incomplete\n",
        ):
            with self.assertRaises(ValueError):
                check_journal(broken)
