# 24. Claude can run through Amazon Bedrock, with the AWS role instead of a key

**Status:** accepted

## Context
The platform could use Claude only through Anthropic's own API. On AWS that means a key to store and replace, a second
bill, and a second company that receives client documents. Bedrock offers the same models inside the AWS account.

## Decision
* **It's a client setting:** `model: {provider: bedrock, name: us.anthropic.claude-haiku-5-5}`. The same adapter makes
  the call, so policy, validation, budgets, review, the fallback and the audit log apply unchanged.
* **No key.** The SDK signs each request with the role of the task it runs in. Tool workers get no AWS settings, so
  they can't ask for that role's credentials the usual way.
* **The usual Bedrock endpoint, `bedrock-runtime`.** AWS recommends it for new applications. Its newer one,
  `bedrock-mantle`, is closer to Anthropic's API, but on 2026-12-21 AWS listed Haiku 5.5 there only in GovCloud.
* **`us.` keeps requests in the United States** and costs 10% more than `global.`, which may run anywhere. Client
  documents are the reason to pay it.
* **The price has to be right.** Budgets are counted in dollars. Haiku's Bedrock price is filled in, and a client file
  that states less is refused. Any other model needs its prices written down.
* **A name for the wrong provider is refused** when the client is loaded, not on its first run.
* **Only named models.** In Terraform, `bedrock_models` lists what the app and the workers may call, without
  wildcards. It's empty by default, and then the permission doesn't exist.
* **Demo mode never uses a real model,** whatever a client's file says. Until now that relied on no demo client
  asking for one.

## Consequences
* **It hasn't called the real Bedrock.** The tests run the real SDK against a local stand-in. They show what's sent and
  how it's signed, not that AWS accepts it. The Terraform tests have the same limit.
* No client uses it yet, and AWS still runs in demo mode. It can be switched on with sign-in.
* An administrator of the account has to call the model once first, because that call accepts the offer on AWS
  Marketplace. The task roles can't do that.
* Requests go to Bedrock's public address, encrypted, from a task nothing can connect to. A private endpoint
  would cost extra and can be added without changing the app.
* If the environment holds a Bedrock API key, the SDK uses that instead of the role. The containers aren't given one.
