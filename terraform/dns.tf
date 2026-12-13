locals {
  # HTTPS is enabled either with an existing certificate or by creating and
  # validating one in the Route 53 zone below. Without both, the stack boots
  # HTTP-only; that is acceptable only for a throw-away environment.
  manage_certificate = var.acm_certificate_arn == "" && var.route53_zone_name != ""
  enable_https       = var.acm_certificate_arn != "" || local.manage_certificate

  certificate_arn = var.acm_certificate_arn != "" ? var.acm_certificate_arn : try(aws_acm_certificate.app[0].arn, "")
  create_dns      = var.route53_zone_name != ""
}

data "aws_route53_zone" "public" {
  count = local.create_dns ? 1 : 0

  name         = var.route53_zone_name
  private_zone = false
}

resource "aws_acm_certificate" "app" {
  count = local.manage_certificate ? 1 : 0

  domain_name               = var.app_hostname
  subject_alternative_names = var.api_hostname == "" ? [] : [var.api_hostname]
  validation_method         = "DNS"

  lifecycle {
    create_before_destroy = true
  }

  tags = { Name = "${local.name}-certificate" }
}

resource "aws_route53_record" "validation" {
  for_each = local.manage_certificate ? {
    for option in aws_acm_certificate.app[0].domain_validation_options :
    option.domain_name => {
      name   = option.resource_record_name
      type   = option.resource_record_type
      record = option.resource_record_value
    }
  } : {}

  zone_id         = data.aws_route53_zone.public[0].zone_id
  name            = each.value.name
  type            = each.value.type
  records         = [each.value.record]
  ttl             = 60
  allow_overwrite = true
}

resource "aws_acm_certificate_validation" "app" {
  count = local.manage_certificate ? 1 : 0

  certificate_arn         = aws_acm_certificate.app[0].arn
  validation_record_fqdns = [for record in aws_route53_record.validation : record.fqdn]
}

resource "aws_route53_record" "app" {
  count = local.create_dns ? 1 : 0

  zone_id = data.aws_route53_zone.public[0].zone_id
  name    = var.app_hostname
  type    = "A"

  alias {
    name                   = aws_lb.main.dns_name
    zone_id                = aws_lb.main.zone_id
    evaluate_target_health = true
  }
}

resource "aws_route53_record" "api" {
  count = local.create_dns && var.api_hostname != "" ? 1 : 0

  zone_id = data.aws_route53_zone.public[0].zone_id
  name    = var.api_hostname
  type    = "A"

  alias {
    name                   = aws_lb.main.dns_name
    zone_id                = aws_lb.main.zone_id
    evaluate_target_health = true
  }
}

resource "terraform_data" "certificate_ready" {
  lifecycle {
    precondition {
      condition     = !local.manage_certificate || local.create_dns
      error_message = "Provide acm_certificate_arn or route53_zone_name so the certificate can be issued and validated."
    }
  }

  depends_on = [aws_acm_certificate_validation.app]
}
