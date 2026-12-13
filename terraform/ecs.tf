resource "aws_service_discovery_private_dns_namespace" "main" {
  name = local.namespace
  vpc  = aws_vpc.main.id

  tags = { Name = local.namespace }
}

resource "aws_service_discovery_service" "services" {
  for_each = local.services

  name         = each.key
  namespace_id = aws_service_discovery_private_dns_namespace.main.id

  dns_config {
    namespace_id   = aws_service_discovery_private_dns_namespace.main.id
    routing_policy = "MULTIVALUE"

    dns_records {
      ttl  = 10
      type = "A"
    }
  }

  health_check_custom_config {
    failure_threshold = 1
  }
}

resource "aws_ecs_cluster" "main" {
  name = local.name

  setting {
    name  = "containerInsights"
    value = "enabled"
  }

  tags = { Name = local.name }
}

resource "aws_cloudwatch_log_group" "services" {
  for_each = local.services

  name              = "/ecs/${local.name}/${each.key}"
  retention_in_days = var.log_retention_days

  tags = { Service = each.key }
}

resource "aws_ecs_task_definition" "services" {
  for_each = local.services

  family                   = "${local.name}-${each.key}"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = each.value.cpu
  memory                   = each.value.memory
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.task[each.key].arn

  container_definitions = jsonencode([
    {
      name      = each.key
      image     = "${aws_ecr_repository.services[each.key].repository_url}:${local.image_tags[each.key]}"
      essential = true

      portMappings = [{
        containerPort = each.value.port
        hostPort      = each.value.port
        protocol      = "tcp"
      }]

      environment = [
        for name, value in each.value.env : {
          name  = name
          value = tostring(value)
        }
      ]

      secrets = [
        for name, arn in each.value.secrets : {
          name      = name
          valueFrom = arn
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.services[each.key].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = each.key
        }
      }

      linuxParameters = {
        initProcessEnabled = true
      }
    }
  ])

  # CI registers a new revision with a pinned image; Terraform still registers
  # a revision when environment or secret configuration changes here. The ECS
  # service ignores task_definition so a deploy is not reverted, which means a
  # Terraform-only env change is rolled out by the next deploy (or an explicit
  # update-service). See docs/production-readiness.md.
  tags = { Service = each.key }
}

resource "aws_ecs_task_definition" "order_migration" {
  family                   = "${local.name}-order-migration"
  network_mode             = "awsvpc"
  requires_compatibilities = ["FARGATE"]
  cpu                      = local.services["order-service"].cpu
  memory                   = local.services["order-service"].memory
  execution_role_arn       = aws_iam_role.ecs_execution.arn
  task_role_arn            = aws_iam_role.task["order-service"].arn

  container_definitions = jsonencode([
    {
      name      = "order-service"
      image     = "${aws_ecr_repository.services["order-service"].repository_url}:${local.image_tags["order-service"]}"
      essential = true
      # The base entrypoint stays generic so run-task can override `command`
      # with --migrate=status/validate for a dry run. The default command runs
      # the migration, which is what the deploy workflow expects.
      entryPoint = ["java", "-jar", "/app/app.jar"]
      command    = ["--migrate"]

      environment = [
        for name, value in local.services["order-service"].env : {
          name  = name
          value = tostring(value)
        }
      ]

      secrets = [
        for name, arn in local.services["order-service"].secrets : {
          name      = name
          valueFrom = arn
        }
      ]

      logConfiguration = {
        logDriver = "awslogs"
        options = {
          "awslogs-group"         = aws_cloudwatch_log_group.services["order-service"].name
          "awslogs-region"        = var.aws_region
          "awslogs-stream-prefix" = "order-migration"
        }
      }
    }
  ])

  tags = { Service = "order-service", Purpose = "database-migration" }
}

resource "aws_ecs_service" "services" {
  for_each = local.services

  name             = each.key
  cluster          = aws_ecs_cluster.main.id
  task_definition  = aws_ecs_task_definition.services[each.key].arn
  desired_count    = each.value.min_count
  launch_type      = "FARGATE"
  platform_version = "LATEST"

  enable_execute_command = var.enable_ecs_exec

  # Public services need time for Spring Boot and Next.js to pass the first
  # load-balancer health check before the circuit breaker judges the rollout.
  health_check_grace_period_seconds = each.value.public ? 90 : null

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  deployment_controller {
    type = "ECS"
  }

  network_configuration {
    subnets = aws_subnet.app[*].id
    security_groups = concat(
      [aws_security_group.app.id],
      each.value.extra_security_group ? [aws_security_group.order.id] : []
    )
    assign_public_ip = false
  }

  dynamic "load_balancer" {
    for_each = each.value.public ? [1] : []
    content {
      target_group_arn = each.value.target_group == "frontend" ? aws_lb_target_group.frontend.arn : aws_lb_target_group.gateway.arn
      container_name   = each.key
      container_port   = each.value.port
    }
  }

  service_registries {
    registry_arn = aws_service_discovery_service.services[each.key].arn
  }

  # CI registers a task-definition revision with the new image and updates the
  # service. Terraform still owns desired_count through Application Auto
  # Scaling, so neither field should be reverted on the next apply.
  lifecycle {
    ignore_changes = [task_definition, desired_count]
  }

  depends_on = [
    aws_lb_listener.http,
    aws_lb_listener.https,
  ]
}

resource "aws_appautoscaling_target" "services" {
  for_each = local.services

  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = "service/${aws_ecs_cluster.main.name}/${aws_ecs_service.services[each.key].name}"

  min_capacity = each.value.min_count
  max_capacity = each.value.max_count
}

resource "aws_appautoscaling_policy" "cpu" {
  for_each = local.services

  name               = "${local.name}-${each.key}-cpu"
  policy_type        = "TargetTrackingScaling"
  service_namespace  = "ecs"
  scalable_dimension = "ecs:service:DesiredCount"
  resource_id        = aws_appautoscaling_target.services[each.key].resource_id

  target_tracking_scaling_policy_configuration {
    target_value = 65

    predefined_metric_specification {
      predefined_metric_type = "ECSServiceAverageCPUUtilization"
    }

    scale_in_cooldown  = 120
    scale_out_cooldown = 60
  }
}

# Values consumed by the GitHub Actions deploy workflows.
resource "aws_ssm_parameter" "deployment" {
  for_each = {
    cluster          = aws_ecs_cluster.main.name
    subnets          = join(",", aws_subnet.app[*].id)
    security_groups  = join(",", [aws_security_group.app.id, aws_security_group.order.id])
    migration_family = aws_ecs_task_definition.order_migration.family
    alb_dns_name     = aws_lb.main.dns_name
  }

  name  = "/${var.project}/${var.environment}/ecs/${each.key}"
  type  = "String"
  value = each.value

  tags = { Service = "deployment" }
}
