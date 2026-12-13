data "aws_route53_zone" "main" {
  count    = var.route53_zone_id != "" ? 1 : 0
  zone_id  = var.route53_zone_id
  provider = aws
}

resource "aws_route53_record" "app" {
  count   = var.route53_zone_id != "" && var.domain_name != "" ? 1 : 0
  zone_id = data.aws_route53_zone.main[0].zone_id
  name    = var.domain_name
  type    = "A"
  ttl     = 60
  records = [aws_eip.app.public_ip]
}
