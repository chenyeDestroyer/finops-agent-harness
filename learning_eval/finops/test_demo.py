"""Smoke test for the public, credential-free reviewer path."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient

from companion_harness.finops.api import create_app
from companion_harness.finops.store import CaseStore
from .demo import EXAMPLES, replay


class DemoTests(TestCase):
    def test_archive_opens_at_review_with_auditable_tool_history(self):
        for name in EXAMPLES:
            with self.subTest(name=name), TemporaryDirectory() as root:
                path = Path(root) / "demo.sqlite3"
                detail = replay(CaseStore(path), name)
                self.assertEqual(detail["state"], "review")
                self.assertTrue(detail["proposal"]["research"]["citations"])
                self.assertTrue(any(e["kind"] == "research_tool" for e in detail["events"]))
                if name == "archive-02":
                    self.assertEqual(detail["proposal"]["research"]["cause"], "planned_change")
                    self.assertTrue(any(e["payload"]["name"] == "search_approvals"
                                        and e["payload"]["args"].get("days_back") == 6
                                        for e in detail["events"] if e["kind"] == "research_tool"))
                with TestClient(create_app(CaseStore(path), 8620), base_url="http://127.0.0.1:8620",
                                client=("127.0.0.1", 9191)) as browser:
                    self.assertEqual(browser.get("/").status_code, 200)
                    self.assertEqual(browser.get("/evaluation").status_code, 200)
                    result = browser.get("/api/cases/" + detail["id"])
                    self.assertEqual(result.status_code, 200)
                    self.assertEqual(result.json()["state"], "review")
