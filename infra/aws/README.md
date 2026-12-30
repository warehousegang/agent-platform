# switchyard on AWS

The public demo on Fargate and RDS. The reasons, the cost and what isn't verified are in
[ADR 0020](../../docs/adr/0020-aws-first-slice.md). **Applying this creates resources that cost about $52 a month.**

## Check it, without an AWS account

```bash
terraform init -backend=false && terraform validate && terraform test
```

The tests need Terraform 1.17. Creating it also works on 1.14, with the `init` command below.

## Create it

You need Terraform 1.14 or later, Docker, and the AWS CLI 2.32 or later.

0. Sign in with `aws login --profile switchyard`, then `export AWS_PROFILE=switchyard`. It lasts up to 12 hours.
1. Copy `terraform.tfvars.example` to `terraform.tfvars` and fill in the account id and email.
2. `terraform init -test-directory=none`, then `terraform apply`. Read the plan before you say yes. Billing starts here. It makes everything
   but starts no app, because there's no image yet.
3. Click the link in the email from AWS, or the alarms go nowhere.
4. Build and push the image, from the root of the repo:

   ```bash
   REPO=$(terraform -chdir=infra/aws output -raw image_repository)
   TAG=$(git rev-parse --short HEAD)
   aws ecr get-login-password --region us-east-1 | docker login --username AWS --password-stdin "${REPO%%/*}"
   docker build --platform linux/arm64 -t "$REPO:$TAG" . && docker push "$REPO:$TAG"
   ```
5. Set `image_tag` in `terraform.tfvars` to that tag and `terraform apply` again. The first start takes a few minutes,
   because it fills the database and runs the evals. Until then the site
   shows a 502 and the log is empty. Then open the address `terraform output url` prints.

A new version is steps 4 and 5 again, unless GitHub does it (below). If it can't start, ECS goes back to the last one.

## Releases from GitHub

After this, merging a pull request releases it, once the tests pass on main
([ADR 0032](../../docs/adr/0032-releases-from-github.md)). It costs nothing. Set it up when a version is already running:

1. Get GitHub's numbers for the owner and the repository, and put them in `terraform.tfvars`:

   ```bash
   gh api repos/OWNER/NAME --jq '"release_from = \"\(.owner.login)@\(.owner.id)/\(.name)@\(.id)\""'
   ```
2. `terraform apply`, then `terraform output -raw release_role`.
   An account can have only one connection to GitHub. If the apply says it already exists, use that one and apply again:
   `terraform import 'aws_iam_openid_connect_provider.github[0]' arn:aws:iam::ACCOUNT:oidc-provider/token.actions.githubusercontent.com`
3. In the repository's settings, under Secrets and variables, Actions, add a secret named `AWS_RELEASE_ROLE` with that value.

From then on GitHub decides the version, and `image_tag` is ignored. Changes to the Terraform itself still need your own
`terraform apply`, and if a new version needs one, do it before you merge. Don't apply while a release is running.

**To go back to an older version,** open its run on the Actions page and run the `release` job again. The registry keeps the
last ten. The database isn't taken back, and the next merge releases the newest version again.

**To stop releases,** delete the secret. To go back to releasing by hand, set `image_tag` to the version that's running,
remove `release_from` and apply.

## Clients' settings in GitHub

A private repository can hold clients' settings and their own tests
([ADR 0035](../../docs/adr/0035-client-settings-in-github.md)). It costs nothing on AWS. The site has to be real first.

1. Get GitHub's numbers for that repository, put them in `terraform.tfvars`, and `terraform apply`:

   ```bash
   gh api repos/OWNER/CLIENTS --jq '"clients_repo = \"\(.owner.login)@\(.owner.id)/\(.name)@\(.id)\""'
   ```
2. In that repository, add `.github/workflows/clients.yml`:

   ```yaml
   name: clients
   on:
     pull_request:
     push:
       branches: [main]
   permissions:
     contents: read
     id-token: write     # lets GitHub sign who this job is. There is no password
   concurrency:
     group: clients-${{ github.ref }}
   jobs:
     clients:
       runs-on: ubuntu-latest
       timeout-minutes: 60
       steps:
         - uses: actions/checkout@v4
         - uses: actions/setup-python@v5
           with:
             python-version: "3.12"
         - run: pip install "git+https://github.com/OWNER/NAME"
         - run: agentplatform live repo https://YOUR-SITE ${{ github.event_name == 'push' && '--save' || '' }}
   ```
3. Fetch a client into it with `agentplatform live pull CLIENT --dir .`, and open a pull request with that file unchanged.

## Who changed what in AWS

