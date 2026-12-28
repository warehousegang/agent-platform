# 32. Releases from GitHub, and a record of changes to the AWS account

**Status:** accepted. Both turned on in AWS on 2026-12-27.

## Context
Every new version was built on a laptop and released with `terraform apply` ([ADR 0020](0020-aws-first-slice.md)). That's
slow, easy to get wrong, and nothing ties what runs to what passed the tests. Nor was there a lasting record of who
changed what in the AWS account.

## Decision
* **A merge to main releases it.** The CI job `release` waits for the tests, the eval gate and the Terraform tests, then
  builds the image, pushes it and moves the app and the workers to it. Reviewing and merging is the approval.
* **No AWS key is stored in GitHub.** GitHub signs a statement of which repository and branch a job runs for, and AWS swaps
  it for a login of one hour. AWS accepts exactly one statement: this repository's main branch. It includes GitHub's numbers
  for the owner and the repository, so someone who takes over an abandoned name gets nothing.
* **The role can release and little else.** It can push images to our registry, move our two services to a new version with
  the roles they already have, and write down the version. It can't read a secret, the database or clients' email itself.
* **Terraform stays on the laptop.** Letting GitHub run it would mean giving GitHub nearly full control of the account.
* **The release writes its version to a parameter that Terraform reads,** so the next apply keeps it. It's written only once
  the app runs on it.
* **The app goes first, then the workers,** because the app brings the database up to date when it starts. If a version
  can't start, ECS goes back by itself, the job fails and says so.
* **`audit_trail` turns on CloudTrail** for every region. The records go to their own bucket for a year, only our trail may
  write there, and AWS can show whether one was changed. Terraform won't delete the bucket while it holds records.

## Consequences
* **Whoever can merge to main can run code as the app,** with the app's secrets and data. That was true before, but a person
  on the laptop stood in between. So main now takes only pull requests with passing tests, by a rule on GitHub.
* The repository is public, and so are the job's logs. The script hides the account's number and prints no settings.
* A version that needs a Terraform change still needs an apply, before the merge.
* If only the workers fail to start, the app stays on the new version and they stay on the last. The job is red until
  that's fixed.
* The record covers changes to AWS, not reads of files in S3 or anything inside the platform, which has its own audit log.
  An administrator of the account can still turn it off. Only a separate AWS account would prevent that.
* **Not built:** a login for each engineer (IAM Identity Center), separate accounts, and deeper scans of each version.
* **Checked:** the permissions and settings against a stand-in for AWS, and the release script against a stand-in for its
  commands. The first real one ran on 2026-12-27 and moved both the app and the worker, in about nine minutes. Going
  back after a version that fails has only been tried with stand-ins.
