"""Tests for autoland_review.py session permissions."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import appstate
import autoland_review
from tests.test_checker import _write_bundle


class _FakeClient:
    def __init__(self, payload: str):
        self.payload = payload
        self.sessions: dict[str, dict] = {}
        self._seq = 0

    def create_session(self, repo_path, title, model=None, permissions=None):
        self._seq += 1
        sid = f"alr_{self._seq}"
        self.sessions[sid] = {"messages": [], "permissions": permissions or []}
        return sid

    def prompt(self, sid, text):
        out_path = None
        for line in text.splitlines():
            if line.strip().startswith("Output file:"):
                out_path = Path(line.split("Output file:", 1)[1].strip())
                break
        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(self.payload, encoding="utf-8")
        self.sessions[sid]["messages"].append({"type": "idle", "outcome": "succeeded"})

    def messages(self, sid):
        return self.sessions[sid]["messages"]

    def forms(self, sid, ok404=False):
        return []

    def permissions(self, sid, ok404=False):
        return []

    def interrupt(self, sid):
        pass


class AutolandReviewPermissionsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._orig_rev_dir = autoland_review.REVIEWS_DIR
        autoland_review.REVIEWS_DIR = self.tmp / "reviews"

    def tearDown(self):
        autoland_review.REVIEWS_DIR = self._orig_rev_dir

    def test_run_review_uses_read_only_permissions_without_shell_or_development_tree(self):
        repo_path = self.tmp / "Clock"
        repo_path.mkdir()
        bundle = _write_bundle(self.tmp / "bundle")
        verdict = json.dumps({
            "verdict": "pass",
            "issues": [],
            "significance_reason": "",
            "field_note": {
                "headline": "Ok",
                "what_changed": "Ok.",
                "look_for_on_device": ["Check home"],
            },
        })
        client = _FakeClient(verdict)
        out = autoland_review.run_review(
            "Clock-L1",
            "Clock",
            repo_path,
            client,
            None,
            diff_text="diff --git a/A.kt b/A.kt\n+val x = 1\n",
            commits=[{"sha": "1234567", "subject": "fix: ok"}],
            task_specs=["Spec"],
            bundle_root=bundle,
            check_summary="ok",
            poll_interval_s=0.01,
        )
        self.assertEqual(out.status, "pass")
        self.assertEqual(len(client.sessions), 1)
        perms = next(iter(client.sessions.values()))["permissions"]
        self.assertEqual(
            perms,
            appstate.read_only_permissions(
                repo_path,
                extra_dirs=(autoland_review.REVIEWS_DIR, bundle),
            ),
        )
        self.assertNotIn(appstate.development_permission(), perms)
        self.assertIn({"action": "shell", "resource": "*", "effect": "deny"}, perms)
        self.assertFalse(
            any(r.get("action") == "shell" and r.get("effect") == "allow" for r in perms),
            f"autoland_review must not grant shell access: {perms}",
        )
        ext = {r["resource"] for r in perms if r.get("action") == "external_directory"}
        self.assertEqual(
            ext,
            {
                str(repo_path / "*"),
                str(appstate.guidelines_path().parent / "*"),
                str(autoland_review.REVIEWS_DIR / "*"),
                str(bundle / "*"),
            },
        )


if __name__ == "__main__":
    unittest.main()
