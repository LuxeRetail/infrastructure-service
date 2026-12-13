variable "project" {
  description = "Name prefix for every resource."
  type        = string
  default     = "luxeretail"
}

variable "environment" {
  description = "Deployment environment. Keep it short; it is part of resource names."
  type        = string
  default     = "demo"
}

variable "aws_region" {
  description = "AWS region. ap-south-1 (Mumbai) is the closest low-latency region to Sri Lanka."
  type        = string
  default     = "ap-south-1"
}

variable "instance_type" {
  description = <<-EOT
    EC2 instance type. The full stack (7 JVMs, Next.js, 4 DynamoDB Local
    containers, Postgres and ElasticMQ) needs at least 8 GiB of RAM for the
    first image build. t4g.large is the cheapest ARM option; use t3.large with
    instance_arch = "x86_64" if ARM is unavailable in your account.
  EOT
  type        = string
  default     = "t4g.large"
}

variable "instance_arch" {
  description = "CPU architecture of instance_type: arm64 (Graviton) or x86_64 (Intel/AMD)."
  type        = string
  default     = "arm64"

  validation {
    condition     = contains(["arm64", "x86_64"], var.instance_arch)
    error_message = "instance_arch must be arm64 or x86_64."
  }
}

variable "volume_size" {
  description = "Root EBS volume size in GiB. Maven and Docker need room for the build."
  type        = number
  default     = 40

  validation {
    condition     = var.volume_size >= 20 && var.volume_size <= 200
    error_message = "volume_size must be between 20 and 200 GiB."
  }
}

variable "domain_name" {
  description = "Optional public hostname for the storefront, for example shop.example.com. Leave empty to serve plain HTTP on the Elastic IP. A real domain enables automatic HTTPS through Caddy."
  type        = string
  default     = ""
}

variable "acme_email" {
  description = "Email for Let's Encrypt registration. Required when domain_name is set."
  type        = string
  default     = ""
}

variable "route53_zone_id" {
  description = "Optional Route 53 hosted zone id. When set together with domain_name, Terraform creates the A record."
  type        = string
  default     = ""
}

variable "key_name" {
  description = "Optional existing EC2 key pair name for SSH. Leave empty to use SSM Session Manager only."
  type        = string
  default     = ""
}

variable "ssh_cidr" {
  description = "Optional CIDR allowed to reach port 22, for example 203.0.113.10/32. Leave empty to keep SSH closed and use SSM."
  type        = string
  default     = ""
}

variable "github_org" {
  description = "GitHub organisation that owns the service repositories."
  type        = string
  default     = "LuxeRetail"
}

variable "repo_branch" {
  description = "Branch cloned and built on the instance."
  type        = string
  default     = "backup"
}

variable "vpc_cidr" {
  description = "CIDR block for the dedicated VPC."
  type        = string
  default     = "10.60.0.0/16"
}

variable "subnet_cidr" {
  description = "CIDR block for the single public subnet."
  type        = string
  default     = "10.60.1.0/24"
}

variable "extra_tags" {
  description = "Additional tags applied to every resource."
  type        = map(string)
  default     = {}
}
