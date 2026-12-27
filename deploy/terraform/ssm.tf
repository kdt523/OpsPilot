# Terraform only creates the parameters. Set the values with the AWS CLI (see README.md); they are
# ignored here and never reach the state file.
resource "aws_ssm_parameter" "secret" {
  for_each = toset([
    "GEMINI_API_KEY",
    "WEBHOOK_TOKEN",
    "BASIC_AUTH_HTPASSWD",
    "GRAFANA_ADMIN_PASSWORD",
    "SLACK_BOT_TOKEN",
    "SLACK_APP_TOKEN",
    "GITHUB_TOKEN",
  ])
  name  = "/opspilot/${each.value}"
  type  = "SecureString"
  value = "unset"

  lifecycle {
    ignore_changes = [value]
  }
}
