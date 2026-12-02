"""Tests hors ligne de factory.py : cd factory && python3 -m unittest test_factory"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import factory  # noqa: E402

NOW = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

# Même forme que la réponse du connecteur Linear (list_issues).
PAGE = {"issues": [
    {"id": "INF-1", "title": "Vieux ticket en triage", "status": "Triage", "labels": [],
     "project": "Factory V2", "createdAt": "2026-11-20T08:00:00Z", "updatedAt": "2026-11-20T08:00:00Z"},
    {"id": "INF-2", "title": "Triage laissé jusqu'au 10/12", "status": "Triage", "labels": ["growth"],
     "createdAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-01T08:00:00Z", "dueDate": "2026-12-10"},
    {"id": "INF-3", "title": "Prêt sans voie", "status": "Todo", "labels": [],
     "createdAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-01T08:00:00Z"},
    {"id": "INF-4", "title": "En cours sans PR", "status": "In Progress", "labels": ["voie:S"],
     "createdAt": "2026-11-29T08:00:00Z", "updatedAt": "2026-11-30T08:00:00Z", "startedAt": "2026-11-30T08:00:00Z"},
    {"id": "INF-5", "title": "PR approuvée", "status": "Approuvé", "labels": ["voie:M"],
     "createdAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-02T08:00:00Z"},
    {"id": "INF-6", "title": "Spec en cours", "status": "À spécifier", "labels": ["voie:L", "Décision attendue"],
     "createdAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-02T08:00:00Z"},
    {"id": "INF-7", "title": "Fini", "status": "Done", "labels": [],
     "createdAt": "2026-12-01T08:00:00Z", "updatedAt": "2026-12-02T08:00:00Z"},
]}
PRS = {"open": [{"number": 12, "title": "x", "tickets": ["INF-5"], "ci": "verte", "review": "APPROVE"}],
       "merged_recent": [{"number": 11, "title": "y", "tickets": ["INF-3", "INF-7"]}]}


class FactoryTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as f:
            json.dump([PAGE], f)  # liste de pages : forme acceptée

    def tearDown(self):
        os.remove(self.path)

    def test_load_ignores_closed_and_reads_pages(self):
        ids = [i["id"] for i in factory.load_issues(self.path)]
        self.assertEqual(ids, ["INF-1", "INF-2", "INF-3", "INF-4", "INF-5", "INF-6"])

    def test_triage_lot_parks_future_due_date(self):
        out = factory.triage_lot(factory.load_issues(self.path), NOW)
        self.assertIn("1 à trier, 1 laissés", out)
        self.assertIn("INF-1", out)
        self.assertNotIn("| INF-2 |", out)

    def test_revue_checks(self):
        out = factory.revue(factory.load_issues(self.path), PRS, NOW)
        self.assertIn("| Todo sans label de voie | 1 : INF-3 |", out)
        self.assertIn("| In Progress sans PR après 24 h | 1 : INF-4 |", out)
        self.assertIn("| PR mergée (24 h) dont le ticket n'est pas terminé | INF-3 |", out)
        self.assertIn("| Triage depuis plus de 7 jours | 1 : INF-1 |", out)
        self.assertIn("#12 CI verte, revue APPROVE", out)
        # ordre : décision avant spec avant merge
        self.assertLess(out.index("décision |"), out.index("merge |"))

    def test_revue_without_github_says_so(self):
        out = factory.revue(factory.load_issues(self.path), None, NOW)
        self.assertIn("Données GitHub | absentes", out)


if __name__ == "__main__":
    unittest.main()
