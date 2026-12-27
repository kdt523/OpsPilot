# AWS deployment

One EC2 instance with k3s, reachable only on ports 80 and 443. There is no SSH: use Session Manager.
Terraform keeps its state in the local file `terraform.tfstate` (git-ignored). Do not lose it.

**Cost.** Check *Billing → Free Tier* first; what is free depends on when the account was created.
A `t3.medium`, its 30 GB disk and the public IPv4 address cost money outside the free allowance.
Run `terraform destroy` when you are done.

## 1. Create the stack

```bash
cd deploy/terraform
terraform init
terraform apply -var budget_email=you@example.com   # -var instance_type=... -var profile=cloud-lite
```

If the account already has the GitHub OIDC provider, import it instead of creating it:
`terraform import aws_iam_openid_connect_provider.github <arn>`.

## 2. Set the secrets

Required: `GEMINI_API_KEY`, `WEBHOOK_TOKEN`, `BASIC_AUTH_HTPASSWD`. Optional: `SLACK_BOT_TOKEN`,
`SLACK_APP_TOKEN`, `GITHUB_TOKEN`, `GRAFANA_ADMIN_PASSWORD` (random when unset).

```bash
put() { aws ssm put-parameter --name "/opspilot/$1" --type SecureString --overwrite --value "$2"; }
put WEBHOOK_TOKEN "$(openssl rand -hex 24)"
put BASIC_AUTH_HTPASSWD "$(htpasswd -nbB admin 'a long password')"
read -rs KEY && put GEMINI_API_KEY "$KEY"
```

## 3. Connect GitHub Actions

Repository variables, from `terraform output`: `AWS_DEPLOY_ROLE_ARN`, `AWS_INSTANCE_ID`,
`AWS_REGION`, `OPSPILOT_HOST` (without `https://`). Repository secret: `OPSPILOT_BASIC_AUTH`
(`admin:password`) for the smoke check. `deploy.yml` does not deploy until `AWS_DEPLOY_ROLE_ARN`
is set. Then make the four GHCR packages public, or the node cannot pull them.

Every push to `main` that passes CI is deployed. By hand, in a Session Manager shell:
`sudo /opt/opspilot/deploy.sh <full git sha>`; the log is `/var/log/opspilot-deploy.log`.
