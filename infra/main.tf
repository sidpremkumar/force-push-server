# health.example.com → API Gateway → Lambda relay → WebSocket → the Mac running server/server.py,
# with a one-user Cognito pool for Claude's sign-in. Nothing in AWS stores health data.
#
#   terraform -chdir=infra init && terraform -chdir=infra apply
#   scripts/install-server.sh      # install or update the server and relay agent on this Mac
#
# Credentials come from the default AWS profile. State is local (terraform.tfstate here,
# gitignored) and holds the generated secrets, so keep it on this Mac.

terraform {
  required_version = ">= 1.6"
  required_providers {
    aws     = { source = "hashicorp/aws", version = "~> 5.80" }
    random  = { source = "hashicorp/random", version = "~> 3.6" }
    archive = { source = "hashicorp/archive", version = "~> 2.6" }
  }
}

variable "zone_name" {
  type        = string
  description = "A domain you own that is a hosted zone in Route 53, such as example.com. Put it in infra/terraform.tfvars."
}

variable "subdomain" {
  type    = string
  default = "health"
}

variable "username" {
  type    = string
  default = "me"
}

locals {
  host = "${var.subdomain}.${var.zone_name}"
  url  = "https://${local.host}"
  port = 8799
}

provider "aws" {
  region = "us-east-1"
  default_tags {
    tags = { Project = "health-mcp" }
  }
}

data "aws_region" "current" {}

data "aws_route53_zone" "zone" {
  name         = var.zone_name
  private_zone = false
}

# ---------- Sign-in: a Cognito pool that only an admin can add users to ----------

resource "aws_cognito_user_pool" "pool" {
  name = "health-mcp"
  admin_create_user_config {
    allow_admin_create_user_only = true
  }
  password_policy {
    minimum_length                   = 12
    require_lowercase                = true
    require_uppercase                = true
    require_numbers                  = true
    require_symbols                  = false
    temporary_password_validity_days = 30
  }
  deletion_protection = "ACTIVE"
}

resource "random_id" "domain" {
  byte_length = 4
}

resource "aws_cognito_user_pool_domain" "domain" {
  domain       = "health-mcp-${random_id.domain.hex}"
  user_pool_id = aws_cognito_user_pool.pool.id
}

resource "aws_cognito_user_pool_client" "server" {
  name                                 = "health-mcp-server"
  user_pool_id                         = aws_cognito_user_pool.pool.id
  generate_secret                      = true
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid"]
  supported_identity_providers         = ["COGNITO"]
  callback_urls                        = ["${local.url}/auth/callback"]
  explicit_auth_flows                  = ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]
  refresh_token_validity               = 365
  token_validity_units {
    refresh_token = "days"
  }
}

resource "random_password" "temporary" {
  length  = 20
  special = false
}

resource "aws_cognito_user" "me" {
  user_pool_id       = aws_cognito_user_pool.pool.id
  username           = var.username
  temporary_password = "${random_password.temporary.result}aA1"
  message_action     = "SUPPRESS"
  lifecycle {
    ignore_changes = [temporary_password]
  }
}

# ---------- Secrets ----------

resource "random_id" "ingest_token" {
  byte_length = 32
}

resource "random_id" "jwt_key" {
  byte_length = 32
}

resource "random_id" "relay_secret" {
  byte_length = 32
}

# ---------- Relay: public HTTPS in, WebSocket out to the Mac ----------

# Holds the Mac's current connection id and, for a few seconds each, replies in transit.
resource "aws_dynamodb_table" "relay" {
  name         = "health-mcp-relay"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"
  attribute {
    name = "pk"
    type = "S"
  }
  attribute {
    name = "sk"
    type = "N"
  }
  ttl {
    attribute_name = "ttl"
    enabled        = true
  }
}

data "archive_file" "relay" {
  type        = "zip"
  source_file = "${path.module}/../relay/lambda_function.py"
  output_path = "${path.module}/.terraform/relay.zip"
}

resource "aws_iam_role" "relay" {
  name = "health-mcp-relay"
  assume_role_policy = jsonencode({
    Version   = "2012-10-17"
    Statement = [{ Effect = "Allow", Action = "sts:AssumeRole", Principal = { Service = "lambda.amazonaws.com" } }]
  })
}

resource "aws_iam_role_policy_attachment" "relay_logs" {
  role       = aws_iam_role.relay.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"
}

resource "aws_iam_role_policy" "relay" {
  role = aws_iam_role.relay.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      { Effect = "Allow", Resource = aws_dynamodb_table.relay.arn,
      Action = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:BatchWriteItem"] },
      { Effect = "Allow", Action = "execute-api:ManageConnections", Resource = "${aws_apigatewayv2_api.ws.execution_arn}/*" },
    ]
  })
}

resource "aws_cloudwatch_log_group" "relay" {
  name              = "/aws/lambda/health-mcp-relay"
  retention_in_days = 14
}

resource "aws_lambda_function" "relay" {
  function_name    = "health-mcp-relay"
  role             = aws_iam_role.relay.arn
  runtime          = "python3.13"
  architectures    = ["arm64"]
  handler          = "lambda_function.handler"
  filename         = data.archive_file.relay.output_path
  source_code_hash = data.archive_file.relay.output_base64sha256
  memory_size      = 512
  timeout          = 30
  environment {
    variables = {
      TABLE        = aws_dynamodb_table.relay.name
      WS_ENDPOINT  = "https://${aws_apigatewayv2_api.ws.id}.execute-api.${data.aws_region.current.name}.amazonaws.com/prod"
      RELAY_SECRET = random_id.relay_secret.hex
    }
  }
  depends_on = [aws_cloudwatch_log_group.relay]
}