`audit_trail = true` in `terraform.tfvars` records every change to the AWS account, in every region, for a year. Expect
a few cents a month: AWS doesn't charge for the first such record, only for keeping it. Find a change in the console under
CloudTrail, Event history, which goes back 90 days, or in the `switchyard-audit-...` bucket for older ones.

Turning it off, or `terraform destroy`, stops at that bucket until you empty it yourself. That's deliberate.

## AWS logins for engineers

People sign in to AWS through the staff provider and get an hour at a time: engineers can look at logs and health, admins
can change things ([ADR 0037](../../docs/adr/0037-short-lived-aws-logins.md)). It costs nothing. AWS's own guide, with
pictures, is [here](https://docs.aws.amazon.com/singlesignon/latest/userguide/gs-okta.html).

1. In the AWS console, in the region the site runs in, open IAM Identity Center and choose Enable, with a single region.
   This makes the account the head of a new organization. If the account is on AWS's free plan, that ends the plan and its credits.
   If it's already on, look under Settings, Identity source: step 4 replaces whatever provider is there.
2. In Okta, make three groups: `aws-access` with everyone who gets a login, `aws-engineers`, and `aws-admins`. Everyone
   needs a first name, last name and display name.
3. In Okta, add the app "AWS IAM Identity Center" from the catalog. On its Sign On tab, save the IdP metadata as a file.
4. In Identity Center, under Settings, Actions, Change identity source, choose an external provider and give it that file.
   Copy its ACS URL and issuer URL into the Okta app's Advanced Sign-on Settings.
5. In Identity Center's settings, enable automatic provisioning. Copy the endpoint and the token straight into the Okta
   app's Provisioning tab and nowhere else: the token can add people. Then, under
   To App, turn on creating, updating and deactivating users.
6. In the Okta app, assign `aws-access`, and under Push Groups push `aws-engineers` and `aws-admins`. The group that's
   assigned and the groups that are pushed have to be different ones.
7. In `terraform.tfvars`, then `terraform apply`:

   ```hcl
   aws_logins = { engineers = "aws-engineers", admins = "aws-admins" }
   ```

Sign in at the dual-stack access portal address on Identity Center's dashboard, and click a level there before opening any
other AWS page. On the command line, use `aws configure sso`. Two errors we met: "User is not assigned to this application"
means the person isn't in `aws-access`, and Okta's "Bad SAML request" came from opening the IPv4-only portal address,
most likely because Okta had the dual-stack ACS URL.

To take someone's access away, remove them from the pushed group first and then from `aws-access`. A login that's already
open ends within the hour.

The token lasts a year. Make a new one before then, or changes in Okta stop reaching AWS.

## A bigger server

`app_cpu = 1024` in `terraform.tfvars` gives the web app a whole CPU and 2 GB instead of half and 1 GB, for about $14 a
month more. Client tests started from the site run on it, one at a time
([ADR 0030](../../docs/adr/0030-client-tests-take-turns.md)).

## Second copies, a private network and a firewall

Four settings in `terraform.tfvars`, all off unless you set them ([ADR 0031](../../docs/adr/0031-second-copies-gateway-and-firewall.md)).
Prices are estimates per month from list prices.

```hcl
firewall         = true # about $9, and $7 from February 2027
nat_gateway      = true # about $37, less $4 for each public address it replaces
app_copies       = 2    # about $29 with app_cpu = 1024, or $14 with 512. Needs `staff`
standby_database = true # about $14
```

`app_copies` needs an `image_tag` built after this was added: in older images, copies that start together fail. Raise
`monthly_budget_usd` too, or the budget warns every month. To save money later, take a line out and apply again. No data
is lost. AWS needs 10 minutes or more to add or remove the standby, and the site stays up meanwhile.

If the firewall refuses something it shouldn't, the visitor sees a 403 from CloudFront. The WAF page in the console, under
Global (CloudFront), shows which rule it was for three hours.

## Queue and workers

`workers = 1` in `terraform.tfvars` adds a queue and one worker that runs the agents
([ADR 0023](../../docs/adr/0023-queue-and-workers.md)), for about $18 a month each. It needs an `image_tag` built after
the worker was added. In demo mode the site accepts no documents, so leave it at 0 until that's off.

## Claude on Bedrock

`bedrock_models = ["us.anthropic.claude-haiku-5-5"]` in `terraform.tfvars` lets the agents use that model, with no key
([ADR 0024](../../docs/adr/0024-claude-through-bedrock.md)). A client uses it when its file says `provider: bedrock`,
or when an engineer clicks **Test and switch to Claude** on its page, which offers the first model in the list
([ADR 0027](../../docs/adr/0027-moving-a-client-to-claude.md)).
In demo mode none do. Tokens are billed on the AWS account.

First, call the model once yourself as an administrator, for example in the Bedrock console's playground. That accepts
the offer on AWS Marketplace, which the app isn't allowed to do. It can take 15 minutes to work after that.

## From demo to real, with Okta

Setting `staff` in `terraform.tfvars` ends demo mode ([ADR 0025](../../docs/adr/0025-staff-sign-in.md)). No Okta secret is
needed. `SITE` is what `terraform output -raw url` prints.

1. In Okta: Applications, Create App Integration, **OIDC**, **Web Application**. Sign-in redirect URI:
   `SITE/sso/callback`. Assign it only to the people who run the platform.
2. Copy the client ID, and add this to `terraform.tfvars`:

   ```hcl
   staff = {
     issuer    = "https://your-org.okta.com" # exactly as Okta writes it, with no slash at the end
     client_id = "0oa..."
     people    = [{ id = "alex", email = "alex@example.com", roles = ["fde", "platform_admin"] }]
   }
   ```
3. The demo's invented clients can't be removed from its database, so start with an empty one. **This deletes the demo's
   data:** `terraform apply -replace=aws_db_instance.main`. Read the plan first.
4. When the new version is up, go back to the app's General tab in Okta. The order matters:
   1. In **Public keys**, choose **Use a URL to fetch keys dynamically**, give it `SITE/sso/keys`, save, and reload the page.
   2. In **Client Credentials**, choose **Public key / Private key**, tick **Require PKCE**, save, and reload.

   The other way round, Okta goes back to **Client secret** without a clear error, and signing in says the provider didn't
   accept it. The app's log then has Okta's reason.
5. Open `SITE/login` and choose the staff sign-in.

## A client's own Okta

The client makes the same kind of app in their Okta (steps 1 and 4 above), and then:

1. Under Directory, Groups, they make a group for managers and one for staff, put people in them, and assign both groups to
   the app.
2. On the app's **Sign On** tab, under Token claims, **Show legacy configuration**, Group Claims: type **Filter**, name
   `groups`, and a rule that matches those groups, such as **Starts with** `switchyard-`.
3. An engineer enters the address, client ID and group names under **Staff sign-in** on the client's page, and an admin
   approves it on Portfolio ([ADR 0026](../../docs/adr/0026-connecting-a-clients-sign-in.md)).
4. Their staff sign in at `SITE/login` with the company ID.

## The site's own address

`site_domain = "app.example.com"` in `terraform.tfvars`, in two steps. It costs nothing extra.

**Do this before anyone makes a passkey.** A passkey works only at the address it was made at
([ADR 0029](../../docs/adr/0029-passkeys.md)), so everyone would need a new link afterwards.

1. `terraform apply` makes the certificate. `terraform output site_dns_records` prints two CNAME records. Add both where
   the domain's DNS is managed, and change nothing that's already there.
2. AWS issues the certificate, usually within the hour. The Certificate Manager page in the console, in us-east-1, then
   says "Issued".
3. Add `site_domain_live = true` and apply again. Before that, add `https://app.example.com/sso/callback` to each
   identity provider's redirect addresses and change its key address to `https://app.example.com/sso/keys`.

The CloudFront address still opens the site, but nobody can sign in there any more.

## Documents by email

`mail_domain = "mail.example.com"` in `terraform.tfvars` lets clients take documents by email
([ADR 0028](../../docs/adr/0028-documents-by-email.md)). It costs next to nothing: AWS charges $0.10 for 1,000 emails,
and $0.40 a month for the key. It needs `staff`, and an `image_tag` built after email was added.

**Use a subdomain that gets no mail today.** On the domain itself it would take over all of its mail.

1. `terraform init -test-directory=none` again, because this part uses one more provider. Then `terraform apply`.
2. `terraform output mail_dns_records` prints one MX and three CNAME records. Add them where the domain's DNS is managed.
   Change nothing that's already there. AWS usually sees them within the hour.
3. A manager at the client opens **Documents**, then **Email settings**, and turns it on. That shows the address.

PDF and Word attachments need both halves: a version of the app that reads them, and `terraform apply` for the function
that sends them along. Release the app first. An older app refuses mail that brings files, and the queue tries again
later.

An account has one active set of SES receipt rules in each region, and this makes ours the active one.

## The state file

The state stays on your machine in `terraform.tfstate`, which git ignores. It holds no passwords, but keep it:
without it Terraform can't update or delete what it made.

## Delete it

`terraform destroy` removes everything, including the database and its data. CloudFront makes this slow. Check the
bill a day later.
