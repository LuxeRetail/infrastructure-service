"""Generate the prod CloudFormation stack from one readable Python definition.

Run: python cloudformation/build.py
No AWS credentials or third-party packages are needed to build the template.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMAS = json.loads((HERE / "dynamodb-tables.json").read_text())
TABLE_PREFIX = "prod_"
SERVICES = {
    "api-gateway": 8080, "user-service": 8081, "product-service": 8082,
    "inventory-service": 8083, "order-service": 8084, "notification-service": 8085,
}
M2M = {
    "product-service": "luxeretail-users/employees.read",
    "order-service": "luxeretail-users/customers.read",
    "notification-service": "luxeretail-users/customers.read",
}


def ref(name): return {"Ref": name}
def att(name, field): return {"Fn::GetAtt": [name, field]}
def sub(value): return {"Fn::Sub": value}
def join(parts): return {"Fn::Join": ["", parts]}
def resource(kind, properties, **extra):
    return {"Type": "AWS::" + kind, "Properties": properties, **extra}
def policy(statements): return {"Version": "2012-10-17", "Statement": statements}
def allow(actions, resources, **extra):
    return {"Effect": "Allow", "Action": actions, "Resource": resources, **extra}
def string_env(name, value): return {"Name": name, "Value": value}
def name(s): return "".join(part.title() for part in s.replace("-", "_").split("_"))


t = {
    "AWSTemplateFormatVersion": "2010-09-09",
    "Description": "LuxeRetail prod backend, including product image delivery",
    "Parameters": {
        "BudgetEmail": {"Type": "String"},
        "SesFromEmail": {"Type": "String"},
        "CorsAllowedOrigins": {"Type": "String", "Default": "", "Description": "Deployed frontend HTTPS origin, when available"},
        "CallbackUrl": {"Type": "String", "Default": "", "Description": "Deployed frontend HTTPS callback URL, when available"},
        "MonthlyBudgetUsd": {"Type": "Number", "Default": 40, "MinValue": 1},
        "DesiredCount": {"Type": "Number", "Default": 0, "AllowedValues": [0, 1]},
        "EnablePitr": {"Type": "String", "Default": "true", "AllowedValues": ["true", "false"]},
        "ImageBucketName": {"Type": "String", "Description": "Globally unique, lowercase S3 name for public product images"},
        "BackupBucketName": {"Type": "String", "Description": "Globally unique, lowercase S3 name for private backups"},
    },
    "Conditions": {
        "UsePitr": {"Fn::Equals": [ref("EnablePitr"), "true"]},
        "HasCallbackUrl": {"Fn::Not": [{"Fn::Equals": [ref("CallbackUrl"), ""]}]},
    },
    "Resources": {}, "Outputs": {},
}
R = t["Resources"]
O = t["Outputs"]
t["Parameters"]["TraceUiCidr"] = {"Type": "String", "Default": "", "AllowedPattern": r"^$|^0\.0\.0\.0/0$|^\d{1,3}(\.\d{1,3}){3}/32$", "Description": "Who can open the Jaeger UI: one IP (x.x.x.x/32), or 0.0.0.0/0 for anyone (no login); empty keeps it private"}
t["Conditions"]["HasTraceUiCidr"] = {"Fn::Not": [{"Fn::Equals": [ref("TraceUiCidr"), ""]}]}
for _service in SERVICES:
    t["Parameters"][name(_service) + "Image"] = {"Type": "String", "Default": "", "Description": "Currently deployed image URI; empty falls back to the bootstrap tag"}
    t["Conditions"]["Has" + name(_service) + "Image"] = {"Fn::Not": [{"Fn::Equals": [ref(name(_service) + "Image"), ""]}]}

# Network: two public task subnets and two isolated database subnets.
R["Vpc"] = resource("EC2::VPC", {"CidrBlock": "10.43.0.0/16", "EnableDnsSupport": True, "EnableDnsHostnames": True})
R["InternetGateway"] = resource("EC2::InternetGateway", {})
R["InternetGatewayAttachment"] = resource("EC2::VPCGatewayAttachment", {"VpcId": ref("Vpc"), "InternetGatewayId": ref("InternetGateway")})
for i in range(2):
    az = {"Fn::Select": [i, {"Fn::GetAZs": ""}]}
    for kind, offset in (("Public", 0), ("Database", 10)):
        R[f"{kind}Subnet{i+1}"] = resource("EC2::Subnet", {
            "VpcId": ref("Vpc"), "AvailabilityZone": az,
            "CidrBlock": f"10.43.{offset+i}.0/24",
        })
R["PublicRouteTable"] = resource("EC2::RouteTable", {"VpcId": ref("Vpc")})
R["PublicRoute"] = resource("EC2::Route", {"RouteTableId": ref("PublicRouteTable"), "DestinationCidrBlock": "0.0.0.0/0", "GatewayId": ref("InternetGateway")}, DependsOn="InternetGatewayAttachment")
for i in range(2):
    R[f"PublicRouteAssociation{i+1}"] = resource("EC2::SubnetRouteTableAssociation", {"SubnetId": ref(f"PublicSubnet{i+1}"), "RouteTableId": ref("PublicRouteTable")})
R["VpcLinkSecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": "API Gateway VPC link to gateway task", "VpcId": ref("Vpc"), "SecurityGroupEgress": [{"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "CidrIp": "10.43.0.0/16"}]})
R["LoadBalancerSecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": "Internal load balancer in front of the gateway", "VpcId": ref("Vpc"), "SecurityGroupIngress": [{"IpProtocol": "tcp", "FromPort": 80, "ToPort": 80, "SourceSecurityGroupId": ref("VpcLinkSecurityGroup")}], "SecurityGroupEgress": [{"IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "CidrIp": "10.43.0.0/16"}]})
for service, port in SERVICES.items():
    sid = name(service)
    R[f"{sid}SecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": f"{service} task", "VpcId": ref("Vpc"), "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}]})
R["LoadBalancerToGatewayIngress"] = resource("EC2::SecurityGroupIngress", {"GroupId": ref("ApiGatewaySecurityGroup"), "SourceSecurityGroupId": ref("LoadBalancerSecurityGroup"), "IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080})
connections = [
    ("api-gateway", x) for x in SERVICES if x != "api-gateway"
] + [("product-service", "user-service"), ("order-service", "user-service"),
     ("notification-service", "user-service"), ("order-service", "inventory-service"),
     ("order-service", "product-service"), ("inventory-service", "product-service")]
for source, target in connections:
    R[f"From{name(source)}To{name(target)}"] = resource("EC2::SecurityGroupIngress", {
        "GroupId": ref(name(target) + "SecurityGroup"), "SourceSecurityGroupId": ref(name(source) + "SecurityGroup"),
        "IpProtocol": "tcp", "FromPort": SERVICES[target], "ToPort": SERVICES[target],
    })
R["DatabaseSecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": "Order service to PostgreSQL", "VpcId": ref("Vpc"), "SecurityGroupIngress": [{"IpProtocol": "tcp", "FromPort": 5432, "ToPort": 5432, "SourceSecurityGroupId": ref("OrderServiceSecurityGroup")}]})
R["LoadBalancer"] = resource("ElasticLoadBalancingV2::LoadBalancer", {"Name": "luxeretail-prod", "Type": "application", "Scheme": "internal", "Subnets": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroups": [ref("LoadBalancerSecurityGroup")]})
R["GatewayTargetGroup"] = resource("ElasticLoadBalancingV2::TargetGroup", {"Name": "luxeretail-prod-gateway", "VpcId": ref("Vpc"), "TargetType": "ip", "Protocol": "HTTP", "Port": SERVICES["api-gateway"], "HealthCheckPath": "/actuator/health/readiness", "HealthCheckIntervalSeconds": 15, "HealthyThresholdCount": 2, "UnhealthyThresholdCount": 3, "Matcher": {"HttpCode": "200"}, "TargetGroupAttributes": [{"Key": "deregistration_delay.timeout_seconds", "Value": "30"}]})
R["LoadBalancerListener"] = resource("ElasticLoadBalancingV2::Listener", {"LoadBalancerArn": ref("LoadBalancer"), "Port": 80, "Protocol": "HTTP", "DefaultActions": [{"Type": "forward", "TargetGroupArn": ref("GatewayTargetGroup")}]})
R["VpcLink"] = resource("ApiGatewayV2::VpcLink", {"Name": "luxeretail-prod", "SubnetIds": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroupIds": [ref("VpcLinkSecurityGroup")]})
R["HttpApi"] = resource("ApiGatewayV2::Api", {"Name": "luxeretail-prod", "ProtocolType": "HTTP", "DisableExecuteApiEndpoint": False})
R["HttpIntegration"] = resource("ApiGatewayV2::Integration", {"ApiId": ref("HttpApi"), "IntegrationType": "HTTP_PROXY", "IntegrationMethod": "ANY", "IntegrationUri": ref("LoadBalancerListener"), "ConnectionType": "VPC_LINK", "ConnectionId": ref("VpcLink"), "PayloadFormatVersion": "1.0"}, DependsOn="ApiGatewayService")
R["HttpRoute"] = resource("ApiGatewayV2::Route", {"ApiId": ref("HttpApi"), "RouteKey": "$default", "Target": join(["integrations/", ref("HttpIntegration")])})
R["ApiAccessLogGroup"] = resource("Logs::LogGroup", {"LogGroupName": "/aws/apigateway/luxeretail-prod", "RetentionInDays": 30})
R["HttpStage"] = resource("ApiGatewayV2::Stage", {"ApiId": ref("HttpApi"), "StageName": "$default", "AutoDeploy": True, "AccessLogSettings": {"DestinationArn": att("ApiAccessLogGroup", "Arn"), "Format": json.dumps({"requestId": "$context.requestId", "ip": "$context.identity.sourceIp", "time": "$context.requestTime", "method": "$context.httpMethod", "path": "$context.path", "status": "$context.status", "latencyMs": "$context.responseLatency", "integrationMs": "$context.integrationLatency", "error": "$context.error.message"})}})

# Identity and service-to-service OAuth.
R["UserPool"] = resource("Cognito::UserPool", {"UserPoolName": "luxeretail-prod", "UsernameAttributes": ["email"], "AutoVerifiedAttributes": ["email"], "UserPoolTier": "LITE", "Policies": {"PasswordPolicy": {"MinimumLength": 12, "RequireLowercase": True, "RequireUppercase": True, "RequireNumbers": True, "RequireSymbols": True}}})
R["UserPoolDomain"] = resource("Cognito::UserPoolDomain", {"Domain": sub("luxeretail-prod-${AWS::AccountId}"), "UserPoolId": ref("UserPool")})
R["WebClient"] = resource("Cognito::UserPoolClient", {"ClientName": "web", "UserPoolId": ref("UserPool"), "GenerateSecret": False, "AllowedOAuthFlowsUserPoolClient": {"Fn::If": ["HasCallbackUrl", True, False]}, "AllowedOAuthFlows": {"Fn::If": ["HasCallbackUrl", ["code"], ref("AWS::NoValue")]}, "AllowedOAuthScopes": {"Fn::If": ["HasCallbackUrl", ["openid", "email", "profile"], ref("AWS::NoValue")]}, "SupportedIdentityProviders": ["COGNITO"], "CallbackURLs": {"Fn::If": ["HasCallbackUrl", [ref("CallbackUrl")], ref("AWS::NoValue")]}, "LogoutURLs": {"Fn::If": ["HasCallbackUrl", [ref("CallbackUrl")], ref("AWS::NoValue")]}, "PreventUserExistenceErrors": "ENABLED", "ExplicitAuthFlows": ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]})
for role in ("ADMIN", "STAFF", "CUSTOMER"):
    R["Group" + role.title()] = resource("Cognito::UserPoolGroup", {"GroupName": role, "UserPoolId": ref("UserPool")})
R["UserResourceServer"] = resource("Cognito::UserPoolResourceServer", {"Identifier": "luxeretail-users", "Name": "User service reads", "UserPoolId": ref("UserPool"), "Scopes": [{"ScopeName": "customers.read", "ScopeDescription": "Read customer contact and status"}, {"ScopeName": "employees.read", "ScopeDescription": "Read employee status"}]})
for service, scope in M2M.items():
    R[name(service) + "Client"] = resource("Cognito::UserPoolClient", {"ClientName": service, "UserPoolId": ref("UserPool"), "GenerateSecret": True, "AllowedOAuthFlowsUserPoolClient": True, "AllowedOAuthFlows": ["client_credentials"], "AllowedOAuthScopes": [scope], "AccessTokenValidity": 60, "TokenValidityUnits": {"AccessToken": "minutes"}}, DependsOn="UserResourceServer")
R["SesSender"] = resource("SES::EmailIdentity", {"EmailIdentity": ref("SesFromEmail")})

# Service-owned DynamoDB schema. Product imageUrl is a regular item attribute.
for table, schema in SCHEMAS.items():
    attrs = [{"AttributeName": key, "AttributeType": typ} for key, typ in schema["attributes"].items()]
    keys = [{"AttributeName": schema["hash_key"], "KeyType": "HASH"}]
    if schema["range_key"]: keys.append({"AttributeName": schema["range_key"], "KeyType": "RANGE"})
    gsis = []
    for g in schema["gsis"]:
        gkeys = [{"AttributeName": g["hash_key"], "KeyType": "HASH"}]
        if g["range_key"]: gkeys.append({"AttributeName": g["range_key"], "KeyType": "RANGE"})
        gsis.append({"IndexName": g["name"], "KeySchema": gkeys, "Projection": {"ProjectionType": g["projection_type"]}})
    props = {"TableName": TABLE_PREFIX + table, "AttributeDefinitions": attrs, "KeySchema": keys, "BillingMode": "PAY_PER_REQUEST", "SSESpecification": {"SSEEnabled": True}, "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": {"Fn::If": ["UsePitr", True, False]}}, "DeletionProtectionEnabled": True, "Tags": [{"Key": "OwnerService", "Value": schema["owner"]}]}
    if gsis: props["GlobalSecondaryIndexes"] = gsis
    R["Table" + name(table)] = resource("DynamoDB::Table", props, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")

# Database, queues, and buckets.
R["DatabaseSubnetGroup"] = resource("RDS::DBSubnetGroup", {"DBSubnetGroupDescription": "Private order database", "SubnetIds": [ref("DatabaseSubnet1"), ref("DatabaseSubnet2")]})
R["OrdersDatabase"] = resource("RDS::DBInstance", {"DBInstanceIdentifier": "luxeretail-prod-orders", "Engine": "postgres", "EngineVersion": "16", "DBInstanceClass": "db.t4g.micro", "AllocatedStorage": "20", "StorageType": "gp3", "StorageEncrypted": True, "DBName": "orders", "MasterUsername": "luxeretail", "ManageMasterUserPassword": True, "DBSubnetGroupName": ref("DatabaseSubnetGroup"), "VPCSecurityGroups": [ref("DatabaseSecurityGroup")], "PubliclyAccessible": False, "MultiAZ": False, "BackupRetentionPeriod": 1, "DeletionProtection": True}, DeletionPolicy="Snapshot", UpdateReplacePolicy="Snapshot")
R["OrderDlq"] = resource("SQS::Queue", {"QueueName": "luxeretail-prod-order-events-dlq", "MessageRetentionPeriod": 1209600, "SqsManagedSseEnabled": True})
R["OrderQueue"] = resource("SQS::Queue", {"QueueName": "luxeretail-prod-order-events", "VisibilityTimeout": 180, "ReceiveMessageWaitTimeSeconds": 20, "SqsManagedSseEnabled": True, "RedrivePolicy": {"deadLetterTargetArn": att("OrderDlq", "Arn"), "maxReceiveCount": 5}})
LIFECYCLE = {
    "Backup": {"Rules": [{"Id": "tier-backups", "Status": "Enabled", "Transitions": [{"StorageClass": "STANDARD_IA", "TransitionInDays": 30}, {"StorageClass": "GLACIER", "TransitionInDays": 90}], "NoncurrentVersionExpiration": {"NoncurrentDays": 180}, "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]},
    "ProductImages": {"Rules": [{"Id": "tier-images", "Status": "Enabled", "Prefix": "products/", "Transitions": [{"StorageClass": "INTELLIGENT_TIERING", "TransitionInDays": 60}], "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 7}}]},
}
for bucket, param in (("Backup", "BackupBucketName"), ("ProductImages", "ImageBucketName")):
    R[bucket + "Bucket"] = resource("S3::Bucket", {"BucketName": ref(param), "BucketEncryption": {"ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}, "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": bucket == "Backup", "RestrictPublicBuckets": bucket == "Backup"}, "VersioningConfiguration": {"Status": "Enabled"}, "LifecycleConfiguration": LIFECYCLE[bucket]}, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
    bucket_arn = sub("arn:${AWS::Partition}:s3:::${" + param + "}")
    statements = [{"Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": [bucket_arn, join([bucket_arn, "/*"])], "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]
    if bucket == "ProductImages": statements.append({"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject", "Resource": join([bucket_arn, "/products/*"])})
    R[bucket + "BucketPolicy"] = resource("S3::BucketPolicy", {"Bucket": ref(bucket + "Bucket"), "PolicyDocument": policy(statements)})

R["Cluster"] = resource("ECS::Cluster", {"ClusterName": "luxeretail-prod", "ClusterSettings": [{"Name": "containerInsights", "Value": "enabled"}]})
R["DiscoveryNamespace"] = resource("ServiceDiscovery::PrivateDnsNamespace", {"Name": "luxeretail.internal", "Vpc": ref("Vpc")})
ecs_trust = policy([{ "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}}}])
for service, port in SERVICES.items():
    sid = name(service)
    R[sid + "Repository"] = resource("ECR::Repository", {"RepositoryName": "luxeretail-prod/" + service, "ImageTagMutability": "IMMUTABLE", "ImageScanningConfiguration": {"ScanOnPush": True}, "EncryptionConfiguration": {"EncryptionType": "AES256"}, "LifecyclePolicy": {"LifecyclePolicyText": json.dumps({"rules": [{"rulePriority": 1, "description": "Remove untagged builds after one day", "selection": {"tagStatus": "untagged", "countType": "sinceImagePushed", "countUnit": "days", "countNumber": 1}, "action": {"type": "expire"}}]})}})
    R[sid + "LogGroup"] = resource("Logs::LogGroup", {"LogGroupName": "/ecs/luxeretail-prod/" + service, "RetentionInDays": 30})
    dns_records = [{"Type": "SRV" if service == "api-gateway" else "A", "TTL": 10}]
    R[sid + "DiscoveryService"] = resource("ServiceDiscovery::Service", {"Name": service, "NamespaceId": ref("DiscoveryNamespace"), "DnsConfig": {"RoutingPolicy": "MULTIVALUE", "DnsRecords": dns_records}, "HealthCheckCustomConfig": {"FailureThreshold": 1}})
    R[sid + "ExecutionRole"] = resource("IAM::Role", {"RoleName": "luxeretail-prod-" + service + "-execution", "AssumeRolePolicyDocument": ecs_trust, "ManagedPolicyArns": [sub("arn:${AWS::Partition}:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy")], "Policies": []})
    R[sid + "TaskRole"] = resource("IAM::Role", {"RoleName": "luxeretail-prod-" + service + "-task", "AssumeRolePolicyDocument": ecs_trust, "Policies": []})

def inline_policy(role, name_, statements):
    R[role]["Properties"]["Policies"].append({"PolicyName": name_, "PolicyDocument": policy(statements)})

for service in SERVICES:
    if service in ("user-service", "product-service", "inventory-service", "notification-service"):
        owned = [table for table, schema in SCHEMAS.items() if schema["owner"] == service]
        arns = []
        for table in owned:
            arn = att("Table" + name(table), "Arn")
            arns.extend([arn, join([arn, "/index/*"])])
        inline_policy(name(service) + "TaskRole", "OwnedDynamoTables", [allow(["dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:TransactGetItems", "dynamodb:TransactWriteItems", "dynamodb:ConditionCheckItem"], arns)])
    if service in M2M:
        param_arn = sub("arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/luxeretail-prod/" + service + "/cognito-client-secret")
        inline_policy(name(service) + "ExecutionRole", "ClientSecretRead", [allow("ssm:GetParameters", param_arn)])
    if service == "order-service":
        inline_policy("OrderServiceExecutionRole", "DatabaseSecretRead", [allow("secretsmanager:GetSecretValue", att("OrdersDatabase", "MasterUserSecret.SecretArn"))])
        inline_policy("OrderServiceTaskRole", "OrderQueueSend", [allow(["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:SendMessage"], att("OrderQueue", "Arn"))])
    if service == "notification-service":
        inline_policy("NotificationServiceTaskRole", "OrderQueueConsume", [allow(["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"], att("OrderQueue", "Arn"))])
        # The consumer quarantines unprocessable messages itself, before SQS redrive would.
        inline_policy("NotificationServiceTaskRole", "OrderDlqSend", [allow(["sqs:GetQueueUrl", "sqs:SendMessage"], att("OrderDlq", "Arn"))])
        # SES sandbox authorizes the sender and every verified recipient identity for ses:SendEmail.
        inline_policy("NotificationServiceTaskRole", "SendEmail", [allow("ses:SendEmail", sub("arn:${AWS::Partition}:ses:${AWS::Region}:${AWS::AccountId}:identity/*"))])
    if service == "product-service":
        inline_policy("ProductServiceTaskRole", "ProductImageWrite", [allow(["s3:PutObject", "s3:DeleteObject"], sub("arn:${AWS::Partition}:s3:::${ImageBucketName}/products/*"))])

# Plain HTTP is accepted: Jaeger has no TLS and only our task security groups can reach port 4318.
TRACE_ENDPOINT = "http://jaeger.luxeretail.internal:4318/v1/traces"  # NOSONAR

def internal_url(service, port):
    # Plain HTTP is accepted: these names resolve only inside the VPC and security groups limit callers.
    return f"http://{service}.luxeretail.internal:{port}"  # NOSONAR

common_env = {
    "SPRING_PROFILES_ACTIVE": "prod", "AWS_REGION": ref("AWS::Region"), "SERVER_ADDRESS": "0.0.0.0",
    "JAVA_TOOL_OPTIONS": "-XX:MaxRAMPercentage=65 -Djava.security.properties=/app/dns.security",
    "COGNITO_ISSUER_URI": sub("https://cognito-idp.${AWS::Region}.amazonaws.com/${UserPool}"),
    "COGNITO_CLIENT_ID": ref("WebClient"),
    "COGNITO_M2M_CLIENT_ID": join([ref(name(s) + "Client") if i == 0 else join([",", ref(name(s) + "Client")]) for i, s in enumerate(M2M)]),
    "USER_SERVICE_URL": internal_url("user-service", 8081),
    "PRODUCT_SERVICE_URL": internal_url("product-service", 8082),
    "PRODUCT_BASE_URL": internal_url("product-service", 8082),
    "INVENTORY_SERVICE_URL": internal_url("inventory-service", 8083),
    "INVENTORY_BASE_URL": internal_url("inventory-service", 8083),
    "ORDER_SERVICE_URL": internal_url("order-service", 8084),
    "NOTIFICATION_SERVICE_URL": internal_url("notification-service", 8085),
    "CORS_ALLOWED_ORIGINS": ref("CorsAllowedOrigins"), "AWS_SQS_ORDER_QUEUE": att("OrderQueue", "QueueName"),
    "DYNAMODB_LOCAL_ENDPOINT": "", "DYNAMODB_ENDPOINT": "",
    "TRACING_SAMPLING_PROBABILITY": "1.0",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": TRACE_ENDPOINT,
}
for service, port in SERVICES.items():
    sid = name(service)
    env = dict(common_env)
    secrets = []
    if service == "user-service": env["DYNAMODB_TABLE_PREFIX"] = TABLE_PREFIX
    if service == "product-service": env.update({"CATEGORY_TABLE_NAME": TABLE_PREFIX + "categories", "PRODUCT_TABLE_NAME": TABLE_PREFIX + "products", "VARIANT_TABLE_NAME": TABLE_PREFIX + "product_variants"})
    if service == "inventory-service": env.update({"INVENTORY_LOCATIONS_TABLE": TABLE_PREFIX + "inventory_locations", "INVENTORY_STOCK_TABLE": TABLE_PREFIX + "stock", "INVENTORY_RESERVATIONS_TABLE": TABLE_PREFIX + "stock_reservations"})
    if service == "notification-service": env["NOTIFICATION_TABLE"] = TABLE_PREFIX + "notification_deliveries"
    if service == "order-service":
        env.update({"SPRING_DATASOURCE_URL": sub("jdbc:postgresql://${OrdersDatabase.Endpoint.Address}/orders?sslmode=require"), "SPRING_DATASOURCE_USERNAME": "luxeretail"})
        secrets.append({"Name": "SPRING_DATASOURCE_PASSWORD", "ValueFrom": join([att("OrdersDatabase", "MasterUserSecret.SecretArn"), ":password::"])})
    if service == "notification-service": env.update({"SES_FROM_EMAIL": ref("SesFromEmail"), "NOTIFICATION_CONSUMER_ENABLED": "true"})
    if service == "product-service": env.update({"PRODUCT_IMAGE_BUCKET": ref("ImageBucketName"), "PRODUCT_IMAGE_PUBLIC_BASE_URL": sub("https://${ImageBucketName}.s3.${AWS::Region}.amazonaws.com")})
    if service in M2M:
        env.update({"COGNITO_TOKEN_URL": sub("https://${UserPoolDomain}.auth.${AWS::Region}.amazoncognito.com/oauth2/token"), "COGNITO_SERVICE_CLIENT_ID": ref(sid + "Client"), "COGNITO_SERVICE_SCOPE": M2M[service]})
        secrets.append({"Name": "COGNITO_SERVICE_CLIENT_SECRET", "ValueFrom": sub("arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/luxeretail-prod/" + service + "/cognito-client-secret")})
    R[sid + "TaskDefinition"] = resource("ECS::TaskDefinition", {"Family": "luxeretail-prod-" + service, "RequiresCompatibilities": ["FARGATE"], "NetworkMode": "awsvpc", "Cpu": "256", "Memory": "1024", "ExecutionRoleArn": att(sid + "ExecutionRole", "Arn"), "TaskRoleArn": att(sid + "TaskRole", "Arn"), "ContainerDefinitions": [{"Name": service, "Image": {"Fn::If": ["Has" + sid + "Image", ref(sid + "Image"), sub("${AWS::AccountId}.dkr.ecr.${AWS::Region}.amazonaws.com/luxeretail-prod/" + service + ":bootstrap")]}, "Essential": True, "PortMappings": [{"ContainerPort": port, "Protocol": "tcp"}], "Environment": [string_env(k, v) for k, v in env.items()], "Secrets": secrets, "HealthCheck": {"Command": ["CMD-SHELL", f"curl --fail --silent http://localhost:{port}/actuator/health/readiness > /dev/null || exit 1"], "Interval": 30, "Timeout": 5, "Retries": 3, "StartPeriod": 120}, "LogConfiguration": {"LogDriver": "awslogs", "Options": {"awslogs-group": ref(sid + "LogGroup"), "awslogs-region": ref("AWS::Region"), "awslogs-stream-prefix": "app"}}}]})
    service_props = {"ServiceName": service, "Cluster": ref("Cluster"), "TaskDefinition": ref(sid + "TaskDefinition"), "DesiredCount": ref("DesiredCount"), "LaunchType": "FARGATE", "PlatformVersion": "1.4.0", "DeploymentConfiguration": {"MinimumHealthyPercent": 100, "MaximumPercent": 200, "DeploymentCircuitBreaker": {"Enable": True, "Rollback": True}}, "NetworkConfiguration": {"AwsvpcConfiguration": {"Subnets": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroups": [ref(sid + "SecurityGroup")], "AssignPublicIp": "ENABLED"}}, "ServiceRegistries": [{"RegistryArn": att(sid + "DiscoveryService", "Arn")}]}
    if service == "api-gateway":
        service_props["ServiceRegistries"] = [{"RegistryArn": att(sid + "DiscoveryService", "Arn"), "ContainerName": service, "ContainerPort": port}]
        service_props["LoadBalancers"] = [{"TargetGroupArn": ref("GatewayTargetGroup"), "ContainerName": service, "ContainerPort": port}]
        service_props["HealthCheckGracePeriodSeconds"] = 180
    R[sid + "Service"] = resource("ECS::Service", service_props, **({"DependsOn": "LoadBalancerListener"} if service == "api-gateway" else {}))

# One limited programmatic IAM user per service; access keys are created manually.
for service in SERVICES:
    sid = name(service)
    statements = [allow("ecr:GetAuthorizationToken", "*"), allow(["ecr:BatchCheckLayerAvailability", "ecr:CompleteLayerUpload", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart", "ecr:DescribeImages", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], att(sid + "Repository", "Arn")), allow(["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition"], "*"), allow(["ecs:UpdateService", "ecs:DescribeServices"], ref(sid + "Service")), allow("iam:PassRole", [att(sid + "ExecutionRole", "Arn"), att(sid + "TaskRole", "Arn")], Condition={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}})]
    if service in ("user-service", "product-service", "inventory-service", "notification-service"):
        arns = [att("Table" + name(table), "Arn") for table, schema in SCHEMAS.items() if schema["owner"] == service]
        statements.append(allow(["dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchWriteItem", "dynamodb:TransactWriteItems"], arns))
    R[sid + "GithubUser"] = resource("IAM::User", {"UserName": "luxeretail-prod-" + service + "-github", "Policies": [{"PolicyName": "Deploy", "PolicyDocument": policy(statements)}]})

for item in R.values():
    if item["Type"] == "AWS::IAM::Role" and item["Properties"].get("Policies") == []:
        del item["Properties"]["Policies"]

R["AlertTopic"] = resource("SNS::Topic", {"TopicName": "luxeretail-prod-alerts"})
R["AlertSubscription"] = resource("SNS::Subscription", {"Protocol": "email", "Endpoint": ref("BudgetEmail"), "TopicArn": ref("AlertTopic")})
R["MonthlyBudget"] = resource("Budgets::Budget", {"Budget": {"BudgetName": "luxeretail-prod", "BudgetType": "COST", "TimeUnit": "MONTHLY", "BudgetLimit": {"Amount": ref("MonthlyBudgetUsd"), "Unit": "USD"}, "CostTypes": {"IncludeCredit": False, "IncludeRefund": False}}, "NotificationsWithSubscribers": [{"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 50, "ThresholdType": "PERCENTAGE"}, "Subscribers": [{"SubscriptionType": "EMAIL", "Address": ref("BudgetEmail")}]}, {"Notification": {"NotificationType": "FORECASTED", "ComparisonOperator": "GREATER_THAN", "Threshold": 100, "ThresholdType": "PERCENTAGE"}, "Subscribers": [{"SubscriptionType": "EMAIL", "Address": ref("BudgetEmail")}]}]})
R["DlqAlarm"] = resource("CloudWatch::Alarm", {"AlarmName": "luxeretail-prod-dlq-not-empty", "Namespace": "AWS/SQS", "MetricName": "ApproximateNumberOfMessagesVisible", "Dimensions": [{"Name": "QueueName", "Value": att("OrderDlq", "QueueName")}], "ComparisonOperator": "GreaterThanThreshold", "Threshold": 0, "EvaluationPeriods": 1, "Period": 60, "Statistic": "Maximum", "TreatMissingData": "notBreaching", "AlarmActions": [ref("AlertTopic")]})
R["GatewayErrorAlarm"] = resource("CloudWatch::Alarm", {"AlarmName": "luxeretail-prod-gateway-errors", "Namespace": "AWS/ApiGateway", "MetricName": "5xx", "Dimensions": [{"Name": "ApiId", "Value": ref("HttpApi")}, {"Name": "Stage", "Value": "$default"}], "ComparisonOperator": "GreaterThanThreshold", "Threshold": 5, "EvaluationPeriods": 1, "Period": 300, "Statistic": "Sum", "TreatMissingData": "notBreaching", "AlarmActions": [ref("AlertTopic")]})
R["Dashboard"] = resource("CloudWatch::Dashboard", {"DashboardName": "luxeretail-prod", "DashboardBody": sub('{"widgets":[{"type":"metric","x":0,"y":0,"width":12,"height":6,"properties":{"title":"API latency","region":"${AWS::Region}","metrics":[["AWS/ApiGateway","Latency","ApiId","${HttpApi}","Stage","$default"]],"period":300,"stat":"Average"}}]}')})


# Tracing backend: Jaeger receives OTLP from every service over the private network.
R["JaegerLogGroup"] = resource("Logs::LogGroup", {"LogGroupName": "/ecs/luxeretail-prod/jaeger", "RetentionInDays": 30})
R["JaegerExecutionRole"] = resource("IAM::Role", {"RoleName": "luxeretail-prod-jaeger-execution", "AssumeRolePolicyDocument": ecs_trust, "ManagedPolicyArns": [sub("arn:${AWS::Partition}:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy")]})
R["JaegerSecurityGroup"] = resource("EC2::SecurityGroup", {"GroupName": "luxeretail-prod-jaeger", "GroupDescription": "Jaeger tracing backend", "VpcId": ref("Vpc")})
for service in SERVICES:
    R[f"From{name(service)}ToJaeger"] = resource("EC2::SecurityGroupIngress", {"GroupId": ref("JaegerSecurityGroup"), "SourceSecurityGroupId": ref(name(service) + "SecurityGroup"), "IpProtocol": "tcp", "FromPort": 4317, "ToPort": 4318})
R["TraceUiIngress"] = resource("EC2::SecurityGroupIngress", {"GroupId": ref("JaegerSecurityGroup"), "CidrIp": ref("TraceUiCidr"), "IpProtocol": "tcp", "FromPort": 16686, "ToPort": 16686, "Description": "Jaeger UI access"}, Condition="HasTraceUiCidr")
R["JaegerDiscoveryService"] = resource("ServiceDiscovery::Service", {"Name": "jaeger", "NamespaceId": ref("DiscoveryNamespace"), "DnsConfig": {"RoutingPolicy": "MULTIVALUE", "DnsRecords": [{"Type": "A", "TTL": 10}]}, "HealthCheckCustomConfig": {"FailureThreshold": 1}})
R["JaegerTaskDefinition"] = resource("ECS::TaskDefinition", {"Family": "luxeretail-prod-jaeger", "RequiresCompatibilities": ["FARGATE"], "NetworkMode": "awsvpc", "Cpu": "256", "Memory": "1024", "ExecutionRoleArn": att("JaegerExecutionRole", "Arn"), "ContainerDefinitions": [{"Name": "jaeger", "Image": "quay.io/jaegertracing/jaeger:2.23.0", "Essential": True, "PortMappings": [{"ContainerPort": 4317, "Protocol": "tcp"}, {"ContainerPort": 4318, "Protocol": "tcp"}, {"ContainerPort": 16686, "Protocol": "tcp"}], "LogConfiguration": {"LogDriver": "awslogs", "Options": {"awslogs-group": ref("JaegerLogGroup"), "awslogs-region": ref("AWS::Region"), "awslogs-stream-prefix": "app"}}}]})
R["JaegerService"] = resource("ECS::Service", {"ServiceName": "jaeger", "Cluster": ref("Cluster"), "TaskDefinition": ref("JaegerTaskDefinition"), "DesiredCount": 1, "LaunchType": "FARGATE", "PlatformVersion": "1.4.0", "DeploymentConfiguration": {"MinimumHealthyPercent": 0, "MaximumPercent": 100, "DeploymentCircuitBreaker": {"Enable": True, "Rollback": True}}, "NetworkConfiguration": {"AwsvpcConfiguration": {"Subnets": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroups": [ref("JaegerSecurityGroup")], "AssignPublicIp": "ENABLED"}}, "ServiceRegistries": [{"RegistryArn": att("JaegerDiscoveryService", "Arn")}]})

# Auto-scaling for the two request-path services.
for service in ("api-gateway", "order-service"):
    sid = name(service)
    R[sid + "ScalingTarget"] = resource("ApplicationAutoScaling::ScalableTarget", {"MinCapacity": 1, "MaxCapacity": 2, "ResourceId": sub("service/${Cluster}/" + service), "ScalableDimension": "ecs:service:DesiredCount", "ServiceNamespace": "ecs"}, DependsOn=sid + "Service")
    R[sid + "ScalingPolicy"] = resource("ApplicationAutoScaling::ScalingPolicy", {"PolicyName": service + "-cpu60", "PolicyType": "TargetTrackingScaling", "ScalingTargetId": ref(sid + "ScalingTarget"), "TargetTrackingScalingPolicyConfiguration": {"TargetValue": 60, "PredefinedMetricSpecification": {"PredefinedMetricType": "ECSServiceAverageCPUUtilization"}, "ScaleOutCooldown": 120, "ScaleInCooldown": 300}})

# Alarms for every service and the database.
for service in SERVICES:
    sid = name(service)
    dims = [{"Name": "ClusterName", "Value": ref("Cluster")}, {"Name": "ServiceName", "Value": service}]
    R[sid + "DownAlarm"] = resource("CloudWatch::Alarm", {"AlarmName": f"luxeretail-prod-{service}-down", "AlarmDescription": f"No ECS metrics from {service}: tasks are not running", "Namespace": "AWS/ECS", "MetricName": "CPUUtilization", "Dimensions": dims, "Statistic": "Average", "Period": 60, "EvaluationPeriods": 3, "Threshold": 0, "ComparisonOperator": "LessThanOrEqualToThreshold", "TreatMissingData": "breaching", "AlarmActions": [ref("AlertTopic")], "OKActions": [ref("AlertTopic")]})
    for suffix, metric in (("cpu-high", "CPUUtilization"), ("memory-high", "MemoryUtilization")):
        R[sid + name(suffix) + "Alarm"] = resource("CloudWatch::Alarm", {"AlarmName": f"luxeretail-prod-{service}-{suffix}", "AlarmDescription": f"{service} {metric} above 85 percent", "Namespace": "AWS/ECS", "MetricName": metric, "Dimensions": dims, "Statistic": "Average", "Period": 300, "EvaluationPeriods": 2, "Threshold": 85, "ComparisonOperator": "GreaterThanThreshold", "TreatMissingData": "notBreaching", "AlarmActions": [ref("AlertTopic")]})
for suffix, metric, op, threshold, evals in (("cpu-high", "CPUUtilization", "GreaterThanThreshold", 80, 2), ("storage-low", "FreeStorageSpace", "LessThanThreshold", 2000000000, 1), ("connections-high", "DatabaseConnections", "GreaterThanThreshold", 50, 2)):
    R["Rds" + name(suffix) + "Alarm"] = resource("CloudWatch::Alarm", {"AlarmName": "luxeretail-prod-rds-" + suffix, "Namespace": "AWS/RDS", "MetricName": metric, "Dimensions": [{"Name": "DBInstanceIdentifier", "Value": ref("OrdersDatabase")}], "Statistic": "Average", "Period": 300, "EvaluationPeriods": evals, "Threshold": threshold, "ComparisonOperator": op, "AlarmActions": [ref("AlertTopic")]})

# Daily backups of the database and every table, kept 35 days.
R["BackupVault"] = resource("Backup::BackupVault", {"BackupVaultName": "luxeretail-prod"})
R["BackupRole"] = resource("IAM::Role", {"RoleName": "luxeretail-prod-backup", "AssumeRolePolicyDocument": policy([{"Effect": "Allow", "Principal": {"Service": "backup.amazonaws.com"}, "Action": "sts:AssumeRole"}]), "ManagedPolicyArns": [sub("arn:${AWS::Partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForBackup"), sub("arn:${AWS::Partition}:iam::aws:policy/service-role/AWSBackupServiceRolePolicyForRestores")]})
R["BackupPlan"] = resource("Backup::BackupPlan", {"BackupPlan": {"BackupPlanName": "luxeretail-prod-daily", "BackupPlanRule": [{"RuleName": "daily-35d", "TargetBackupVault": ref("BackupVault"), "ScheduleExpression": "cron(0 17 * * ? *)", "StartWindowMinutes": 60, "CompletionWindowMinutes": 180, "Lifecycle": {"DeleteAfterDays": 35}}]}})
R["BackupSelection"] = resource("Backup::BackupSelection", {"BackupPlanId": ref("BackupPlan"), "BackupSelection": {"SelectionName": "all-prod-data", "IamRoleArn": att("BackupRole", "Arn"), "Resources": [sub("arn:${AWS::Partition}:rds:${AWS::Region}:${AWS::AccountId}:db:luxeretail-prod-orders")] + [att("Table" + name(table), "Arn") for table in SCHEMAS]}})

# Account activity audit trail.
R["TrailBucket"] = resource("S3::Bucket", {"BucketName": sub("luxeretail-prod-trail-${AWS::AccountId}"), "BucketEncryption": {"ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}, "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}}, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
R["TrailBucketPolicy"] = resource("S3::BucketPolicy", {"Bucket": ref("TrailBucket"), "PolicyDocument": policy([
    {"Sid": "Acl", "Effect": "Allow", "Principal": {"Service": "cloudtrail.amazonaws.com"}, "Action": "s3:GetBucketAcl", "Resource": att("TrailBucket", "Arn")},
    {"Sid": "Write", "Effect": "Allow", "Principal": {"Service": "cloudtrail.amazonaws.com"}, "Action": "s3:PutObject", "Resource": sub("${TrailBucket.Arn}/AWSLogs/${AWS::AccountId}/*"), "Condition": {"StringEquals": {"s3:x-amz-acl": "bucket-owner-full-control"}}}])})
R["Trail"] = resource("CloudTrail::Trail", {"TrailName": "luxeretail-prod", "S3BucketName": ref("TrailBucket"), "IsLogging": True, "EnableLogFileValidation": True}, DependsOn="TrailBucketPolicy")

# Static frontend: private bucket served only through CloudFront.
R["FrontendBucket"] = resource("S3::Bucket", {"BucketName": sub("luxeretail-prod-frontend-${AWS::AccountId}"), "BucketEncryption": {"ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}, "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True}}, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
R["FrontendOac"] = resource("CloudFront::OriginAccessControl", {"OriginAccessControlConfig": {"Name": "luxeretail-prod-frontend-oac", "Description": "frontend bucket", "OriginAccessControlOriginType": "s3", "SigningBehavior": "always", "SigningProtocol": "sigv4"}})
R["FrontendDistribution"] = resource("CloudFront::Distribution", {"DistributionConfig": {
    "Comment": "luxeretail-prod frontend", "Enabled": True, "DefaultRootObject": "index.html", "PriceClass": "PriceClass_100", "HttpVersion": "http2and3",
    "Origins": [{"Id": "s3", "DomainName": sub("${FrontendBucket}.s3.${AWS::Region}.amazonaws.com"), "OriginAccessControlId": ref("FrontendOac"), "S3OriginConfig": {"OriginAccessIdentity": ""}}],
    "DefaultCacheBehavior": {"TargetOriginId": "s3", "ViewerProtocolPolicy": "redirect-to-https", "Compress": True, "CachePolicyId": "658327ea-f89d-4fab-a63d-7e88639e58f6", "AllowedMethods": ["GET", "HEAD"]},
    "CustomErrorResponses": [{"ErrorCode": 403, "ResponsePagePath": "/index.html", "ResponseCode": 200, "ErrorCachingMinTTL": 0}, {"ErrorCode": 404, "ResponsePagePath": "/index.html", "ResponseCode": 200, "ErrorCachingMinTTL": 0}]}})
R["FrontendBucketPolicy"] = resource("S3::BucketPolicy", {"Bucket": ref("FrontendBucket"), "PolicyDocument": policy([{"Sid": "CloudFrontRead", "Effect": "Allow", "Principal": {"Service": "cloudfront.amazonaws.com"}, "Action": "s3:GetObject", "Resource": sub("${FrontendBucket.Arn}/*"), "Condition": {"StringEquals": {"AWS:SourceArn": sub("arn:${AWS::Partition}:cloudfront::${AWS::AccountId}:distribution/${FrontendDistribution}")}}}])})

# GitHub Actions deploys the frontend with short-lived OIDC credentials, no stored keys.
R["GithubOidcProvider"] = resource("IAM::OIDCProvider", {"Url": "https://token.actions.githubusercontent.com", "ClientIdList": ["sts.amazonaws.com"]})
R["FrontendDeployRole"] = resource("IAM::Role", {"RoleName": "luxeretail-prod-frontend-deploy", "MaxSessionDuration": 3600,
    "AssumeRolePolicyDocument": policy([{"Effect": "Allow", "Principal": {"Federated": ref("GithubOidcProvider")}, "Action": "sts:AssumeRoleWithWebIdentity",
        "Condition": {"StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com", "token.actions.githubusercontent.com:sub": "repo:LuxeRetail@367019393/frontend@1490147681:environment:prod"}}}]),
    "Policies": [{"PolicyName": "PublishFrontend", "PolicyDocument": policy([
        allow("s3:ListBucket", att("FrontendBucket", "Arn")),
        allow(["s3:PutObject", "s3:DeleteObject", "s3:GetObject"], sub("${FrontendBucket.Arn}/*")),
        allow("cloudfront:CreateInvalidation", sub("arn:${AWS::Partition}:cloudfront::${AWS::AccountId}:distribution/${FrontendDistribution}"))])}]})
for _key in ("FrontendOac", "FrontendDistribution", "FrontendBucketPolicy"):
    R[_key]["DeletionPolicy"] = "Retain"  # the site must outlive a stack change
O["ClusterName"] = {"Value": ref("Cluster")}
O["FrontendDeployRoleArn"] = {"Value": att("FrontendDeployRole", "Arn")}
O["FrontendUrl"] = {"Value": sub("https://${FrontendDistribution.DomainName}")}
O["FrontendBucketName"] = {"Value": ref("FrontendBucket")}
O["FrontendDistributionId"] = {"Value": ref("FrontendDistribution")}
O["TracingEndpoint"] = {"Value": TRACE_ENDPOINT}
O["LoadBalancerDnsName"] = {"Value": att("LoadBalancer", "DNSName")}
O["ApiEndpoint"] = {"Value": att("HttpApi", "ApiEndpoint")}
O["UserPoolId"] = {"Value": ref("UserPool")}
O["WebClientId"] = {"Value": ref("WebClient")}
O["CognitoDomain"] = {"Value": sub("https://${UserPoolDomain}.auth.${AWS::Region}.amazoncognito.com")}
O["ImageBucketName"] = {"Value": ref("ImageBucketName")}
O["BackupBucketName"] = {"Value": ref("BackupBucketName")}
O["OrderQueueUrl"] = {"Value": ref("OrderQueue")}
O["DatabaseEndpoint"] = {"Value": att("OrdersDatabase", "Endpoint.Address")}
for service in SERVICES:
    O[name(service) + "GithubUserName"] = {"Value": ref(name(service) + "GithubUser")}

if __name__ == "__main__":
    output = HERE / "prod.json"
    output.write_text(json.dumps(t, indent=2) + "\n")
    print(f"Generated {output.name}: {len(R)} resources, {output.stat().st_size} bytes")
