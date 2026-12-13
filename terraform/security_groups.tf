resource "aws_security_group" "alb" {
  name        = "${local.name}-alb"
  description = "Public HTTP(S) ingress to the storefront and API"
  vpc_id      = aws_vpc.main.id

  ingress {
    description = "HTTP"
    from_port   = 80
    to_port     = 80
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  ingress {
    description = "HTTPS"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }

  egress {
    description = "Frontend and gateway tasks"
    from_port   = 3000
    to_port     = 3000
    protocol    = "tcp"
    cidr_blocks = local.app_subnet_cidrs
  }

  egress {
    description = "API gateway tasks"
    from_port   = 8080
    to_port     = 8080
    protocol    = "tcp"
    cidr_blocks = local.app_subnet_cidrs
  }

  tags = { Name = "${local.name}-alb" }
}

resource "aws_security_group" "app" {
  name        = "${local.name}-app"
  description = "ECS tasks: internal service-to-service traffic"
  vpc_id      = aws_vpc.main.id

  ingress {
    description     = "Storefront from the ALB"
    from_port       = 3000
    to_port         = 3000
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  ingress {
    description     = "API gateway from the ALB"
    from_port       = 8080
    to_port         = 8080
    protocol        = "tcp"
    security_groups = [aws_security_group.alb.id]
  }

  ingress {
    description = "Service-to-service calls through Cloud Map"
    from_port   = 8080
    to_port     = 8085
    protocol    = "tcp"
    self        = true
  }

  egress {
    description = "AWS APIs, package mirrors and external endpoints"
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }

  tags = { Name = "${local.name}-app" }
}

# Order tasks also join this group; only this group may reach PostgreSQL.
resource "aws_security_group" "order" {
  name        = "${local.name}-order"
  description = "Order service database access"
  vpc_id      = aws_vpc.main.id

  egress {
    description = "PostgreSQL to RDS"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = local.data_subnet_cidrs
  }

  tags = { Name = "${local.name}-order" }
}

resource "aws_security_group" "rds" {
  name        = "${local.name}-rds"
  description = "PostgreSQL from the order service only"
  vpc_id      = aws_vpc.main.id

  ingress {
    description     = "Order service"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.order.id]
  }

  tags = { Name = "${local.name}-rds" }
}
