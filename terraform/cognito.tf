resource "aws_cognito_user_pool" "main" {
  name = "${local.name}-users"

  username_attributes      = ["email"]
  auto_verified_attributes = ["email"]
  mfa_configuration        = "OPTIONAL"

  username_configuration {
    case_sensitive = false
  }

  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = true
    temporary_password_validity_days = 7
  }

  software_token_mfa_configuration {
    enabled = true
  }

  account_recovery_setting {
    recovery_mechanism {
      name     = "verified_email"
      priority = 1
    }
  }

  admin_create_user_config {
    allow_admin_create_user_only = false
  }

  schema {
    name                = "email"
    attribute_data_type = "String"
    required            = true
    mutable             = true

    string_attribute_constraints {
      min_length = 5
      max_length = 254
    }
  }

  verification_message_template {
    default_email_option = "CONFIRM_WITH_CODE"
    email_subject        = "Verify your LuxeRetail account"
    email_message        = "Your LuxeRetail verification code is {####}."
  }

  user_attribute_update_settings {
    attributes_require_verification_before_update = ["email"]
  }

  tags = { Service = "user-service" }
}

resource "aws_cognito_user_pool_domain" "main" {
  domain       = var.cognito_domain_prefix
  user_pool_id = aws_cognito_user_pool.main.id
}

# Groups become the `cognito:groups` claim that the gateway and services map to
# ROLE_ADMIN / ROLE_STAFF / ROLE_CUSTOMER. Machine-to-machine callers use OAuth
# scopes instead of groups, so there is no SERVICE group.
resource "aws_cognito_user_group" "roles" {
  for_each = {
    ADMIN    = "LuxeRetail administrators"
    STAFF    = "Store and inventory staff"
    CUSTOMER = "Storefront customers"
  }

  name         = each.key
  description  = each.value
  user_pool_id = aws_cognito_user_pool.main.id
}

resource "aws_cognito_resource_server" "users" {
  identifier   = "luxeretail-users"
  name         = "LuxeRetail users"
  user_pool_id = aws_cognito_user_pool.main.id

  scope {
    scope_name        = "customers.read"
    scope_description = "Read customer profiles"
  }

  scope {
    scope_name        = "employees.read"
    scope_description = "Read employee profiles"
  }
}

resource "aws_cognito_resource_server" "inventory" {
  identifier   = "luxeretail-inventory"
  name         = "LuxeRetail inventory"
  user_pool_id = aws_cognito_user_pool.main.id

  scope {
    scope_name        = "reservations.write"
    scope_description = "Create, confirm and release stock reservations"
  }
}

resource "aws_cognito_user_pool_client" "web" {
  name         = "${local.name}-storefront"
  user_pool_id = aws_cognito_user_pool.main.id

  generate_secret = true

  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]

  callback_urls = ["${local.app_url}/api/auth/callback"]
  logout_urls   = [local.app_url]

  supported_identity_providers = ["COGNITO"]

  prevent_user_existence_errors = "ENABLED"
  enable_token_revocation       = true

  access_token_validity  = 60
  id_token_validity      = 60
  refresh_token_validity = 30

  token_validity_units {
    access_token  = "minutes"
    id_token      = "minutes"
    refresh_token = "days"
  }

  explicit_auth_flows = [
    "ALLOW_USER_SRP_AUTH",
    "ALLOW_REFRESH_TOKEN_AUTH",
  ]
}

resource "aws_cognito_user_pool_client" "m2m" {
  name         = "${local.name}-services"
  user_pool_id = aws_cognito_user_pool.main.id

  generate_secret = true

  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["client_credentials"]
  allowed_oauth_scopes = [
    "luxeretail-users/customers.read",
    "luxeretail-users/employees.read",
    "luxeretail-inventory/reservations.write",
  ]

  supported_identity_providers = ["COGNITO"]

  depends_on = [
    aws_cognito_resource_server.users,
    aws_cognito_resource_server.inventory,
  ]
}

resource "aws_ses_email_identity" "from" {
  email = var.ses_from_email
}
