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

A new version is steps 4 and 5 again. If it can't start, ECS goes back to the last one.

## Queue and workers

`workers = 1` in `terraform.tfvars` adds a queue and one worker that runs the agents
([ADR 0023](../../docs/adr/0023-queue-and-workers.md)), for about $18 a month each. It needs an `image_tag` built after
the worker was added. In demo mode the site accepts no documents, so leave it at 0 until that's off.

## Claude on Bedrock

`bedrock_models = ["us.anthropic.claude-haiku-5-5"]` in `terraform.tfvars` lets the agents use that model, with no key
([ADR 0024](../../docs/adr/0024-claude-through-bedrock.md)). A client uses it when its file says `provider: bedrock`.
In demo mode none do. Tokens are billed on the AWS account.

First, call the model once yourself as an administrator, for example in the Bedrock console's playground. That accepts
the offer on AWS Marketplace, which the app isn't allowed to do. It can take 15 minutes to work after that.

## The state file

The state stays on your machine in `terraform.tfstate`, which git ignores. It holds no passwords, but keep it:
without it Terraform can't update or delete what it made.

## Delete it

`terraform destroy` removes everything, including the database and its data. CloudFront makes this slow. Check the
bill a day later.
