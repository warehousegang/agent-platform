# 36. An admin approves a tool on the site

**Status:** accepted

## Context
[ADR 0008](0008-connector-promotion.md) moves a tool from experimental to stable with a command that needs the live
database, a second database for the contract tests, and a reviewer's name that anyone can type. On AWS nobody can reach
the database from outside, and the running image has no tests in it. So no tool could be approved there.

## Decision
* **An admin's page, `/admin/tools`,** shows each experimental tool with the four checks from ADR 0008. The Approve button
  appears when all four pass, and approving runs them again.
* **The reviewer is who signed in** through the staff provider. No name is typed, so whoever built the tool can't approve
  it under another name.
* **GitHub's tests are the contract tests.** The release job starts only after the whole suite passed on that commit, and
  it writes the commit into the image. The contract check reads that. An image built by hand has none, so nothing can be
  approved on it.
* **Code that changed after its review is marked** in the list of building blocks. It stays approved, because its new
  version passed the same tests and a pull request.

The command stays for a database on the engineer's own computer. The record is the same one for both.

## Consequences
* A person who can start a build with their own AWS access could write any commit into an image. That is someone who
  could already change the app itself.
* Approving changes the tool's status and what engineers are told about it. It doesn't switch the tool on for anyone.
* The only experimental tool today, the HubSpot one, is used by no client on AWS, so the page rightly refuses it.
* An approval still can't be taken back.
