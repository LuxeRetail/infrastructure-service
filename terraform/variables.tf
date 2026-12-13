variable "project" {
  description = "Name prefix for every resource."
  type        = string
  default     = "luxeretail"
}

variable "environment" {
  description = "Deployment environment, for example prod or staging."
  type        = string
  default     = "prod"
}

variable "aws_region" {
  description = "AWS region. Keep this consistent with the Cognito, SES and ACM resources."
  type        = string
  default     = "ap-southeast-2"
}

variable "vpc_cidr" {
  description = "CIDR block for the dedicated VPC."
  type        = string
  default     = "10.42.0.0/16"
}

variable "az_count" {
  description = "Number of availability zones. Two is the minimum for RDS Multi-AZ."
  type        = number
  default     = 2
}

variable "single_nat_gateway" {
  description = "Use one NAT gateway (cheaper) instead of one per AZ (higher availability)."
  type        = bool
  default     = true
}

variable "app_hostname" {
  description = "Public hostname of the storefront, for example shop.example.com."
  type        = string
}

variable "api_hostname" {
  description = "Optional public hostname for direct API clients, for example api.example.com. Leave empty to expose only the storefront."
  type        = string
  default     = ""
}

variable "route53_zone_name" {
  description = "Existing public Route 53 zone that contains the hostnames. Leave empty to manage DNS elsewhere."
  type        = string
  default     = ""
}

variable "acm_certificate_arn" {
  description = "Existing ACM certificate ARN in the same region. Leave empty for HTTP-only bootstrap (not for production)."
  type        = string
  default     = ""
}

variable "cognito_domain_prefix" {
  description = "Globally unique Cognito Hosted UI prefix. The domain becomes <prefix>.auth.<region>.amazoncognito.com."
  type        = string
}

variable "ses_from_email" {
  description = "Verified SES sender address, for example orders@example.com."
  type        = string
}

variable "alert_email" {
  description = "Optional email address subscribed to CloudWatch alarms. Leave empty to skip the SNS subscription."
  type        = string
  default     = ""
}

variable "image_tag" {
  description = "Fallback image tag used when image_tags has no entry for a service."
  type        = string
  default     = "latest"
}

variable "image_tags" {
  description = "Per-service image tags, for example { \"order-service\" = \"a1b2c3d\" }."
  type        = map(string)
  default     = {}
}

variable "db_instance_class" {
  description = "RDS instance class for the order database."
  type        = string
  default     = "db.t4g.medium"
}

variable "db_allocated_storage" {
  description = "Initial RDS storage in GiB."
  type        = number
  default     = 20
}

variable "db_max_allocated_storage" {
  description = "RDS storage autoscaling ceiling in GiB."
  type        = number
  default     = 100
}

variable "db_multi_az" {
  description = "Run RDS in Multi-AZ mode. Required for production."
  type        = bool
  default     = true
}

variable "db_backup_retention_days" {
  description = "RDS automated backup retention in days."
  type        = number
  default     = 7
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for ECS services."
  type        = number
  default     = 30
}

variable "dynamodb_deletion_protection" {
  description = "Protect DynamoDB tables from accidental deletion."
  type        = bool
  default     = true
}

variable "alb_deletion_protection" {
  description = "Protect the load balancer from accidental deletion. Disable only for disposable environments."
  type        = bool
  default     = true
}

variable "rds_deletion_protection" {
  description = "Protect the order database from accidental deletion. Disable only for disposable environments."
  type        = bool
  default     = true
}

variable "enable_waf" {
  description = "Attach an AWS WAF web ACL with managed rules and a rate limit to the ALB."
  type        = bool
  default     = true
}

variable "enable_ecs_exec" {
  description = "Enable ECS Exec for break-glass debugging. Requires additional IAM permissions on operator roles."
  type        = bool
  default     = false
}

variable "tags" {
  description = "Additional tags applied to every resource."
  type        = map(string)
  default     = {}
}
