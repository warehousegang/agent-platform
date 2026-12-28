"""The script that puts a merged version on AWS (ADR 0032), against a stand-in for the aws and docker commands."""

import importlib.util
import json

import pytest
import yaml

from agentplatform.demo import ROOT

spec = importlib.util.spec_from_file_location("release", ROOT / "infra" / "aws" / "release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)

ROLE = "arn:aws:iam::123456789012:role/switchyard-release"
STAFF = "alex@example.com"
IMAGE = "123456789012.dkr.ecr.us-east-1.amazonaws.com/switchyard:"


class FakeAws:
    """One cluster. `outcome` says how each service's next version turns out."""

    def __init__(self, services=("app", "worker"), images=("old",), **outcome):
        self.images, self.outcome, self.calls, self.tag = set(images), outcome, [], None
        self.definitions = {f"arn:{s}:1": self.definition(s) for s in services}
        self.services = {s: {"status": "ACTIVE", "taskDefinition": f"arn:{s}:1", "deployments": [
            {"taskDefinition": f"arn:{s}:1", "rolloutState": "COMPLETED"}]} for s in services}

    @staticmethod
    def definition(service):
        return {"family": service, "taskDefinitionArn": f"arn:{service}:1", "revision": 1, "status": "ACTIVE",
                "registeredBy": "someone", "cpu": "1024", "taskRoleArn": f"role-{service}",
                "containerDefinitions": [{"name": service, "image": IMAGE + "old", "environment": [
                    {"name": "PLATFORM_STAFF", "value": STAFF}]}]}

    def run(self, *command, stdin=None):
        if command[0] == "docker":
            self.calls.append(f"docker {command[1]}")
            if command[1] == "push":
                self.images.add(command[-1].removeprefix(IMAGE))
            return ""
        given = dict(zip(command[3::2], command[4::2], strict=False))
        self.calls.append(" ".join(command[2:3] + tuple(given[k] for k in ("--service",) if k in given)))
        out = getattr(self, command[2].replace("-", "_"))(given)
        return json.dumps(out)

    def describe_images(self, given):
        if given["--image-ids"].removeprefix("imageTag=") not in self.images:
            raise release.ReleaseFailed("aws ecr describe-images failed: (ImageNotFoundException)")

    def get_login_password(self, given):
        return "password"

    def describe_services(self, given):
        name = given["--services"]
        for d in self.services.get(name, {}).get("deployments", []):
            d["rolloutState"] = d.pop("next", d["rolloutState"])
        return {"services": [self.services[name]] if name in self.services else []}

    def describe_task_definition(self, given):
        return {"taskDefinition": self.definitions[given["--task-definition"]]}

    def register_task_definition(self, given):
        with open(given["--cli-input-json"].removeprefix("file://")) as f:
            new = json.load(f)
        arn = f"arn:{new['family']}:2"
        self.definitions[arn] = new
        return {"taskDefinition": {"taskDefinitionArn": arn}}

    def update_service(self, given):
        name, ours = given["--service"], given["--task-definition"]
        outcome = self.outcome.get(name, "COMPLETED")
        new = {"taskDefinition": ours, "rolloutState": "IN_PROGRESS", "next": outcome}
        self.services[name]["deployments"] = [] if outcome == "GONE" else [new]
        return {}

    def put_parameter(self, given):
        self.tag = given["--value"]


@pytest.fixture
def go(monkeypatch, capsys):
    def _go(cloud, tag="new"):
        monkeypatch.setattr(release, "run", cloud.run)
        monkeypatch.setattr(release, "sign_in", lambda role: role.split(":")[4])
        monkeypatch.setattr(release, "CHECK_EVERY", 0)
        release.release("local", tag, ROLE)

    _go.printed = lambda: capsys.readouterr().out
    return _go


def test_a_release_changes_the_image_and_nothing_else(go):
    cloud = FakeAws()
    go(cloud)
    for service in ("app", "worker"):
        new, old = cloud.definitions[f"arn:{service}:2"], FakeAws.definition(service)
        assert new.pop("containerDefinitions") == [old.pop("containerDefinitions")[0] | {"image": IMAGE + "new"}]
        assert new == {k: old[k] for k in ("family", "cpu", "taskRoleArn")}
    assert cloud.tag == "new"
    # the app first, because it brings the database up to date
    assert [c for c in cloud.calls if c.startswith("update")] == ["update-service app", "update-service worker"]
    assert STAFF not in go.printed()  # the log is public


@pytest.mark.parametrize("outcome", ["FAILED", "GONE"])
def test_a_version_that_cannot_start_is_not_written_down(go, outcome):
    cloud = FakeAws(app=outcome)
    with pytest.raises(release.ReleaseFailed, match="the last one is still running"):
        go(cloud)
    assert cloud.tag is None and "update-service worker" not in cloud.calls


def test_a_worker_that_cannot_start_fails_the_release(go):
    cloud = FakeAws(worker="FAILED")
    with pytest.raises(release.ReleaseFailed, match="worker"):
        go(cloud)
    assert cloud.tag == "new"  # the app does run on it


def test_an_old_release_can_be_run_again(go):
    cloud = FakeAws(images=("old", "older"))
    go(cloud, "older")
    assert not [c for c in cloud.calls if c.startswith("docker")] and cloud.tag == "older"


def test_no_workers_is_fine_but_no_app_is_not(go):
    cloud = FakeAws(services=("app",))
    go(cloud)
    assert cloud.tag == "new"
    with pytest.raises(release.ReleaseFailed, match="no app"):
        go(FakeAws(services=()))


def test_any_other_registry_error_stops_the_release(go, monkeypatch):
    cloud = FakeAws()

    def refused(given):
        raise release.ReleaseFailed("aws ecr describe-images failed: (AccessDeniedException)")

    cloud.describe_images = refused
    with pytest.raises(release.ReleaseFailed, match="AccessDenied"):
        go(cloud)
    assert not [c for c in cloud.calls if c.startswith("docker")]


def test_signing_in_hides_what_it_gets(monkeypatch, capsys):
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://github.example/token?v=1")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "asking")
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, "")  # put back afterwards

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def read(self, *n):
            return b'{"value": "proof"}'

    asked = []
    monkeypatch.setattr(release.urllib.request, "urlopen", lambda request, timeout: asked.append(request) or Answer())
    login = {"AccessKeyId": "key-id", "SecretAccessKey": "key", "SessionToken": "session"}
    monkeypatch.setattr(release, "run", lambda *command, stdin=None: json.dumps({"Credentials": login}))
    assert release.sign_in(ROLE) == "123456789012"
    assert asked[0].full_url.endswith("&audience=sts.amazonaws.com")
    printed = capsys.readouterr().out.splitlines()
    assert printed == [f"::add-mask::{x}" for x in ("123456789012", "proof", "key-id", "key", "session")]


def test_only_a_push_to_main_that_passed_can_release():
    jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
    job = jobs["release"]
    assert job["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert set(job["needs"]) == {"test", "terraform"}
    assert [name for name, j in jobs.items() if "id-token" in j.get("permissions", {})] == ["release"]
