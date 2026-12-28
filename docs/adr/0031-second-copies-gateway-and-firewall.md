# 31. Second copies, a NAT gateway and a web firewall on AWS

**Status:** accepted. All four turned on in AWS on 2026-12-27.

## Context
The first version on AWS ([ADR 0020](0020-aws-first-slice.md)) was the cheapest that was safe: one copy of the app, one
database, a public address on the app for outgoing calls, and no web firewall. The site now holds clients' documents, so
losing a zone, or a flood of requests, matters more than it did for a demo.

## Decision
Four settings in `infra/aws`, each off by default. Any of them can be turned off again without losing data.

| Setting | What it adds | What it's for |
|---|---|---|
| `app_copies = 2` | A second copy of the web app, in the other zone | One can fail while the other answers |
| `standby_database = true` | A copy of the database in the other zone, always up to date | AWS switches to it by itself, usually in one to two minutes |
| `nat_gateway = true` | Private subnets for the app and the workers, with one shared way out | No machine of ours has a public address |
| `firewall = true` | AWS WAF on CloudFront: AWS's lists of bad addresses, common attacks and known bad inputs, and at most 2,000 requests in 5 minutes from one address | Known attacks and floods stop before they reach us |

* **Copies that start together take turns.** Every start brings the database's schema up to date. Two at once failed every
  time we tried it (8 of 8), on an empty database and on one in use. A Postgres lock now covers that part of the start.
  It ends with its connection, so a copy that dies while starting doesn't hold up the next.
* **More than one copy only outside demo mode.** The demo counts visitors' runs in memory, and Terraform refuses the
  combination.
* **One gateway, not one in each zone.** A second would double its price. If the gateway's zone fails, the site still
  answers from the other one, but Claude, SQS and identity providers can't be reached until it's back.
* **The database and the load balancer still have no way out at all.** They keep their own subnets.
* **The firewall doesn't judge documents.** AWS's rules block a request over 8 KB, or with text that looks like an attack,
  and a client's document can be both. Those rules only count. They still block in addresses, cookies and headers.
  AWS's rules for known bad inputs, such as Log4j, do still read the first part of a request and could refuse a document
  about them.
* **Incoming email skips AWS's lists, not the limit.** Our own function delivers it from an address that AWS shares among
  customers. The app takes nothing there without a signature.
* **The firewall is an extra layer.** None of the platform's guarantees rests on it.

## Consequences
* About $80 a month more for all four, at list prices with a whole CPU for each copy: gateway $37 with its address, second
  app copy $29, standby $14, firewall $9 (about $7 from February 2027, when AWS changes how it charges). The app and a worker
  no longer need a public address, which saves $4 for each.
* Turning the gateway on or off starts new copies of the app. Turning it off cuts the old ones' outgoing calls for the
  minute or two before they stop.
* There's still one region, and one copy of the worker unless `workers` is raised.
* No alarm says that one of two copies is missing. `app-down` rings only when there are none.
* The firewall's own request log is off, because it costs extra. AWS keeps samples of requests for three hours.
* **Checked on real AWS:** one apply added all four, and afterwards a person signed in through the firewall and a document
  reached Claude through the gateway.
* **Checked only elsewhere:** the shared start, against a real Postgres. Losing a zone, a switch to the standby database
  and an actual attack on the firewall haven't been tried.
