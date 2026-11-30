"""Unit tests for the simulated teardown control plane and HTTP API.

Run with:  python -m unittest discover -s tests -v
No third-party test runner is required; Flask is the only dependency.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.controlplane import VOLUME_FINALIZER, DrillControlPlane, Rejection  # noqa: E402


class ControlPlaneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plane = DrillControlPlane(namespace="drill-preview")

    # -- basic teardown ---------------------------------------------------
    def test_reset_during_list_discards_stale_response(self) -> None:
        self.plane.start_teardown()
        self.plane.report_volume_cleanup("load-test-batch")
        result: dict = {}

        def worker() -> None:
            result["value"] = self.plane.list_jobs(delay_ms=300)

        thread = threading.Thread(target=worker)
        thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not self._has_active_list():
            time.sleep(0.01)
        self.plane.reset()
        thread.join(timeout=5)
        payload = result["value"]
        self.assertFalse(payload["observation"]["trusted"])
        state = self.plane.state()
        self.assertEqual(state["namespace"]["phase"], "Active")
        self.assertIsNone(state["last_observation"])

    def test_configmaps_are_removed_even_when_extension_offline(self) -> None:
        self.plane.set_extension_online(False)
        state = self.plane.start_teardown()
        self.assertEqual(state["counts"]["configmaps"], 0)
        self.assertEqual(state["counts"]["jobs"], 2)
        self.assertEqual(state["namespace"]["phase"], "Terminating")
        for job in state["jobs"]:
            self.assertEqual(job["status"], "pending_verification")
        codes = {reason["code"] for reason in state["blocking_reasons"]}
        self.assertIn("extension_offline", codes)
        self.assertIn("jobs_pending_verification", codes)

    def test_new_resources_rejected_during_teardown(self) -> None:
        self.plane.start_teardown()
        with self.assertRaises(Rejection) as ctx:
            self.plane.create_resource("ConfigMap", "late-config")
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.reason, "NamespaceTerminating")
        with self.assertRaises(Rejection):
            self.plane.create_resource("Job", "late-job")
        self.assertEqual(self.plane.state()["counts"]["configmaps"], 0)

    def test_creation_allowed_before_teardown(self) -> None:
        state = self.plane.create_resource(
            "Job", "extra-job", finalizer=True
        )
        self.assertEqual(state["counts"]["jobs"], 3)

    # -- finalizer gating -------------------------------------------------
    def test_finalizer_job_requires_volume_cleanup_before_delete(self) -> None:
        state = self.plane.start_teardown()
        names = {job["name"] for job in state["jobs"]}
        self.assertEqual(names, {"load-test-batch"})
        job = state["jobs"][0]
        self.assertEqual(job["status"], "terminating_awaiting_volume")
        self.assertIn(VOLUME_FINALIZER, job["finalizers"])
        # Deleting the namespace must not have happened.
        self.assertEqual(state["namespace"]["phase"], "Terminating")

        state = self.plane.report_volume_cleanup("load-test-batch")
        self.assertEqual(state["counts"]["jobs"], 0)
        # An empty list is still required before the namespace can go.
        self.assertEqual(state["namespace"]["phase"], "Terminating")
        self.assertEqual(
            [reason["code"] for reason in state["blocking_reasons"]],
            ["jobs_unverified"],
        )

        self.plane.list_jobs()
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Deleted")

    def test_volume_cleanup_report_while_extension_offline(self) -> None:
        self.plane.start_teardown()
        self.plane.set_extension_online(False)
        state = self.plane.report_volume_cleanup("load-test-batch")
        self.assertEqual(state["counts"]["jobs"], 1)
        job = state["jobs"][0]
        self.assertTrue(job["volume_cleanup_reported"])
        self.assertIn(VOLUME_FINALIZER, job["finalizers"])
        self.assertEqual(job["status"], "pending_verification")

        self.plane.set_extension_online(True)
        state = self.plane.state()
        # Recovered API processes the pending finalizer removal immediately.
        self.assertEqual(state["counts"]["jobs"], 0)
        self.assertEqual(state["namespace"]["phase"], "Terminating")

    # -- trusted listing / late empty list --------------------------------
    def test_late_empty_list_after_offline_is_not_trusted(self) -> None:
        self.plane.start_teardown()
        # Get the finalizer Job out of the way first so the in-flight list can
        # legitimately come back empty; the empty response itself is the trap.
        self.plane.report_volume_cleanup("load-test-batch")
        self.assertEqual(self.plane.state()["counts"]["jobs"], 0)

        result: dict = {}
        error: dict = {}

        def worker() -> None:
            try:
                result["value"] = self.plane.list_jobs(delay_ms=400)
            except Rejection as exc:  # pragma: no cover - not expected here
                error["value"] = exc

        thread = threading.Thread(target=worker)
        thread.start()
        # Ensure the request has entered the simulated network wait.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.plane._lock:
                if self.plane._active_lists:
                    break
            time.sleep(0.01)
        else:  # pragma: no cover - defensive
            self.fail("list request never started")

        self.plane.set_extension_online(False)
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("value", error)

        payload = result["value"]
        self.assertEqual(payload["items"], [])
        self.assertFalse(payload["observation"]["trusted"])
        self.assertTrue(payload["observation"]["stale_reasons"])

        state = self.plane.state()
        self.assertEqual(state["namespace"]["phase"], "Terminating")
        self.assertFalse(state["jobs_confirmation"]["confirmed"])
        codes = [reason["code"] for reason in state["blocking_reasons"]]
        self.assertIn("extension_offline", codes)

        # After recovery, the stale empty list is still not evidence; a fresh
        # list is required.
        state = self.plane.set_extension_online(True)
        self.assertEqual(state["namespace"]["phase"], "Terminating")
        self.assertFalse(state["jobs_confirmation"]["confirmed"])
        codes = [reason["code"] for reason in state["blocking_reasons"]]
        self.assertIn("jobs_unverified", codes)

        self.plane.list_jobs()
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Deleted")

    def test_empty_list_before_teardown_does_not_delete_namespace(self) -> None:
        self.plane.list_jobs()
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Active")

    def test_list_rejected_while_offline(self) -> None:
        self.plane.start_teardown()
        self.plane.set_extension_online(False)
        with self.assertRaises(Rejection) as ctx:
            self.plane.list_jobs()
        self.assertEqual(ctx.exception.status, 503)

    def test_empty_result_with_pending_cleanup_is_not_confirmed(self) -> None:
        # A Job can vanish because volume cleanup completed while a list was
        # pending; the empty response alone must not bypass the confirmation.
        self.plane.start_teardown()
        self.assertEqual(self.plane.state()["counts"]["jobs"], 1)
        self.plane.report_volume_cleanup("load-test-batch")
        self.assertFalse(self.plane.state()["jobs_confirmation"]["confirmed"])

    def test_explicit_delete_is_blocked_with_reasons(self) -> None:
        self.plane.start_teardown()
        with self.assertRaises(Rejection) as ctx:
            self.plane.attempt_namespace_delete()
        self.assertEqual(ctx.exception.reason, "NamespaceBlocked")
        self.assertTrue(ctx.exception.extra["blocking_reasons"])
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Terminating")

    def test_explicit_delete_succeeds_once_ready(self) -> None:
        self.plane.start_teardown()
        self.plane.report_volume_cleanup("load-test-batch")
        self.plane.list_jobs()
        # The controller already deletes on confirmation; a second attempt is
        # idempotently reported as already deleted.
        with self.assertRaises(Rejection) as ctx:
            self.plane.attempt_namespace_delete()
        self.assertEqual(ctx.exception.reason, "AlreadyDeleted")

    # -- frozen confirmation after deletion --------------------------------
    def test_confirmation_stays_frozen_when_extension_goes_offline_after_delete(self) -> None:
        self.plane.start_teardown()
        self.plane.report_volume_cleanup("load-test-batch")
        self.plane.list_jobs()
        state = self.plane.state()
        self.assertEqual(state["namespace"]["phase"], "Deleted")
        evidence = state["jobs_confirmation"]["evidence"]
        self.assertIsNotNone(evidence)
        self.assertTrue(evidence["trusted"])
        self.assertEqual(evidence["item_count"], 0)

        # The interface flapping offline after completion must not reopen the
        # question: the jobs gate stays confirmed and the evidence survives.
        state = self.plane.set_extension_online(False)
        self.assertEqual(state["namespace"]["phase"], "Deleted")
        self.assertTrue(state["jobs_confirmation"]["confirmed"])
        self.assertTrue(state["jobs_confirmation"]["frozen"])
        self.assertEqual(
            state["jobs_confirmation"]["freshness"], "frozen"
        )
        self.assertFalse(state["extension"]["online"])
        self.assertEqual(state["blocking_reasons"], [])
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["id"], evidence["id"]
        )

    def test_late_list_after_completion_keeps_frozen_evidence(self) -> None:
        self.plane.start_teardown()
        self.plane.report_volume_cleanup("load-test-batch")
        self.plane.list_jobs()
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Deleted")
        frozen = self.plane.state()["jobs_confirmation"]["evidence"]
        frozen_id = frozen["id"]
        frozen_generation = frozen["start_generation"]

        # A list started before an offline flap and returning late (untrusted)
        # after the teardown completed must not replace or invalidate anything.
        result: dict = {}

        def worker() -> None:
            result["value"] = self.plane.list_jobs(delay_ms=300)

        thread = threading.Thread(target=worker)
        thread.start()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not self._has_active_list():
            time.sleep(0.01)
        self.plane.set_extension_online(False)
        self.plane.set_extension_online(True)
        thread.join(timeout=5)

        payload = result["value"]
        self.assertFalse(payload["observation"]["trusted"])
        # The new observation is shown truthfully as the latest one ...
        state = self.plane.state()
        self.assertEqual(
            state["last_observation"]["id"], payload["observation"]["id"]
        )
        self.assertFalse(state["last_observation"]["trusted"])
        # ... while the deletion evidence remains the original trusted list.
        self.assertEqual(state["namespace"]["phase"], "Deleted")
        self.assertTrue(state["jobs_confirmation"]["confirmed"])
        self.assertEqual(state["jobs_confirmation"]["evidence"]["id"], frozen_id)
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["start_generation"],
            frozen_generation,
        )

        # Even a fresh trusted list after completion cannot swap the basis.
        trusted_late = self.plane.list_jobs()
        self.assertTrue(trusted_late["observation"]["trusted"])
        state = self.plane.state()
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["id"], frozen_id
        )
        self.assertTrue(state["jobs_confirmation"]["frozen"])

    def test_reset_clears_frozen_evidence_and_shows_new_round_only(self) -> None:
        self.plane.start_teardown()
        self.plane.report_volume_cleanup("load-test-batch")
        self.plane.list_jobs()
        self.assertEqual(self.plane.state()["namespace"]["phase"], "Deleted")
        self.assertIsNotNone(
            self.plane.state()["jobs_confirmation"]["evidence"]
        )

        state = self.plane.reset()
        self.assertEqual(state["namespace"]["phase"], "Active")
        self.assertFalse(state["jobs_confirmation"]["confirmed"])
        self.assertIsNone(state["jobs_confirmation"]["evidence"])
        self.assertEqual(state["jobs_confirmation"]["freshness"], "none")
        self.assertIsNone(state["last_observation"])
        self.assertTrue(state["extension"]["online"])
        self.assertEqual(state["counts"]["jobs"], 2)
        self.assertEqual(state["counts"]["configmaps"], 1)

    # -- concurrency ------------------------------------------------------
    def test_actions_during_delayed_list_are_not_blocked(self) -> None:
        self.plane.start_teardown()
        done = threading.Event()
        timings: dict = {}

        def lister() -> None:
            self.plane.list_jobs(delay_ms=500)
            done.set()

        thread = threading.Thread(target=lister)
        thread.start()
        while not self._has_active_list():
            time.sleep(0.01)

        start = time.monotonic()
        self.plane.set_extension_online(False)
        self.plane.set_extension_online(True)
        timings["elapsed"] = time.monotonic() - start
        self.assertLess(timings["elapsed"], 0.4)
        thread.join(timeout=5)
        self.assertTrue(done.is_set())

    def _has_active_list(self) -> bool:
        with self.plane._lock:
            return bool(self.plane._active_lists)


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = create_app(DrillControlPlane(namespace="drill-preview"))
        self.client = self.app.test_client()

    def test_index_renders(self) -> None:
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        self.assertIn("清退演练", res.get_data(as_text=True))

    def test_end_to_end_http_flow(self) -> None:
        self.assertEqual(self.client.get("/api/state").get_json()["namespace"]["phase"], "Active")
        self.assertEqual(self.client.post("/api/teardown").status_code, 200)
        rej = self.client.post(
            "/api/resources", json={"kind": "ConfigMap", "name": "nope"}
        )
        self.assertEqual(rej.status_code, 403)

        self.assertEqual(
            self.client.post("/api/jobs/list", json={"delay_ms": 0}).status_code, 200
        )
        self.assertEqual(
            self.client.post(
                "/api/jobs/load-test-batch/volume-cleanup"
            ).status_code,
            200,
        )
        listed = self.client.post("/api/jobs/list", json={"delay_ms": 0}).get_json()
        self.assertTrue(listed["observation"]["trusted"])
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["namespace"]["phase"], "Deleted")

    def test_validation_and_errors(self) -> None:
        self.assertEqual(
            self.client.post("/api/jobs/list", json={"delay_ms": -1}).status_code, 400
        )
        self.assertEqual(
            self.client.post("/api/jobs/list", json={"delay_ms": "slow"}).status_code,
            400,
        )
        self.assertEqual(
            self.client.post("/api/extension", json={"online": "yes"}).status_code, 400
        )
        res = self.client.post("/api/resources", json={"kind": "Pod", "name": "x"})
        self.assertEqual(res.status_code, 400)
        res = self.client.post(
            "/api/resources", json={"kind": "ConfigMap", "name": "Bad_Name"}
        )
        self.assertEqual(res.status_code, 400)
        res = self.client.post("/api/jobs/ghost/volume-cleanup")
        self.assertEqual(res.status_code, 404)

    def test_delayed_list_over_http_is_untrusted_after_offline_flip(self) -> None:
        self.client.post("/api/teardown")
        self.client.post("/api/jobs/load-test-batch/volume-cleanup")
        result: dict = {}

        def lister() -> None:
            result["res"] = self.client.post("/api/jobs/list", json={"delay_ms": 300})

        thread = threading.Thread(target=lister)
        thread.start()
        time.sleep(0.12)
        self.client.post("/api/extension", json={"online": False})
        thread.join(timeout=5)
        payload = result["res"].get_json()
        self.assertFalse(payload["observation"]["trusted"])
        self.assertEqual(payload["items"], [])
        state = self.client.get("/api/state").get_json()
        self.assertNotEqual(state["namespace"]["phase"], "Deleted")
        self.assertFalse(state["jobs_confirmation"]["confirmed"])

    def test_evidence_survives_offline_and_late_response_after_deletion(self) -> None:
        self.client.post("/api/teardown")
        self.client.post("/api/jobs/load-test-batch/volume-cleanup")
        listed = self.client.post("/api/jobs/list", json={"delay_ms": 0}).get_json()
        self.assertTrue(listed["observation"]["trusted"])
        evidence_id = listed["observation"]["id"]

        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["namespace"]["phase"], "Deleted")
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["id"], evidence_id
        )
        for key in ("started_at", "completed_at", "start_generation", "end_generation"):
            self.assertIn(key, state["jobs_confirmation"]["evidence"])

        # Interface offline after completion: confirmation stays frozen.
        state = self.client.post("/api/extension", json={"online": False}).get_json()
        self.assertFalse(state["extension"]["online"])
        self.assertTrue(state["jobs_confirmation"]["confirmed"])
        self.assertTrue(state["jobs_confirmation"]["frozen"])
        self.assertEqual(state["blocking_reasons"], [])
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["id"], evidence_id
        )

        # A late, untrusted response after completion does not replace evidence.
        result: dict = {}

        def lister() -> None:
            result["res"] = self.client.post(
                "/api/jobs/list", json={"delay_ms": 300}
            )

        self.client.post("/api/extension", json={"online": True})
        thread = threading.Thread(target=lister)
        thread.start()
        time.sleep(0.1)
        self.client.post("/api/extension", json={"online": False})
        self.client.post("/api/extension", json={"online": True})
        thread.join(timeout=5)
        self.assertFalse(result["res"].get_json()["observation"]["trusted"])

        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["namespace"]["phase"], "Deleted")
        self.assertTrue(state["jobs_confirmation"]["confirmed"])
        self.assertEqual(
            state["jobs_confirmation"]["evidence"]["id"], evidence_id
        )
        self.assertFalse(state["last_observation"]["trusted"])

        # Reset wipes the evidence and restores a fresh-round view only.
        state = self.client.post("/api/reset").get_json()
        self.assertIsNone(state["jobs_confirmation"]["evidence"])
        self.assertIsNone(state["last_observation"])
        self.assertEqual(state["namespace"]["phase"], "Active")


if __name__ == "__main__":
    unittest.main()
