# 20. The public demo on AWS, as Terraform

**Status:** accepted. First created in AWS on 2026-12-26.

## Context
The demo runs on Railway (ADR 0005). A client would expect this platform inside AWS, so we want the same image running
there, for a small monthly bill, without changing Railway or loosening any guarantee.

## Decision
* **One small copy of each thing:** the app on ECS Fargate, RDS Postgres 16, Secrets Manager, CloudWatch logs and
  alarms. It's all in `infra/aws`, and it's the image Railway runs.
* **CloudFront in front, with a private load balancer.** The load balancer alone would need a domain and a certificate
  before it could serve HTTPS, and session cookies mustn't travel without it. CloudFront comes with an HTTPS address
  and reaches the load balancer inside the VPC, so the load balancer has no public address.
* **The app has to know it's behind a proxy.** The last hop is plain http, so `PLATFORM_PUBLIC_URL` now decides
  whether cookies are marked secure. The demo's per-visitor cap uses the address header CloudFront sets
  (`VISITOR_ADDRESS_HEADER`), because a visitor can write their own `X-Forwarded-For`.
* **No NAT gateway** (now a setting, [ADR 0031](0031-second-copies-gateway-and-firewall.md)). It would cost about $33 a month. The app has a public address for outgoing calls instead, and its
  security group lets in only the load balancer.
* **Row-level security on RDS.** The RDS master user isn't a superuser. It owns the schema, creates `app_runtime`, and
  the app still refuses to start if `app_runtime` could bypass row-level security.
* **Passwords never reach the Terraform state.** They're made during the apply, go to Secrets Manager and RDS through
  write-only arguments, and ECS hands them to the container. RDS's own password rotation is off, because the app reads
  its password once, at the start. Raising `secrets_version` replaces them all and restarts the app.
* **Verified TLS to the database,** in the app and in every tool worker, using Amazon's public certificate bundle in `db/`.
* **Demo mode is fixed in the code, not a setting.** The site is public, so it stays offline with its write API closed.

## Consequences
* About $52 a month in us-east-1 left running: load balancer $17, Fargate $14, database $14, public address $4,
  secrets, logs and alarms $3. It's an estimate from list prices, not a bill. A budget emails at 80% of $75.
* One copy means a few minutes offline if a zone or the database fails. The app's own updates overlap, so they don't.
* CloudFront's free address accepts older TLS versions. A custom domain would fix that.
* The app holds the owner's login as well as its own, as on Railway. Splitting the control plane out is separate work.
* The visitor cap and the daily cap are still in memory, so they'd have to move before a second copy of the demo.
* Deleting everything is one command, and it deletes the database too. That's right for invented data only.
* **Not built:** SQS, sign-in through a real identity provider, separate AWS accounts, email intake, a firewall (WAF).
* **Checked on real AWS:** the first apply made all 51 resources, and the app started on Fargate against RDS. It only
  starts if `app_runtime` can't bypass row-level security there and the database's certificate checks out.
* **Checked only elsewhere:** the network rules, by Terraform tests against a stand-in for AWS. The isolation tests ran
  on Postgres 16 with an owner limited like an RDS master user, not on RDS. The alarms, a rollback, replacing the
  passwords and deleting everything haven't been tried. The cost is still an estimate, not a bill.
