# One k3s node in the default VPC. No NAT gateway, no load balancer, no SSH.

data "aws_vpc" "default" {
  default = true
}

data "aws_ami" "ubuntu" {
  most_recent = true
  owners      = ["099720109477"] # Canonical
  filter {
    name   = "name"
    values = ["ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*"]
  }
}

resource "aws_security_group" "node" {
  name        = "opspilot"
  description = "HTTP and HTTPS in, everything out"
  vpc_id      = data.aws_vpc.default.id
}

# Port 80 only redirects to HTTPS and answers the Let's Encrypt challenge.
resource "aws_vpc_security_group_ingress_rule" "web" {
  for_each          = toset(["80", "443"])
  security_group_id = aws_security_group.node.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = each.value
  to_port           = each.value
}

resource "aws_vpc_security_group_egress_rule" "all" {
  security_group_id = aws_security_group.node.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

# Created before the instance, so that cloud-init knows the public hostname.
resource "aws_eip" "node" {
  domain = "vpc"
}

resource "aws_eip_association" "node" {
  allocation_id = aws_eip.node.id
  instance_id   = aws_instance.node.id
}

locals {
  host = "opspilot.${replace(aws_eip.node.public_ip, ".", "-")}.sslip.io"
}

resource "aws_instance" "node" {
  ami                    = data.aws_ami.ubuntu.id
  instance_type          = var.instance_type
  iam_instance_profile   = aws_iam_instance_profile.node.name
  vpc_security_group_ids = [aws_security_group.node.id]

  user_data = templatefile("${path.module}/cloud-init.yaml", {
    host    = local.host
    profile = var.profile
    region  = var.region
    repo    = var.github_repo
  })

  metadata_options {
    http_tokens                 = "required" # IMDSv2
    http_put_response_hop_limit = 1          # pods cannot reach the instance role
  }

  root_block_device {
    volume_type = "gp3"
    volume_size = 30
    encrypted   = true
  }

  tags = { Name = "opspilot" }

  lifecycle {
    ignore_changes = [ami, user_data] # a new Ubuntu image must not replace the node
  }
}
