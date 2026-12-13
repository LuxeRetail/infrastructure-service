terraform {
  required_version = ">= 1.6.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.70"
    }
  }

  # Deliberately no remote backend: this stack is a single-host demo and the
  # state only needs to live on the operator machine. Do not commit state.
  backend "local" {}
}

provider "aws" {
  region = var.aws_region

  default_tags {
    tags = local.tags
  }
}

locals {
  tags = merge({
    Project     = var.project
    Environment = var.environment
    ManagedBy   = "terraform"
    Stack       = "ec2-compose"
  }, var.extra_tags)

  scheme = var.domain_name != "" ? "https" : "http"
  url    = var.domain_name != "" ? "https://${var.domain_name}" : "http://${aws_eip.app.public_ip}"
}
