"""Exercise the Cloud Run plan without invoking gcloud or contacting a service."""

from contextlib import ExitStack, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from subprocess import CompletedProcess
from unittest import TestCase
from unittest.mock import patch

from service.deploy import deploy


class DeploymentTest(TestCase):
    def setUp(self):
        self.output = StringIO()
        resources = ExitStack()
        self.addCleanup(resources.close)
        resources.enter_context(redirect_stdout(self.output))
        self.commands = []
        self.billing = True
        self.existing = []
        self.accounts = []
        self.probe = resources.enter_context(patch("service.deploy.HTTPSConnection")).return_value
        reply = self.probe.getresponse.return_value
        reply.status = 401
        reply.read.return_value = b'{"error":"sign_in_required"}'
        resources.enter_context(patch("service.deploy.subprocess.run", side_effect=self.run_cli))

    def run_cli(self, command, *, cwd, check, stdout):
        """Capture arguments and inspect the upload before its directory is removed."""
        self.assertTrue(check)
        self.assertIn("--project=example-timer", command)
        self.commands.append(command)
        action = " ".join(arg for arg in command[1:] if not arg.startswith("--"))
        if action == "run deploy todotimer-sync":
            self.context = Path(cwd)
            self.assertEqual({path.relative_to(cwd).as_posix() for path in cwd.rglob("*") if path.is_file()}, {
                "Dockerfile", "todo_core.py", "todo_sessions.py", "todo_sync_protocol.py",
                "service/requirements.txt", "service/api.py", "service/history.py", "service/library.py",
                "service/access.py",
            })
            self.assertIn("service.api:create_app()", (cwd / "Dockerfile").read_text())
            self.assertTrue({"--min=0", "--max=1", "--cpu-throttling", "--source=.",
                             "--service-account=todotimer-runtime@example-timer.iam.gserviceaccount.com"
                             }.issubset(command))
        if stdout is not None:
            values = {
                "billing projects describe example-timer": {"billingEnabled": self.billing},
                "firestore databases describe": {"type": "FIRESTORE_NATIVE", "locationId": "nam5"},
                "iam service-accounts list": self.accounts,
                "run services list": self.existing,
                "run services describe todotimer-sync": {"status": {"url": "https://example.run.app"}},
            }
            return CompletedProcess(command, 0, json.dumps(values[action]).encode())

    def test_preview_and_invalid_targets_make_no_requests(self):
        deploy("example-timer", "us-central1", apply=False, update=False)
        self.assertIn("PREVIEW ONLY", self.output.getvalue())
        for project, region in (("demo-todotimertxt", "us-central1"), ("--help", "us-central1"),
                                ("example-timer", "nam5")):
            with self.assertRaises(ValueError):
                deploy(project, region, apply=True, update=False)
        self.assertFalse(self.commands)
        self.probe.request.assert_not_called()

    def test_location_lookup_is_read_only_and_maps_multi_region(self):
        deploy("example-timer", None, apply=False, update=False, lookup=True)
        self.assertEqual(len(self.commands), 1)
        self.assertIn("--quiet", self.commands[0])
        self.assertIn("nam5. Suggested Cloud Run region: us-central1", self.output.getvalue())
        with self.assertRaises(ValueError):
            deploy("example-timer", None, apply=True, update=False, lookup=True)

    def test_first_deployment_limits_files_and_permissions_and_probes_auth(self):
        deploy("example-timer", "us-central1", apply=True, update=False)
        self.assertFalse(self.context.exists())
        self.assertTrue(any("--no-invoker-iam-check" in command for command in self.commands))
        self.assertEqual([arg for command in self.commands for arg in command if arg.startswith("--role")],
                         ["--role=roles/datastore.user", "--role=roles/firebaseauth.viewer", "--role=roles/run.builder"])
        self.probe.request.assert_called_once_with("GET", "/v1/account")
        self.assertIn("TODOTIMER_SERVICE_URL=https://example.run.app", self.output.getvalue())

    def test_billing_or_unrelated_service_blocks_deployment(self):
        self.billing = False
        with self.assertRaisesRegex(ValueError, "Billing"):
            deploy("example-timer", "us-central1", apply=True, update=False)
        self.assertEqual(len(self.commands), 1)
        self.billing = True
        self.existing = [{"metadata": {"name": "todotimer-sync"}}]
        for update in (False, True):
            with self.assertRaises(ValueError):
                deploy("example-timer", "us-central1", apply=True, update=update)
        self.assertNotIn("deploy", [arg for command in self.commands for arg in command])

    def test_update_does_not_change_roles_or_claim_success_on_anonymous_access(self):
        self.existing = [{"metadata": {"name": "todotimer-sync", "labels": {"todotimer": "sync"}}}]
        self.accounts = [{"email": f"{name}@example-timer.iam.gserviceaccount.com",
                          "displayName": f"TodoTimerTXT-{name}"} for name in ("todotimer-builder", "todotimer-runtime")]
        self.probe.getresponse.return_value.status = 200
        with self.assertRaisesRegex(ValueError, "anonymous"):
            deploy("example-timer", "us-central1", apply=True, update=True)
        self.assertFalse(any("add-iam-policy-binding" in command for command in self.commands))
        self.assertFalse(any("--no-invoker-iam-check" in command for command in self.commands))
        self.assertNotIn("TODOTIMER_SERVICE_URL=", self.output.getvalue())

    def test_never_grant_roles_to_an_unrelated_identity(self):
        self.accounts = [{"email": "todotimer-builder@example-timer.iam.gserviceaccount.com",
                          "displayName": "Unrelated build"}]
        with self.assertRaisesRegex(ValueError, "name in use"):
            deploy("example-timer", "us-central1", apply=True, update=False)
        self.assertFalse(any("add-iam-policy-binding" in command or "create" in command
                             for command in self.commands))
