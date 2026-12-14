"""TASKS.md en el cockpit: parsear, ordenar por antigüedad y marcar sin reescribir."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from homeoffice import tasks_md

SAMPLE = """# TASKS — Shared Task List

Status markers: `[ ]` open · `[x]` done.

## 2026-12-13 — workstation.local (pi) — trabajo de hoy
- [x] ya hecho
- [ ] **RADAR BTEB VACÍO** — proponer fuentes `project: bteb`
  - [ ] subítem con sangría

## 2026-09-30 — workstation.local (pi)
- [ ] Cap worker memory: `memory_limit = -1`
- [~] reclamación vieja que ya no significa nada
"""


class TestTasksMd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "TASKS.md").write_text(SAMPLE, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_sections_and_items(self) -> None:
        page = tasks_md.load(self.root, today=date(2026, 12, 13))
        self.assertEqual(len(page["sections"]), 2)
        open_items = [i for i in page["items"] if not i["done"]]
        self.assertEqual(len(open_items), 4)   # RADAR + subítem + los dos del 30-09
        self.assertTrue(any("Cap worker memory" in i["text"] for i in open_items))

    def test_oldest_first(self) -> None:
        page = tasks_md.load(self.root, today=date(2026, 12, 13))
        rows = tasks_md.ordered(page)
        self.assertEqual(rows[0]["section_age"], 74)  # 2026-09-30 primero
        self.assertTrue(rows[0]["text"].startswith("Cap worker memory"))

    def test_stale_filter_and_query(self) -> None:
        page = tasks_md.load(self.root, today=date(2026, 12, 13))
        self.assertEqual(len(tasks_md.ordered(page, stale_only=True)), 2)  # solo el 30-09
        self.assertEqual(len(tasks_md.ordered(page, query="BTEB")), 1)
        self.assertEqual(page["stale"], 2)

    def test_legacy_claim_is_still_listed(self) -> None:
        page = tasks_md.load(self.root, today=date(2026, 12, 13))
        claims = [i for i in page["items"] if i.get("legacy_claim")]
        self.assertEqual(len(claims), 1)
        self.assertFalse(claims[0]["done"])

    def test_complete_flips_one_char_and_keeps_text(self) -> None:
        page = tasks_md.load(self.root)
        target = next(i for i in page["items"] if i["text"].startswith("**RADAR"))
        res = tasks_md.complete(self.root, target["line"], stamp="2026-12-13")
        self.assertTrue(res["ok"])
        after = (self.root / "TASKS.md").read_text(encoding="utf-8")
        self.assertIn("- [x] **RADAR BTEB VACÍO** — proponer fuentes `project: bteb` (ho tui, 2026-12-13)", after)
        # el resto del fichero no se toca
        self.assertIn("Cap worker memory: `memory_limit = -1`", after)
        self.assertIn("- [~] reclamación vieja", after)

    def test_complete_refuses_done_or_foreign_lines(self) -> None:
        self.assertFalse(tasks_md.complete(self.root, 4)["ok"])   # ya está [x]
        self.assertFalse(tasks_md.complete(self.root, 1)["ok"])   # título, no ítem
        self.assertFalse(tasks_md.complete(self.root, 999)["ok"])  # fuera de rango

    # --- anotar (pedido de Alex: comentar directamente en las tareas) ------
    def test_annotate_appends_under_the_item_and_keeps_its_text(self) -> None:
        page = tasks_md.load(self.root, today=date(2026, 12, 13))
        target = next(i for i in page["items"] if i["text"].startswith("Cap worker"))
        res = tasks_md.annotate(
            self.root, target["line"], "medido: ya no pasa",
            author="homeoffice@workstation", stamp="2026-12-14",
        )
        self.assertTrue(res["ok"])
        text = (self.root / "TASKS.md").read_text(encoding="utf-8")
        self.assertIn(
            "- [ ] Cap worker memory: `memory_limit = -1`\n"
            "  - medido: ya no pasa (homeoffice@workstation, 2026-12-14)\n",
            text,
        )
        # nada más cambia: el ítem no se reescribe ni se reordena
        self.assertIn("- [~] reclamación vieja", text)
        self.assertNotIn("(ho tui", text)

    def test_annotations_are_read_back_and_stack_in_order(self) -> None:
        page = tasks_md.load(self.root)
        target = next(i for i in page["items"] if i["text"].startswith("Cap worker"))
        tasks_md.annotate(self.root, target["line"], "primera", author="a", stamp="2026-12-14")
        tasks_md.annotate(self.root, target["line"], "segunda", author="b", stamp="2026-12-15")
        reread = tasks_md.load(self.root)
        item = next(i for i in reread["items"] if i["text"].startswith("Cap worker"))
        self.assertEqual(
            item["annotations"],
            ["primera (a, 2026-12-14)", "segunda (b, 2026-12-15)"],
        )
        # una anotación no crea un ítem nuevo ni altera los contadores
        self.assertEqual(len(reread["items"]), len(page["items"]))

    def test_annotate_refuses_a_line_that_is_not_an_item(self) -> None:
        self.assertFalse(tasks_md.annotate(self.root, 1, "x")["ok"])
        self.assertFalse(tasks_md.annotate(self.root, 999, "x")["ok"])

    def test_missing_file_is_not_an_exception(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            page = tasks_md.load(empty)
            self.assertEqual(page["items"], [])
            self.assertIn("sin TASKS.md", page["error"])


if __name__ == "__main__":
    unittest.main()
