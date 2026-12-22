"""The shared lifecycle vectors, run against the Python CheckoutService. Standard library only.

The same vectors are run by the Node.js adapter; ``test_parity.py`` requires identical transcripts.
"""

from __future__ import annotations

import unittest

from lifecycle_runner import load_vectors, run_all, run_scenario


class LifecycleVectorTests(unittest.TestCase):
    def test_every_vector_holds(self) -> None:
        vectors = load_vectors()
        for scenario in vectors["scenarios"]:
            with self.subTest(scenario["name"]):
                outcome = run_scenario(scenario, vectors["constants"])
                self.assertEqual(outcome["name"], scenario["name"])
                self.assertTrue(outcome["steps"])

    def test_the_vectors_cover_every_lifecycle_case_the_adapters_promise(self) -> None:
        names = [s["name"] for s in load_vectors()["scenarios"]]
        self.assertEqual(len(set(names)), len(names), "scenario names are unique")
        for topic in (
            "success_by_webhook",
            "pending_unpaid",
            "duplicate_request",
            "duplicate_webhook",
            "invalid_signatures",
            "definite_failure",
            "ambiguous_outcome",
            "local_expiry",
            "late_settlement",
            "network_interruption",
            "retryable_statuses",
            "tenant_isolation",
        ):
            self.assertTrue(any(topic in name for name in names), f"a vector covers {topic}")

    def test_running_every_vector_twice_gives_the_same_transcript(self) -> None:
        self.assertEqual(run_all(), run_all())


if __name__ == "__main__":
    unittest.main()