# The Mac's side: a WebSocket it dials out to.
resource "aws_apigatewayv2_api" "ws" {
  name                       = "health-mcp-relay-ws"
  protocol_type              = "WEBSOCKET"
  route_selection_expression = "$request.body.t"
}

resource "aws_apigatewayv2_integration" "ws" {
  api_id           = aws_apigatewayv2_api.ws.id
  integration_type = "AWS_PROXY"
  integration_uri  = aws_lambda_function.relay.invoke_arn
}

resource "aws_apigatewayv2_route" "ws" {
  for_each  = toset(["$connect", "$disconnect", "$default"])
  api_id    = aws_apigatewayv2_api.ws.id
  route_key = each.key
  target    = "integrations/${aws_apigatewayv2_integration.ws.id}"
}

resource "aws_apigatewayv2_stage" "ws" {
  api_id      = aws_apigatewayv2_api.ws.id
  name        = "prod"
  auto_deploy = true
  depends_on  = [aws_apigatewayv2_route.ws]
}

resource "aws_lambda_permission" "ws" {
  statement_id  = "ws"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.relay.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.ws.execution_arn}/*"
}

# The public side: every HTTPS request goes to the Lambda.
resource "aws_apigatewayv2_api" "http" {
  name          = "health-mcp-relay-http"
  protocol_type = "HTTP"
}

resource "aws_apigatewayv2_integration" "http" {
  api_id                 = aws_apigatewayv2_api.http.id
  integration_type       = "AWS_PROXY"
  integration_uri        = aws_lambda_function.relay.invoke_arn
  payload_format_version = "2.0"
}

resource "aws_apigatewayv2_route" "http" {
  api_id    = aws_apigatewayv2_api.http.id
  route_key = "$default"
  target    = "integrations/${aws_apigatewayv2_integration.http.id}"
}

resource "aws_apigatewayv2_stage" "http" {
  api_id      = aws_apigatewayv2_api.http.id
  name        = "$default"
  auto_deploy = true
  default_route_settings {
    throttling_rate_limit  = 20
    throttling_burst_limit = 40
  }
}

resource "aws_lambda_permission" "http" {
  statement_id  = "http"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.relay.function_name
  principal     = "apigateway.amazonaws.com"
  source_arn    = "${aws_apigatewayv2_api.http.execution_arn}/*"
}

resource "aws_acm_certificate" "host" {
  domain_name       = local.host
  validation_method = "DNS"
  lifecycle {
    create_before_destroy = true
  }
}

resource "aws_route53_record" "validation" {
  for_each = { for o in aws_acm_certificate.host.domain_validation_options : o.domain_name => o }
  zone_id  = data.aws_route53_zone.zone.zone_id
  name     = each.value.resource_record_name
  type     = each.value.resource_record_type
  ttl      = 60
  records  = [each.value.resource_record_value]
}

resource "aws_acm_certificate_validation" "host" {
  certificate_arn         = aws_acm_certificate.host.arn
  validation_record_fqdns = [for r in aws_route53_record.validation : r.fqdn]
}

resource "aws_apigatewayv2_domain_name" "host" {
  domain_name = local.host
  domain_name_configuration {
    certificate_arn = aws_acm_certificate_validation.host.certificate_arn
    endpoint_type   = "REGIONAL"
    security_policy = "TLS_1_2"
  }
}

resource "aws_apigatewayv2_api_mapping" "host" {
  api_id      = aws_apigatewayv2_api.http.id
  domain_name = aws_apigatewayv2_domain_name.host.id
  stage       = aws_apigatewayv2_stage.http.id
}

resource "aws_route53_record" "host" {
  zone_id         = data.aws_route53_zone.zone.zone_id
  name            = local.host
  type            = "A"
  allow_overwrite = true
  alias {
    name                   = aws_apigatewayv2_domain_name.host.domain_name_configuration[0].target_domain_name
    zone_id                = aws_apigatewayv2_domain_name.host.domain_name_configuration[0].hosted_zone_id
    evaluate_target_health = false
  }
}

# ---------- Outputs ----------

# The Mac's ~/health-mcp/.env, written by scripts/install-server.sh.
output "env" {
  sensitive = true
  value     = <<-EOT
    HEALTH_DB=$HOME/health-mcp/data/health.db
    PUBLIC_URL=${local.url}
    PORT=${local.port}
    COGNITO_USER_POOL_ID=${aws_cognito_user_pool.pool.id}
    COGNITO_REGION=${data.aws_region.current.name}
    COGNITO_CLIENT_ID=${aws_cognito_user_pool_client.server.id}
    COGNITO_CLIENT_SECRET=${aws_cognito_user_pool_client.server.client_secret}
    ALLOWED_COGNITO_USERNAME=${var.username}
    INGEST_TOKEN=${random_id.ingest_token.hex}
    JWT_SIGNING_KEY=${random_id.jwt_key.hex}
    RELAY_URL=wss://${aws_apigatewayv2_api.ws.id}.execute-api.${data.aws_region.current.name}.amazonaws.com/prod
    RELAY_SECRET=${random_id.relay_secret.hex}
  EOT
}

output "url" {
  value = local.url
}

output "username" {
  value = var.username
}

output "temporary_password" {
  value     = aws_cognito_user.me.temporary_password
  sensitive = true
}

output "ingest_token" {
  value     = random_id.ingest_token.hex
  sensitive = true
}
