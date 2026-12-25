"""Preview or deploy the private sync API to a dedicated Firebase project."""

import argparse
from http.client import HTTPSConnection
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
SERVICE = "todotimer-sync"
SOURCES = (
    "todo_core.py", "todo_sessions.py", "todo_sync_protocol.py",
    "service/requirements.txt", "service/api.py", "service/access.py",
    "service/library.py", "service/history.py",
)


def deploy(project: str, region: str | None, *, apply: bool, update: bool, lookup: bool = False) -> None:
    """Plan a source deployment and optionally run it with the operator's CLI.

    Args:
        project: Explicit Firebase project ID, never an inferred CLI default.
        region: Cloud Run region, e.g. us-central1, not a Firestore multi-region.
        apply: Only True permits cloud changes, source upload and the HTTPS probe.
        update: Require an existing deployment managed by this script.
        lookup: Only read the default Firestore location and suggest a region.

    Raises:
        ValueError: Invalid target, missing prerequisites or unsafe update.
        subprocess.CalledProcessError: A required cloud command failed.
    """
    if not re.fullmatch("[a-z][a-z0-9-]{4,28}[a-z0-9]", project) or project.startswith("demo-"):
        raise ValueError("Supply the dedicated Firebase project ID, not its name or number.")
    if lookup and (apply or update or region):
        raise ValueError("Use --lookup by itself with --project.")
    if not lookup and not re.fullmatch("[a-z]+-[a-z]+[0-9]+", region or ""):
        raise ValueError("Supply a Cloud Run region such as us-central1.")

    def gcloud(*args, source=None, read=False):
        """Print the same argument list in preview, without accessing credentials."""
        command = ["gcloud", *args, f"--project={project}"]
        if read:
            command.append("--format=json")
        print(" ".join(command), flush=True)
        if apply or lookup:
            command[0] = shutil.which("gcloud") or "gcloud"
            result = subprocess.run(command, cwd=source, check=True, stdout=subprocess.PIPE if read else None)
            if read:
                return json.loads(result.stdout)

    if lookup:
        database = gcloud("firestore", "databases", "describe", "--quiet", read=True)
        location = database["locationId"]
        nearby = {"nam5": "us-central1", "nam7": "us-central1", "eur3": "europe-west1"}
        print(f"Firestore: {location}. Suggested Cloud Run region: {nearby.get(location, location)}")
        return

    print("APPLY: billable resources and an internet-facing API." if apply else
          "PREVIEW ONLY: no cloud commands, uploads or billing changes.")
    billing = gcloud("billing", "projects", "describe", project, read=True)
    if apply and not billing["billingEnabled"]:
        raise ValueError("Billing is not enabled. Review the Blaze plan and budget before deploying.")
    database = gcloud("firestore", "databases", "describe", read=True)
    if apply:
        if database["type"] != "FIRESTORE_NATIVE":
            raise ValueError("Expected a default Firestore Native database.")
        print(f"Firestore location: {database['locationId']}. Cloud Run: {region}.")
    gcloud("services", "enable", "run.googleapis.com", "cloudbuild.googleapis.com",
           "artifactregistry.googleapis.com", "iam.googleapis.com", "identitytoolkit.googleapis.com")
    services = gcloud("run", "services", "list", f"--region={region}", read=True)
    if apply:
        existing = next((item for item in services if item["metadata"]["name"] == SERVICE), None)
        if existing and not update:
            raise ValueError("Service already exists. Review it before passing --update.")
        if update and (not existing or existing["metadata"].get("labels", {}).get("todotimer") != "sync"):
            raise ValueError("No matching TodoTimerTXT service to update.")

    domain = f"@{project}.iam.gserviceaccount.com"
    runtime = "todotimer-runtime" + domain
    builder = "todotimer-builder" + domain
    accounts = gcloud("iam", "service-accounts", "list", read=True)
    names = {item["email"]: item.get("displayName") for item in accounts} if apply else {}
    roles = {runtime: ("datastore.user", "firebaseauth.viewer"), builder: ("run.builder",)}
    for identity in roles:
        name = identity.split("@")[0]
        if identity in names and names[identity] != f"TodoTimerTXT-{name}":
            raise ValueError(f"Service account name in use: {identity}. Check its ownership before proceeding.")
        if apply and update and identity not in names:
            raise ValueError(f"Expected an existing deployment identity: {identity}")
    options = []
    if not update:
        # Firebase ID tokens are verified by the API, not Cloud Run IAM.
        options.extend(["--no-invoker-iam-check", "--set-env-vars=TODOTIMER_PILOT_USAGE=1,"
                        f"TODOTIMER_FIREBASE_PROJECT={project}"])
        for identity, grants in roles.items():
            if identity not in names:
                name = identity.split("@")[0]
                gcloud("iam", "service-accounts", "create", name, f"--display-name=TodoTimerTXT-{name}")
            for role in grants:
                gcloud("projects", "add-iam-policy-binding", project, f"--member=serviceAccount:{identity}",
                       f"--role=roles/{role}", "--condition=None", "--format=none")

    # gcloud uploads the whole source directory before processing a Dockerfile.
    # Use a positive allowlist rather than relying on a developer's ignore files.
    with TemporaryDirectory() as directory:
        source = Path(directory)
        (source / "service").mkdir()
        for name in (*SOURCES, "service/Dockerfile"):
            path = ROOT / name
            if path.resolve() != path or not path.is_file():
                raise ValueError(f"Missing or linked deployment source: {name}")
            shutil.copyfile(path, source / ("Dockerfile" if name == "service/Dockerfile" else name))
        print("Build context:", " ".join((*SOURCES, "Dockerfile")))
        gcloud("run", "deploy", SERVICE, "--source=.", f"--region={region}",
               f"--service-account={runtime}", f"--build-service-account=projects/{project}/serviceAccounts/{builder}",
               "--cpu=1", "--memory=512Mi", "--concurrency=4", "--min=0", "--max=1",
               "--cpu-throttling", "--port=8080", "--timeout=60s", "--update-labels=todotimer=sync",
               *options, source=source)
    service = gcloud("run", "services", "describe", SERVICE, f"--region={region}", read=True)
    if apply:
        url = service["status"]["url"]
        target = urlsplit(url)
        if target.scheme != "https" or not target.hostname or not target.hostname.endswith(".run.app"):
            raise ValueError("Unexpected service URL. Verify the endpoint in Cloud Run.")
        probe = HTTPSConnection(target.hostname, timeout=60)
        try:
            probe.request("GET", "/v1/account")
            response = probe.getresponse()
            if response.status != 401 or json.loads(response.read(2048)) != {"error": "sign_in_required"}:
                raise ValueError("Expected the API to reject anonymous access. Check the revision before testing.")
        finally:
            probe.close()
        print(f"Anonymous probe rejected as expected. TODOTIMER_SERVICE_URL={url}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Dedicated Firebase project ID")
    parser.add_argument("--region", help="Cloud Run region")
    parser.add_argument("--lookup", action="store_true", help="Only check the Firestore location with gcloud")
    parser.add_argument("--apply", action="store_true", help="Enable APIs, grant roles and deploy (may incur charges)")
    parser.add_argument("--update", action="store_true", help="Update a previously deployed service, skipping IAM setup")
    options = parser.parse_args()
    try:
        deploy(**vars(options))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Deployment stopped. Check the last command before retrying.\n{error}\n")
