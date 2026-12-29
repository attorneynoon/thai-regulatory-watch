"""Offline regression reproductions for run 52433141306; not live recovery."""
from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import Mock

import yaml
from regwatch.collector import collect_source
from regwatch.engine import apply_observations, empty_state
from regwatch.transport import AccessBlocked

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "2026-10-20T00:24:04Z"
NOW = "2026-12-29T02:28:18Z"


class RecoveryBatch20261229(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = {s["id"]: s for s in yaml.safe_load((ROOT / "config/sources.yml").read_text())["sources"]}

    def retained(self, source_id):
        source = self.sources[source_id]
        state = empty_state()
        apply_observations(state, source, [{"url": source["url"], "title": "Synthetic retained observation"}], BEFORE)
        return source, state

    def check_preserved(self, source, state, status, message, transport):
        baseline = deepcopy(state)
        observed = collect_source(state, source, NOW, transport=transport, root=ROOT)
        self.assertEqual(status, observed["status"])
        self.assertEqual(message, observed["last_error"])
        self.assertEqual(NOW, observed["last_attempt_at"])
        self.assertEqual(BEFORE, observed["last_success_at"])
        self.assertEqual(baseline["sources"][source["id"]]["observations"], observed["observations"])
        self.assertEqual(baseline["sources"][source["id"]]["last_count"], observed["last_count"])
        self.assertEqual(baseline["items"], state["items"])
        self.assertEqual(baseline["events"], state["events"])
        self.assertEqual(status, state["health_events"][-1]["status"])
        self.assertEqual(1, transport.fetch.call_count)

    def test_amlo_changed_form_field_rejected_before_post(self):
        source, state = self.retained("amlo-listing-01")
        original = (ROOT / "tests/fixtures/repairs/enforcement-amlo-entry.html").read_bytes()
        # Synthetic changed hidden control, not evidence of actual new AMLO markup.
        changed = original.replace(b"</form>", b'<input type="hidden" name="unexpected" value="x"></form>')
        self.assertNotEqual(original, changed)
        transport = Mock()
        transport.fetch.return_value = (200, {}, changed, source["url"])
        self.check_preserved(source, state, "failed", "Public navigation form fields changed", transport)
        self.assertNotIn("form", transport.fetch.call_args.kwargs)

    def test_transport_failures_never_reach_parser_or_advance_freshness(self):
        cases = {
            "customs-listing-01": "Access unavailable: HTTP 403",
            "dip-listing-01": "Robots unavailable: [Errno -2] Name or service not known",
            "thaibma-listing-01": "Access unavailable: HTTP 403",
        }
        from unittest.mock import patch
        for source_id, error in cases.items():
            with self.subTest(source_id=source_id):
                source, state = self.retained(source_id)
                transport = Mock()
                transport.fetch.side_effect = AccessBlocked(error)
                with patch("regwatch.collector.parse_document") as parse:
                    self.check_preserved(source, state, "blocked", error, transport)
                    parse.assert_not_called()
