data "aws_caller_identity" "current" {}

data "aws_ssm_parameter" "al2023" {
  name = var.instance_arch == "arm64" ? "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-arm64" : "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
}

resource "aws_iam_role" "instance" {
  name = "${var.project}-${var.environment}-ec2-compose"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })

  tags = { Name = "${var.project}-${var.environment}-ec2-compose" }
}

# Session Manager gives shell access without opening port 22 or managing keys.
resource "aws_iam_role_policy_attachment" "ssm" {
  role       = aws_iam_role.instance.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "instance" {
  name = "${var.project}-${var.environment}-ec2-compose"
  role = aws_iam_role.instance.name
}

resource "aws_instance" "app" {
  ami                    = data.aws_ssm_parameter.al2023.value
  instance_type          = var.instance_type
  subnet_id              = aws_subnet.public.id
  vpc_security_group_ids = [aws_security_group.app.id]
  iam_instance_profile   = aws_iam_instance_profile.instance.name
  key_name               = var.key_name != "" ? var.key_name : null

  user_data = base64encode(
    replace(
      replace(
        replace(
          replace(
            file("${path.module}/../deploy/ec2/bootstrap.sh"),
            "@ORG@", var.github_org
          ),
          "@BRANCH@", var.repo_branch
        ),
        "@DOMAIN@", var.domain_name
      ),
      "@ACME_EMAIL@", var.acme_email
    )
  )

  # Re-running bootstrap is an explicit operator action over SSM. Replacing the
  # instance whenever the script changes would silently destroy the data volumes.
  user_data_replace_on_change = false

  root_block_device {
    volume_size           = var.volume_size
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  metadata_options {
    http_endpoint               = "enabled"
    http_tokens                 = "required"
    http_put_response_hop_limit = 2
  }

  tags = { Name = "${var.project}-${var.environment}-app" }

  lifecycle {
    # The AMI id resolves through SSM and moves whenever Amazon publishes a new
    # build. Keep the running instance on the image it was created with.
    ignore_changes = [ami]
  }
}

resource "aws_eip" "app" {
  domain = "vpc"

  tags = { Name = "${var.project}-${var.environment}-app" }
}

resource "aws_eip_association" "app" {
  instance_id   = aws_instance.app.id
  allocation_id = aws_eip.app.id
}
