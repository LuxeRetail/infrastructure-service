output "app_url" {
  description = "Public storefront URL."
  value       = local.enable_https ? local.app_url : "http://${var.app_hostname}"
}

output "alb_dns_name" {
  description = "Load balancer DNS name, useful before DNS is delegated."
  value       = aws_lb.main.dns_name
}

output "https_enabled" {
  description = "False means the stack is running HTTP-only and is not production ready."
  value       = local.enable_https
}

output "ecr_repository_urls" {
  description = "Repository URL per service, consumed by the deploy workflows."
  value       = { for name, repository in aws_ecr_repository.services : name => repository.repository_url }
}

output "ecs_cluster_name" {
  value = aws_ecs_cluster.main.name
}

output "ecs_service_names" {
  value = { for name, service in aws_ecs_service.services : name => service.name }
}

output "order_migration_task_definition" {
  description = "Task definition family used by the order-service deploy workflow."
  value       = aws_ecs_task_definition.order_migration.family
}

output "deployment_ssm_prefix" {
  description = "SSM prefix that holds cluster, subnet, security group and migration family values."
  value       = "/${var.project}/${var.environment}/ecs"
}

output "database_endpoint" {
  value     = aws_db_instance.orders.address
  sensitive = false
}

output "order_events_queue_url" {
  value = aws_sqs_queue.order_events.url
}

output "order_events_dlq_url" {
  value = aws_sqs_queue.order_events_dlq.url
}

output "cognito_user_pool_id" {
  value = aws_cognito_user_pool.main.id
}

output "cognito_domain" {
  value = local.cognito_domain
}

output "cognito_web_client_id" {
  value = aws_cognito_user_pool_client.web.id
}

output "cognito_m2m_client_id" {
  value = aws_cognito_user_pool_client.m2m.id
}

output "cloud_map_namespace" {
  value = aws_service_discovery_private_dns_namespace.main.name
}

output "alerts_topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "dynamodb_table_names" {
  value = { for name, table in aws_dynamodb_table.main : name => table.name }
}
