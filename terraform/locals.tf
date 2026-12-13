locals {
  name      = "${var.project}-${var.environment}"
  namespace = "${var.project}.local"
  azs       = slice(data.aws_availability_zones.available.names, 0, var.az_count)

  tags = merge(
    {
      Project     = var.project
      Environment = var.environment
      ManagedBy   = "terraform"
      Repository  = "infrastructure-service"
    },
    var.tags
  )

  public_subnet_cidrs = [for index in range(var.az_count) : cidrsubnet(var.vpc_cidr, 8, index)]
  app_subnet_cidrs    = [for index in range(var.az_count) : cidrsubnet(var.vpc_cidr, 8, index + 10)]
  data_subnet_cidrs   = [for index in range(var.az_count) : cidrsubnet(var.vpc_cidr, 8, index + 20)]

  cognito_domain = "${var.cognito_domain_prefix}.auth.${var.aws_region}.amazoncognito.com"
  cognito_issuer = aws_cognito_user_pool.main.endpoint
  app_url        = "https://${var.app_hostname}"

  service_names = [
    "api-gateway",
    "user-service",
    "product-service",
    "inventory-service",
    "order-service",
    "notification-service",
    "frontend",
  ]

  common_env = {
    AWS_REGION             = var.aws_region
    SPRING_PROFILES_ACTIVE = "prod"
    COGNITO_ISSUER_URI     = local.cognito_issuer
    COGNITO_CLIENT_ID      = aws_cognito_user_pool_client.web.id
    COGNITO_M2M_CLIENT_ID  = aws_cognito_user_pool_client.m2m.id
    COGNITO_TOKEN_URI      = "https://${local.cognito_domain}/oauth2/token"
  }

  services = {
    "api-gateway" = {
      port                  = 8080
      cpu                   = 512
      memory                = 1024
      min_count             = 2
      max_count             = 4
      public                = true
      target_group          = "gateway"
      container_health_path = null
      extra_security_group  = false
      env = merge(local.common_env, {
        USER_SERVICE_URL         = "http://user-service.${local.namespace}:8081"
        PRODUCT_SERVICE_URL      = "http://product-service.${local.namespace}:8082"
        INVENTORY_SERVICE_URL    = "http://inventory-service.${local.namespace}:8083"
        ORDER_SERVICE_URL        = "http://order-service.${local.namespace}:8084"
        NOTIFICATION_SERVICE_URL = "http://notification-service.${local.namespace}:8085"
        CORS_ALLOWED_ORIGINS     = local.app_url
      })
      secrets = {}
    }

    "user-service" = {
      port                  = 8081
      cpu                   = 512
      memory                = 1024
      min_count             = 2
      max_count             = 4
      public                = false
      target_group          = null
      container_health_path = null
      extra_security_group  = false
      env = merge(local.common_env, {
        DYNAMODB_TABLE_PREFIX = ""
      })
      secrets = {}
    }

    "product-service" = {
      port                  = 8082
      cpu                   = 512
      memory                = 1024
      min_count             = 2
      max_count             = 6
      public                = false
      target_group          = null
      container_health_path = null
      extra_security_group  = false
      env = merge(local.common_env, {
        USER_SERVICE_URL    = "http://user-service.${local.namespace}:8081"
        CATEGORY_TABLE_NAME = "categories"
        PRODUCT_TABLE_NAME  = "products"
        VARIANT_TABLE_NAME  = "product_variants"
      })
      secrets = {
        COGNITO_M2M_CLIENT_SECRET = aws_secretsmanager_secret.cognito_m2m.arn
      }
    }

    "inventory-service" = {
      port                  = 8083
      cpu                   = 512
      memory                = 1024
      min_count             = 2
      max_count             = 6
      public                = false
      target_group          = null
      container_health_path = null
      extra_security_group  = false
      env = merge(local.common_env, {
        PRODUCT_BASE_URL             = "http://product-service.${local.namespace}:8082"
        INVENTORY_DEFAULT_LOCATION   = "CMB-01"
        INVENTORY_LOCATIONS_TABLE    = "inventory_locations"
        INVENTORY_STOCK_TABLE        = "stock"
        INVENTORY_RESERVATIONS_TABLE = "stock_reservations"
      })
      secrets = {}
    }

    "order-service" = {
      port                  = 8084
      cpu                   = 1024
      memory                = 2048
      min_count             = 2
      max_count             = 6
      public                = false
      target_group          = null
      container_health_path = null
      extra_security_group  = true
      env = merge(local.common_env, {
        SPRING_DATASOURCE_URL      = "jdbc:postgresql://${aws_db_instance.orders.address}:5432/orders"
        SPRING_DATASOURCE_USERNAME = "luxeretail"
        DB_MAX_POOL_SIZE           = "10"
        DB_SSLMODE                 = "verify-full"
        RDS_CA_BUNDLE              = "/app/rds-ca.pem"
        FLYWAY_ENABLED             = "false"
        PRODUCT_BASE_URL           = "http://product-service.${local.namespace}:8082"
        USER_SERVICE_URL           = "http://user-service.${local.namespace}:8081"
        INVENTORY_MODE             = "http"
        INVENTORY_BASE_URL         = "http://inventory-service.${local.namespace}:8083"
        INVENTORY_SIGNING_ENABLED  = "false"
        AWS_SQS_ORDER_QUEUE        = aws_sqs_queue.order_events.name
        OUTBOX_PUBLISHER_ENABLED   = "true"
      })
      secrets = {
        SPRING_DATASOURCE_PASSWORD = aws_secretsmanager_secret.db.arn
        COGNITO_M2M_CLIENT_SECRET  = aws_secretsmanager_secret.cognito_m2m.arn
      }
    }

    "notification-service" = {
      port                  = 8085
      cpu                   = 512
      memory                = 1024
      min_count             = 1
      max_count             = 2
      public                = false
      target_group          = null
      container_health_path = null
      extra_security_group  = false
      env = merge(local.common_env, {
        USER_SERVICE_URL              = "http://user-service.${local.namespace}:8081"
        NOTIFICATION_TABLE            = "notification_deliveries"
        AWS_SQS_ORDER_QUEUE           = aws_sqs_queue.order_events.name
        NOTIFICATION_CONSUMER_ENABLED = "true"
        SES_FROM_EMAIL                = var.ses_from_email
      })
      secrets = {
        COGNITO_M2M_CLIENT_SECRET = aws_secretsmanager_secret.cognito_m2m.arn
      }
    }

    "frontend" = {
      port                  = 3000
      cpu                   = 512
      memory                = 1024
      min_count             = 2
      max_count             = 6
      public                = true
      target_group          = "frontend"
      container_health_path = "/api/health"
      extra_security_group  = false
      env = merge(local.common_env, {
        API_GATEWAY_URL      = "http://api-gateway.${local.namespace}:8080"
        AUTH_MODE            = "cognito"
        COGNITO_DOMAIN       = "https://${local.cognito_domain}"
        COGNITO_REDIRECT_URI = "${local.app_url}/api/auth/callback"
        COGNITO_SCOPES       = "openid email profile"
      })
      secrets = {
        COGNITO_CLIENT_SECRET = aws_secretsmanager_secret.cognito_web.arn
      }
    }
  }

  # Tables are grouped by the service that owns them so IAM can stay least-privilege.
  dynamodb_tables = {
    customers = {
      service    = "user-service"
      hash_key   = "customer_id"
      attributes = { customer_id = "S", contact_email = "S" }
      gsis = {
        gsi_contact_email = { hash_key = "contact_email" }
      }
    }
    customer_addresses = {
      service    = "user-service"
      hash_key   = "customer_id"
      range_key  = "address_id"
      attributes = { customer_id = "S", address_id = "S" }
    }
    customer_email_claims = {
      service    = "user-service"
      hash_key   = "email"
      attributes = { email = "S" }
    }
    employees = {
      service    = "user-service"
      hash_key   = "employee_id"
      attributes = { employee_id = "S" }
    }
    auth_principals = {
      service    = "user-service"
      hash_key   = "principal_key"
      attributes = { principal_key = "S", profile_id = "S" }
      gsis = {
        gsi_profile_id = { hash_key = "profile_id" }
      }
    }
    authorization_audit = {
      service    = "user-service"
      hash_key   = "principal_key"
      range_key  = "timestamp_event_key"
      attributes = { principal_key = "S", timestamp_event_key = "S" }
    }
    role_assignments = {
      service    = "user-service"
      hash_key   = "principal_key"
      range_key  = "scope_role_key"
      attributes = { principal_key = "S", scope_role_key = "S" }
    }
    role_permissions = {
      service    = "user-service"
      hash_key   = "role_code"
      range_key  = "permission_code"
      attributes = { role_code = "S", permission_code = "S" }
    }
    roles = {
      service    = "user-service"
      hash_key   = "role_code"
      attributes = { role_code = "S" }
    }

    categories = {
      service    = "product-service"
      hash_key   = "category_id"
      attributes = { category_id = "S" }
    }
    products = {
      service    = "product-service"
      hash_key   = "product_id"
      attributes = { product_id = "S" }
    }
    product_variants = {
      service    = "product-service"
      hash_key   = "sku"
      attributes = { sku = "S" }
    }
    product_schema_migrations = {
      service    = "product-service"
      hash_key   = "migration_id"
      attributes = { migration_id = "S" }
    }

    inventory_locations = {
      service    = "inventory-service"
      hash_key   = "location_id"
      attributes = { location_id = "S" }
    }
    stock = {
      service    = "inventory-service"
      hash_key   = "sku"
      range_key  = "location_id"
      attributes = { sku = "S", location_id = "S" }
    }
    stock_reservations = {
      service    = "inventory-service"
      hash_key   = "order_id"
      range_key  = "location_sku_key"
      attributes = { order_id = "S", location_sku_key = "S" }
    }

    notification_deliveries = {
      service    = "notification-service"
      hash_key   = "event_id"
      range_key  = "channel_recipient_key"
      attributes = { event_id = "S", channel_recipient_key = "S" }
    }
  }

  dynamodb_access = {
    "user-service"         = [for name, table in local.dynamodb_tables : name if table.service == "user-service"]
    "product-service"      = [for name, table in local.dynamodb_tables : name if table.service == "product-service"]
    "inventory-service"    = [for name, table in local.dynamodb_tables : name if table.service == "inventory-service"]
    "notification-service" = [for name, table in local.dynamodb_tables : name if table.service == "notification-service"]
  }
}
