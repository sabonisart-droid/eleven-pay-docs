"""The offline demonstration is a test too, so it cannot rot. Standard library only."""

from __future__ import annotations

import unittest

from offline_demo import run_demo


class OfflineDemoTests(unittest.TestCase):
    def test_the_demo_ends_in_the_documented_state(self) -> None:
        lines: list[str] = []
        facts = run_demo(lines.append)
        self.assertEqual(facts["unpaid_status"], "awaiting_payment")
        self.assertTrue(facts["replayed"])
        self.assertEqual(facts["creates_after_double_click"], 1)
        self.assertEqual(facts["paid_status"], "paid")
        self.assertEqual(facts["fulfilments"], ["EDU-1001"])
        self.assertEqual(facts["duplicate"], (200, "duplicate"))
        self.assertEqual(facts["forged"][0], 401)
        self.assertEqual(facts["fulfilments_after_replays"], ["EDU-1001"])
        self.assertTrue(facts["recovered_replayed"])
        self.assertEqual(facts["creates_total"], 2)  # EDU-1001 and EDU-1002, never more
        self.assertEqual(facts["ambiguous"], "unconfirmed")
        self.assertTrue(facts["ambiguous_replayed"])
        self.assertEqual(facts["creates_after_ambiguity"], 3)  # created once, never re-dispatched
        self.assertEqual(facts["late_status"], "expired")
        self.assertEqual(facts["late_review"], ["late_payment_after_expiry"])
        self.assertTrue(any("nothing here proves Kaspi" in line for line in lines))


if __name__ == "__main__":
    unittest.main()
