resource "aws_db_subnet_group" "orders" {
  name       = "${local.name}-orders"
  subnet_ids = aws_subnet.data[*].id

  tags = { Name = "${local.name}-orders" }
}

resource "aws_db_instance" "orders" {
  identifier = "${local.name}-orders"

  engine         = "postgres"
  engine_version = "16"
  instance_class = var.db_instance_class

  allocated_storage     = var.db_allocated_storage
  max_allocated_storage = var.db_max_allocated_storage

  db_name  = "orders"
  username = "luxeretail"
  password = random_password.db.result

  db_subnet_group_name   = aws_db_subnet_group.orders.name
  vpc_security_group_ids = [aws_security_group.rds.id]
  publicly_accessible    = false

  multi_az = var.db_multi_az

  storage_encrypted  = true
  storage_type       = "gp3"
  iops               = 3000
  storage_throughput = 125

  backup_retention_period = var.db_backup_retention_days
  backup_window           = "18:00-19:00"
  maintenance_window      = "sun:19:00-sun:20:00"

  auto_minor_version_upgrade  = true
  allow_major_version_upgrade = false
  apply_immediately           = false

  performance_insights_enabled = true
  enabled_cloudwatch_logs_exports = [
    "postgresql",
    "upgrade",
  ]

  deletion_protection       = var.rds_deletion_protection
  skip_final_snapshot       = false
  final_snapshot_identifier = "${local.name}-orders-final"

  tags = { Name = "${local.name}-orders", Service = "order-service" }

  depends_on = [aws_db_subnet_group.orders]
}
