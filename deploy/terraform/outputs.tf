output "public_ip" {
  value = aws_eip.node.public_ip
}

output "url" {
  description = "Dashboard; set the host as repository variable OPSPILOT_HOST."
  value       = "https://${local.host}"
}

output "instance_id" {
  description = "Repository variable AWS_INSTANCE_ID."
  value       = aws_instance.node.id
}

output "deploy_role_arn" {
  description = "Repository variable AWS_DEPLOY_ROLE_ARN."
  value       = aws_iam_role.deploy.arn
}
