"""Puts a built image on AWS and switches the app and the workers to it (ADR 0032). Run by GitHub after a merge.

    python infra/aws/release.py IMAGE TAG

IMAGE is the local image, TAG the name it gets in the registry. A tag that's already there is released as it is, so
running an old release again goes back to it. The repository is public, and so is everything this prints. It never
prints a task definition, because that names the staff.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

NAME = "switchyard"
REGION = "us-east-1"
CHECK_EVERY = 15
GIVE_UP_AFTER = 25 * 60
# What AWS adds when it shows a task definition, and doesn't take back
SHOWN_ONLY = {"taskDefinitionArn", "revision", "status", "requiresAttributes", "compatibilities", "registeredAt",
              "registeredBy", "deregisteredAt", "deleteRequestedAt"}


class ReleaseFailed(RuntimeError):
    pass


def run(*command: str, stdin: str | None = None) -> str:
    done = subprocess.run(command, input=stdin, capture_output=True, text=True)
    if done.returncode:
        raise ReleaseFailed(f"{' '.join(command[:3])} failed: {done.stderr.strip()[-600:]}")
    return done.stdout


def aws(*args: str) -> dict:
    out = run("aws", *args, "--region", REGION, "--output", "json")
    return json.loads(out) if out.strip() else {}


def sign_in(role: str) -> str:
    """Swaps GitHub's proof of which branch this is for a login of an hour. Returns the account's number."""
    account = role.split(":")[4]
    print(f"::add-mask::{account}")
    request = urllib.request.Request(
        os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=sts.amazonaws.com",
        headers={"Authorization": f"bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"})
    with urllib.request.urlopen(request, timeout=30) as answer:
        token = json.load(answer)["value"]
    print(f"::add-mask::{token}")
    login = aws("sts", "assume-role-with-web-identity", "--role-arn", role, "--role-session-name", "github-release",
                "--web-identity-token", token)["Credentials"]
    for setting, key in (("AWS_ACCESS_KEY_ID", "AccessKeyId"), ("AWS_SECRET_ACCESS_KEY", "SecretAccessKey"),
                         ("AWS_SESSION_TOKEN", "SessionToken")):
        print(f"::add-mask::{login[key]}")
        os.environ[setting] = login[key]
    return account


def push(image: str, tag: str, account: str) -> str:
    registry = f"{account}.dkr.ecr.{REGION}.amazonaws.com"
    target = f"{registry}/{NAME}:{tag}"
    try:
        aws("ecr", "describe-images", "--repository-name", NAME, "--image-ids", f"imageTag={tag}")
        print(f"{tag} is in the registry already")
        return target
    except ReleaseFailed as exc:
        if "ImageNotFoundException" not in str(exc):
            raise
    password = run("aws", "ecr", "get-login-password", "--region", REGION)
    run("docker", "login", "--username", "AWS", "--password-stdin", registry, stdin=password)
    run("docker", "tag", image, target)
    run("docker", "push", "--quiet", target)
    print(f"Pushed {tag}")
    return target


def _service(name: str) -> dict | None:
    found = aws("ecs", "describe-services", "--cluster", NAME, "--services", name)["services"]
    return next((s for s in found if s["status"] == "ACTIVE"), None)


def switch(service: str, image: str) -> bool:
    """Moves one service to the image and waits until the old copies are gone. False if there's no such service."""
    now = _service(service)
    if now is None:
        print(f"{service}: not in use")
        return False
    shown = aws("ecs", "describe-task-definition", "--task-definition", now["taskDefinition"])["taskDefinition"]
    new = {k: v for k, v in shown.items() if k not in SHOWN_ONLY}
    [container] = new["containerDefinitions"]
    container["image"] = image
    with tempfile.NamedTemporaryFile("w", suffix=".json") as file:
        json.dump(new, file)
        file.flush()
        ours = aws("ecs", "register-task-definition", "--cli-input-json", f"file://{file.name}")
    ours = ours["taskDefinition"]["taskDefinitionArn"]
    aws("ecs", "update-service", "--cluster", NAME, "--service", service, "--task-definition", ours)
    print(f"{service}: starting the new version")

    deadline = time.monotonic() + GIVE_UP_AFTER
    while time.monotonic() < deadline:
        time.sleep(CHECK_EVERY)
        now = _service(service) or {"deployments": []}
        state = next((d.get("rolloutState") for d in now["deployments"] if d["taskDefinition"] == ours), "FAILED")
        if state == "FAILED":  # AWS has gone back to the last version by itself
            raise ReleaseFailed(f"{service}: the new version didn't start, so the last one is still running")
        if state == "COMPLETED":
            print(f"{service}: done")
            return True
    raise ReleaseFailed(f"{service}: still not finished after {GIVE_UP_AFTER // 60} minutes")


def release(image: str, tag: str, role: str) -> None:
    target = push(image, tag, sign_in(role))
    if not switch("app", target):
        raise ReleaseFailed("there's no app to update")
    # Only a version that runs is written down, because the next terraform apply uses what's written here.
    aws("ssm", "put-parameter", "--name", f"/{NAME}/image-tag", "--value", tag, "--overwrite")
    switch("worker", target)  # after the app, which brings the database up to date
    print(f"Released {tag}")


if __name__ == "__main__":
    try:
        release(sys.argv[1], sys.argv[2], os.environ["AWS_RELEASE_ROLE"])
    except ReleaseFailed as exc:
        sys.exit(f"::error::{exc}")
