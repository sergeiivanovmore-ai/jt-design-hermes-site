import unittest
from unittest.mock import Mock, patch

import staging_cycle as cycle


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.ops = Mock(spec=cycle.Operations)
        self.ops.prod_snapshot.return_value = ("css", "css")

    def writes(self):
        return [call for call in self.ops.mock_calls if call[0] in {"promote", "deploy"}]

    def test_complete_cycle_returns_to_previous(self):
        cycle.run_cycle(self.ops)
        self.assertEqual(self.writes(), [
            unittest.mock.call.promote(cycle.PREVIOUS, cycle.CANDIDATE),
            unittest.mock.call.deploy(cycle.CANDIDATE),
            unittest.mock.call.promote(cycle.CANDIDATE, cycle.PREVIOUS),
            unittest.mock.call.deploy(cycle.PREVIOUS),
        ])
        self.assertEqual(self.ops.runtime.call_args_list, [
            unittest.mock.call(cycle.PREVIOUS), unittest.mock.call(cycle.CANDIDATE),
            unittest.mock.call(cycle.PREVIOUS),
        ])

    def test_preflight_failure_has_no_writes(self):
        self.ops.verify_registry_version.side_effect = cycle.CycleError("digest mismatch")
        with self.assertRaises(cycle.CycleError):
            cycle.run_cycle(self.ops)
        self.assertEqual(self.writes(), [])

    def test_uncertain_deploy_stops_without_another_write(self):
        self.ops.deploy.side_effect = cycle.UnknownDeployment("unconfirmed deployment")
        with self.assertRaises(cycle.UnknownDeployment):
            cycle.run_cycle(self.ops)
        self.assertEqual(len(self.writes()), 2)

    def test_failed_release_returns_once_and_fails_job(self):
        self.ops.deploy.side_effect = [cycle.CycleError("terminal failure"), None]
        with self.assertRaisesRegex(cycle.CycleError, "return to the original digest was verified"):
            cycle.run_cycle(self.ops)
        self.assertEqual(self.ops.deploy.call_count, 2)
        self.ops.runtime.assert_called_with(cycle.PREVIOUS)

    def test_tag_write_with_unknown_outcome_prevents_deployment(self):
        self.ops.promote.side_effect = cycle.CycleError("unexpected tag")
        with self.assertRaises(cycle.CycleError):
            cycle.run_cycle(self.ops)
        self.ops.deploy.assert_not_called()

    def test_failed_return_still_fails_job(self):
        self.ops.deploy.side_effect = [None, cycle.CycleError("return failed")]
        with self.assertRaisesRegex(cycle.CycleError, "return failed"):
            cycle.run_cycle(self.ops)
        self.assertEqual(self.ops.deploy.call_count, 2)

    def test_route_exposure_stops_before_return(self):
        self.ops.smoke.side_effect = [None, cycle.RouteExposed("public STG")]
        with self.assertRaises(cycle.RouteExposed):
            cycle.run_cycle(self.ops)
        self.assertEqual(len(self.writes()), 2)

    @patch.object(cycle.time, "sleep")
    def test_failed_smoke_is_retried_then_returned(self, sleep):
        self.ops.smoke.side_effect = [None, cycle.CycleError("smoke failed"),
                                     cycle.CycleError("smoke failed"), None]
        with self.assertRaisesRegex(cycle.CycleError, "return to the original digest was verified"):
            cycle.run_cycle(self.ops)
        sleep.assert_called_once_with(5)
        self.ops.deploy.assert_called_with(cycle.PREVIOUS)


class InterfaceTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(cycle.os.environ, {
            "STG_VIEWER": "viewer", "STG_VIEWER_PASSWORD": "viewer-secret",
            "STG_DEPLOY_TOKEN": "deploy-secret", "REGISTRY_USER": "writer",
            "REGISTRY_PASSWORD": "registry-secret",
        }):
            self.ops = cycle.Operations(["ssh", "fixture", "staging-proof"])

    @patch.object(cycle, "http")
    def test_smoke_checks_auth_and_marker(self, fetch):
        challenge = (401, {"WWW-Authenticate": 'Basic realm="STG"'}, b"")
        headers = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"}
        fetch.side_effect = [
            challenge, challenge, (200, headers, b"index"),
            challenge, challenge, (200, headers | {"X-JT-Staging-Probe": "ops-02"}, b"ok\n"),
        ]
        self.ops.smoke(cycle.CANDIDATE)
        for offset in (0, 3):
            auth_headers = [call.args[1] for call in fetch.call_args_list[offset:offset+3]]
            self.assertEqual(auth_headers[0], {})
            self.assertNotEqual(auth_headers[1]["Authorization"], self.ops.viewer)
            self.assertEqual(auth_headers[2]["Authorization"], self.ops.viewer)
            self.assertTrue(fetch.call_args_list[offset].args[0].startswith(cycle.STG + "/"))

    @patch.object(cycle.subprocess, "run")
    def test_runtime_checks_fixed_container_and_digest(self, run):
        version = cycle.CANDIDATE
        proof = {
            "container": cycle.APP + "-20261217T090000",
            "status": "running", "health": "healthy",
            "http_health_status": 200, "http_index_status": 200,
            "repo_digests": [cycle.IMAGE + "@" + version.reference],
            "image_id": version.config,
        }
        run.return_value.stdout = cycle.json.dumps(proof)
        self.ops.runtime(version)
        proof["image_id"] = cycle.PREVIOUS.config
        run.return_value.stdout = cycle.json.dumps(proof)
        with self.assertRaisesRegex(cycle.CycleError, "runtime digest"):
            self.ops.runtime(version)

    def test_queue_busy_blocks_post(self):
        self.ops.check_application = Mock()
        self.ops.api = Mock(return_value={"deployments": [{"status": "in_progress"}]})
        with self.assertRaises(cycle.UnknownDeployment):
            self.ops.deploy(cycle.CANDIDATE)
        self.ops.api.assert_called_once_with(f"/deployments/applications/{cycle.APP}?take=10")

    def test_return_registry_index_requires_exact_amd64_manifest(self):
        version = cycle.PREVIOUS
        self.ops.manifest = Mock(side_effect=[
            (version.reference, {"manifests": [
                {"platform": {"os": "linux", "architecture": "amd64"}, "digest": version.manifest}
            ]}),
            (version.manifest, {"config": {"digest": version.config}}),
        ])
        self.ops.verify_registry_version(version)
        self.ops.manifest = Mock(return_value=(version.reference, {"manifests": []}))
        with self.assertRaisesRegex(cycle.CycleError, "unexpected linux/amd64 manifest"):
            self.ops.verify_registry_version(version)


if __name__ == "__main__":
    unittest.main()
