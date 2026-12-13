"""Generate the trial CloudFormation stack from one readable Python definition.

Run: python cloudformation/build.py
No AWS credentials or third-party packages are needed to build the template.
"""
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCHEMAS = json.loads((HERE / "dynamodb-tables.json").read_text())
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
    "Description": "LuxeRetail trial backend, including product image delivery",
    "Parameters": {
        "GithubOwner": {"Type": "String", "AllowedPattern": "[A-Za-z0-9-]+", "Description": "Owner of six service repositories"},
        "AllowedIngressCidr": {"Type": "String", "AllowedPattern": r"(?!0\.0\.0\.0/0$)(\d{1,3}\.){3}\d{1,3}/\d{1,2}", "Description": "Your public IPv4 CIDR, usually /32"},
        "CertificateArn": {"Type": "String", "Default": "", "Description": "Validated ACM certificate in this region; empty exposes health paths only"},
        "BudgetEmail": {"Type": "String"},
        "SesFromEmail": {"Type": "String"},
        "CorsAllowedOrigins": {"Type": "String", "Default": "http://localhost:3000"},
        "CallbackUrl": {"Type": "String", "Default": "http://localhost:3000"},
        "MonthlyBudgetUsd": {"Type": "Number", "Default": 10, "MinValue": 1},
        "DesiredCount": {"Type": "Number", "Default": 0, "AllowedValues": [0, 1]},
        "EnablePitr": {"Type": "String", "Default": "false", "AllowedValues": ["true", "false"]},
        "ImageBucketName": {"Type": "String", "Description": "Globally unique, lowercase S3 name for public product images"},
        "BackupBucketName": {"Type": "String", "Description": "Globally unique, lowercase S3 name for private backups"},
        "GithubOidcProviderArn": {"Type": "String", "Description": "Existing GitHub OIDC provider ARN created in the bootstrap step"},
    },
    "Conditions": {
        "HasCertificate": {"Fn::Not": [{"Fn::Equals": [ref("CertificateArn"), ""]}]},
        "UsePitr": {"Fn::Equals": [ref("EnablePitr"), "true"]},
    },
    "Resources": {}, "Outputs": {},
}
R = t["Resources"]
O = t["Outputs"]

# Network: two public task/ALB subnets and two isolated database subnets.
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
R["AlbSecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": "Restricted client to ALB", "VpcId": ref("Vpc"), "SecurityGroupIngress": [
    {"IpProtocol": "tcp", "FromPort": {"Fn::If": ["HasCertificate", 443, 80]}, "ToPort": {"Fn::If": ["HasCertificate", 443, 80]}, "CidrIp": ref("AllowedIngressCidr")}
], "SecurityGroupEgress": [{"IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080, "CidrIp": "10.43.0.0/16"}]})
for service, port in SERVICES.items():
    sid = name(service)
    R[f"{sid}SecurityGroup"] = resource("EC2::SecurityGroup", {"GroupDescription": f"{service} task", "VpcId": ref("Vpc"), "SecurityGroupEgress": [{"IpProtocol": "-1", "CidrIp": "0.0.0.0/0"}]})
R["GatewayIngress"] = resource("EC2::SecurityGroupIngress", {"GroupId": ref("ApiGatewaySecurityGroup"), "SourceSecurityGroupId": ref("AlbSecurityGroup"), "IpProtocol": "tcp", "FromPort": 8080, "ToPort": 8080})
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
R["Alb"] = resource("ElasticLoadBalancingV2::LoadBalancer", {"Name": "luxeretail-trial", "Type": "application", "Scheme": "internet-facing", "Subnets": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroups": [ref("AlbSecurityGroup")], "LoadBalancerAttributes": [{"Key": "routing.http.drop_invalid_header_fields.enabled", "Value": "true"}]})
R["GatewayTargetGroup"] = resource("ElasticLoadBalancingV2::TargetGroup", {"Name": "luxeretail-trial-gateway", "VpcId": ref("Vpc"), "TargetType": "ip", "Protocol": "HTTP", "Port": 8080, "HealthCheckPath": "/actuator/health/readiness", "Matcher": {"HttpCode": "200"}, "HealthCheckIntervalSeconds": 30, "TargetGroupAttributes": [{"Key": "deregistration_delay.timeout_seconds", "Value": "30"}]})
R["AlbListener"] = resource("ElasticLoadBalancingV2::Listener", {"LoadBalancerArn": ref("Alb"), "Port": {"Fn::If": ["HasCertificate", 443, 80]}, "Protocol": {"Fn::If": ["HasCertificate", "HTTPS", "HTTP"]}, "Certificates": {"Fn::If": ["HasCertificate", [{"CertificateArn": ref("CertificateArn")}], {"Ref": "AWS::NoValue"}]}, "SslPolicy": {"Fn::If": ["HasCertificate", "ELBSecurityPolicy-TLS13-1-2-2021-06", {"Ref": "AWS::NoValue"}]}, "DefaultActions": [{"Type": "fixed-response", "FixedResponseConfig": {"StatusCode": "403", "ContentType": "text/plain", "MessageBody": "Use HTTPS for application traffic."}}]})
R["AlbListenerRule"] = resource("ElasticLoadBalancingV2::ListenerRule", {"ListenerArn": ref("AlbListener"), "Priority": 1, "Actions": [{"Type": "forward", "TargetGroupArn": ref("GatewayTargetGroup")}], "Conditions": [{"Field": "path-pattern", "PathPatternConfig": {"Values": {"Fn::If": ["HasCertificate", ["/*"], ["/actuator/health", "/actuator/health/*", "/health/*"]]}}}]})

# Identity and service-to-service OAuth.
R["UserPool"] = resource("Cognito::UserPool", {"UserPoolName": "luxeretail-trial", "UsernameAttributes": ["email"], "AutoVerifiedAttributes": ["email"], "UserPoolTier": "LITE", "Policies": {"PasswordPolicy": {"MinimumLength": 12, "RequireLowercase": True, "RequireUppercase": True, "RequireNumbers": True, "RequireSymbols": True}}})
R["UserPoolDomain"] = resource("Cognito::UserPoolDomain", {"Domain": sub("luxeretail-trial-${AWS::AccountId}"), "UserPoolId": ref("UserPool")})
R["WebClient"] = resource("Cognito::UserPoolClient", {"ClientName": "web", "UserPoolId": ref("UserPool"), "GenerateSecret": False, "AllowedOAuthFlowsUserPoolClient": True, "AllowedOAuthFlows": ["code"], "AllowedOAuthScopes": ["openid", "email", "profile"], "SupportedIdentityProviders": ["COGNITO"], "CallbackURLs": [ref("CallbackUrl")], "LogoutURLs": [ref("CallbackUrl")], "PreventUserExistenceErrors": "ENABLED", "ExplicitAuthFlows": ["ALLOW_USER_SRP_AUTH", "ALLOW_REFRESH_TOKEN_AUTH"]})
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
        gsis.append({"IndexName": g["name"], "KeySchema": gkeys, "Projection": {"ProjectionType": g["projection_type"]}, "ProvisionedThroughput": {"ReadCapacityUnits": 1, "WriteCapacityUnits": 1}})
    props = {"TableName": table, "AttributeDefinitions": attrs, "KeySchema": keys, "BillingMode": "PROVISIONED", "ProvisionedThroughput": {"ReadCapacityUnits": 1, "WriteCapacityUnits": 1}, "SSESpecification": {"SSEEnabled": True}, "PointInTimeRecoverySpecification": {"PointInTimeRecoveryEnabled": {"Fn::If": ["UsePitr", True, False]}}, "DeletionProtectionEnabled": True, "Tags": [{"Key": "OwnerService", "Value": schema["owner"]}]}
    if gsis: props["GlobalSecondaryIndexes"] = gsis
    R["Table" + name(table)] = resource("DynamoDB::Table", props, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")

# Database, queues, and buckets.
R["DatabaseSubnetGroup"] = resource("RDS::DBSubnetGroup", {"DBSubnetGroupDescription": "Private order database", "SubnetIds": [ref("DatabaseSubnet1"), ref("DatabaseSubnet2")]})
R["OrdersDatabase"] = resource("RDS::DBInstance", {"DBInstanceIdentifier": "luxeretail-trial-orders", "Engine": "postgres", "EngineVersion": "16", "DBInstanceClass": "db.t4g.micro", "AllocatedStorage": "20", "StorageType": "gp3", "StorageEncrypted": True, "DBName": "orders", "MasterUsername": "luxeretail", "ManageMasterUserPassword": True, "DBSubnetGroupName": ref("DatabaseSubnetGroup"), "VPCSecurityGroups": [ref("DatabaseSecurityGroup")], "PubliclyAccessible": False, "MultiAZ": False, "BackupRetentionPeriod": 1, "DeletionProtection": True}, DeletionPolicy="Snapshot", UpdateReplacePolicy="Snapshot")
R["OrderDlq"] = resource("SQS::Queue", {"QueueName": "luxeretail-trial-order-events-dlq", "MessageRetentionPeriod": 1209600, "SqsManagedSseEnabled": True})
R["OrderQueue"] = resource("SQS::Queue", {"QueueName": "luxeretail-trial-order-events", "VisibilityTimeout": 180, "ReceiveMessageWaitTimeSeconds": 20, "SqsManagedSseEnabled": True, "RedrivePolicy": {"deadLetterTargetArn": att("OrderDlq", "Arn"), "maxReceiveCount": 5}})
for bucket, param in (("Backup", "BackupBucketName"), ("ProductImages", "ImageBucketName")):
    R[bucket + "Bucket"] = resource("S3::Bucket", {"BucketName": ref(param), "BucketEncryption": {"ServerSideEncryptionConfiguration": [{"ServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]}, "PublicAccessBlockConfiguration": {"BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": bucket == "Backup", "RestrictPublicBuckets": bucket == "Backup"}, **({"VersioningConfiguration": {"Status": "Enabled"}} if bucket == "Backup" else {})}, DeletionPolicy="Retain", UpdateReplacePolicy="Retain")
    bucket_arn = sub("arn:${AWS::Partition}:s3:::${" + param + "}")
    statements = [{"Effect": "Deny", "Principal": "*", "Action": "s3:*", "Resource": [bucket_arn, join([bucket_arn, "/*"])], "Condition": {"Bool": {"aws:SecureTransport": "false"}}}]
    if bucket == "ProductImages": statements.append({"Effect": "Allow", "Principal": "*", "Action": "s3:GetObject", "Resource": join([bucket_arn, "/products/*"])})
    R[bucket + "BucketPolicy"] = resource("S3::BucketPolicy", {"Bucket": ref(bucket + "Bucket"), "PolicyDocument": policy(statements)})

R["Cluster"] = resource("ECS::Cluster", {"ClusterName": "luxeretail-trial"})
R["DiscoveryNamespace"] = resource("ServiceDiscovery::PrivateDnsNamespace", {"Name": "luxeretail.internal", "Vpc": ref("Vpc")})
ecs_trust = policy([{ "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"}, "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": ref("AWS::AccountId")}}}])
for service, port in SERVICES.items():
    sid = name(service)
    R[sid + "Repository"] = resource("ECR::Repository", {"RepositoryName": "luxeretail-trial/" + service, "ImageTagMutability": "IMMUTABLE", "ImageScanningConfiguration": {"ScanOnPush": True}, "EncryptionConfiguration": {"EncryptionType": "AES256"}, "LifecyclePolicy": {"LifecyclePolicyText": json.dumps({"rules": [{"rulePriority": 1, "description": "Remove untagged builds after one day", "selection": {"tagStatus": "untagged", "countType": "sinceImagePushed", "countUnit": "days", "countNumber": 1}, "action": {"type": "expire"}}]})}})
    R[sid + "LogGroup"] = resource("Logs::LogGroup", {"LogGroupName": "/ecs/luxeretail-trial/" + service, "RetentionInDays": 7})
    R[sid + "DiscoveryService"] = resource("ServiceDiscovery::Service", {"Name": service, "NamespaceId": ref("DiscoveryNamespace"), "DnsConfig": {"RoutingPolicy": "MULTIVALUE", "DnsRecords": [{"Type": "A", "TTL": 10}]}, "HealthCheckCustomConfig": {"FailureThreshold": 1}})
    R[sid + "ExecutionRole"] = resource("IAM::Role", {"RoleName": "luxeretail-trial-" + service + "-execution", "AssumeRolePolicyDocument": ecs_trust, "ManagedPolicyArns": [sub("arn:${AWS::Partition}:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy")], "Policies": []})
    R[sid + "TaskRole"] = resource("IAM::Role", {"RoleName": "luxeretail-trial-" + service + "-task", "AssumeRolePolicyDocument": ecs_trust, "Policies": []})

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
        param_arn = sub("arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/luxeretail-trial/" + service + "/cognito-client-secret")
        inline_policy(name(service) + "ExecutionRole", "ClientSecretRead", [allow("ssm:GetParameters", param_arn)])
    if service == "order-service":
        inline_policy("OrderServiceExecutionRole", "DatabaseSecretRead", [allow("secretsmanager:GetSecretValue", att("OrdersDatabase", "MasterUserSecret.SecretArn"))])
        inline_policy("OrderServiceTaskRole", "OrderQueueSend", [allow(["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:SendMessage"], att("OrderQueue", "Arn"))])
    if service == "notification-service":
        inline_policy("NotificationServiceTaskRole", "OrderQueueConsume", [allow(["sqs:GetQueueUrl", "sqs:GetQueueAttributes", "sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:ChangeMessageVisibility"], att("OrderQueue", "Arn"))])
        inline_policy("NotificationServiceTaskRole", "SendEmail", [allow("ses:SendEmail", sub("arn:${AWS::Partition}:ses:${AWS::Region}:${AWS::AccountId}:identity/${SesFromEmail}"))])
    if service == "product-service":
        inline_policy("ProductServiceTaskRole", "ProductImageWrite", [allow(["s3:PutObject", "s3:DeleteObject"], sub("arn:${AWS::Partition}:s3:::${ImageBucketName}/products/*"))])

common_env = {
    "SPRING_PROFILES_ACTIVE": "prod", "AWS_REGION": ref("AWS::Region"), "SERVER_ADDRESS": "0.0.0.0",
    "JAVA_TOOL_OPTIONS": "-XX:MaxRAMPercentage=65 -Djava.security.properties=/app/dns.security",
    "COGNITO_ISSUER_URI": sub("https://cognito-idp.${AWS::Region}.amazonaws.com/${UserPool}"),
    "COGNITO_CLIENT_ID": ref("WebClient"),
    "COGNITO_M2M_CLIENT_ID": join([ref(name(s) + "Client") if i == 0 else join([",", ref(name(s) + "Client")]) for i, s in enumerate(M2M)]),
    "USER_SERVICE_URL": "http://user-service.luxeretail.internal:8081",
    "PRODUCT_SERVICE_URL": "http://product-service.luxeretail.internal:8082",
    "PRODUCT_BASE_URL": "http://product-service.luxeretail.internal:8082",
    "INVENTORY_SERVICE_URL": "http://inventory-service.luxeretail.internal:8083",
    "INVENTORY_BASE_URL": "http://inventory-service.luxeretail.internal:8083",
    "ORDER_SERVICE_URL": "http://order-service.luxeretail.internal:8084",
    "NOTIFICATION_SERVICE_URL": "http://notification-service.luxeretail.internal:8085",
    "CORS_ALLOWED_ORIGINS": ref("CorsAllowedOrigins"), "AWS_SQS_ORDER_QUEUE": att("OrderQueue", "QueueName"),
    "DYNAMODB_LOCAL_ENDPOINT": "", "DYNAMODB_ENDPOINT": "",
}
for service, port in SERVICES.items():
    sid = name(service)
    env = dict(common_env)
    secrets = []
    if service == "order-service":
        env.update({"SPRING_DATASOURCE_URL": sub("jdbc:postgresql://${OrdersDatabase.Endpoint.Address}/orders?sslmode=require"), "SPRING_DATASOURCE_USERNAME": "luxeretail"})
        secrets.append({"Name": "SPRING_DATASOURCE_PASSWORD", "ValueFrom": join([att("OrdersDatabase", "MasterUserSecret.SecretArn"), ":password::"])})
    if service == "notification-service": env.update({"SES_FROM_EMAIL": ref("SesFromEmail"), "NOTIFICATION_CONSUMER_ENABLED": "true"})
    if service == "product-service": env.update({"PRODUCT_IMAGE_BUCKET": ref("ImageBucketName"), "PRODUCT_IMAGE_PUBLIC_BASE_URL": sub("https://${ImageBucketName}.s3.${AWS::Region}.amazonaws.com")})
    if service in M2M:
        env.update({"COGNITO_TOKEN_URL": sub("https://${UserPoolDomain}.auth.${AWS::Region}.amazoncognito.com/oauth2/token"), "COGNITO_SERVICE_CLIENT_ID": ref(sid + "Client"), "COGNITO_SERVICE_SCOPE": M2M[service]})
        secrets.append({"Name": "COGNITO_SERVICE_CLIENT_SECRET", "ValueFrom": sub("arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}:parameter/luxeretail-trial/" + service + "/cognito-client-secret")})
    R[sid + "TaskDefinition"] = resource("ECS::TaskDefinition", {"Family": "luxeretail-trial-" + service, "RequiresCompatibilities": ["FARGATE"], "NetworkMode": "awsvpc", "Cpu": "256", "Memory": "1024", "ExecutionRoleArn": att(sid + "ExecutionRole", "Arn"), "TaskRoleArn": att(sid + "TaskRole", "Arn"), "ContainerDefinitions": [{"Name": service, "Image": sub("${AWS::AccountId}.dkr.ecr.${AWS::Region}.amazonaws.com/luxeretail-trial/" + service + ":bootstrap"), "Essential": True, "PortMappings": [{"ContainerPort": port, "Protocol": "tcp"}], "Environment": [string_env(k, v) for k, v in env.items()], "Secrets": secrets, "HealthCheck": {"Command": ["CMD-SHELL", f"curl --fail --silent http://localhost:{port}/actuator/health/readiness > /dev/null || exit 1"], "Interval": 30, "Timeout": 5, "Retries": 3, "StartPeriod": 120}, "LogConfiguration": {"LogDriver": "awslogs", "Options": {"awslogs-group": ref(sid + "LogGroup"), "awslogs-region": ref("AWS::Region"), "awslogs-stream-prefix": "app"}}}]})
    service_props = {"ServiceName": service, "Cluster": ref("Cluster"), "TaskDefinition": ref(sid + "TaskDefinition"), "DesiredCount": ref("DesiredCount"), "LaunchType": "FARGATE", "PlatformVersion": "1.4.0", "DeploymentConfiguration": {"MinimumHealthyPercent": 100, "MaximumPercent": 200, "DeploymentCircuitBreaker": {"Enable": True, "Rollback": True}}, "NetworkConfiguration": {"AwsvpcConfiguration": {"Subnets": [ref("PublicSubnet1"), ref("PublicSubnet2")], "SecurityGroups": [ref(sid + "SecurityGroup")], "AssignPublicIp": "ENABLED"}}, "ServiceRegistries": [{"RegistryArn": att(sid + "DiscoveryService", "Arn")}]}
    if service == "api-gateway":
        service_props["LoadBalancers"] = [{"TargetGroupArn": ref("GatewayTargetGroup"), "ContainerName": service, "ContainerPort": port}]
        service_props["HealthCheckGracePeriodSeconds"] = 180
    R[sid + "Service"] = resource("ECS::Service", service_props, DependsOn=["AlbListenerRule"] if service == "api-gateway" else [])

# One GitHub OIDC role per service; the infrastructure deploy role is bootstrapped manually.
for service in SERVICES:
    sid = name(service)
    trust = policy([{ "Effect": "Allow", "Principal": {"Federated": ref("GithubOidcProviderArn")}, "Action": "sts:AssumeRoleWithWebIdentity", "Condition": {"StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com", "token.actions.githubusercontent.com:sub": sub("repo:${GithubOwner}/" + service + ":environment:trial")}}}])
    statements = [allow("ecr:GetAuthorizationToken", "*"), allow(["ecr:BatchCheckLayerAvailability", "ecr:CompleteLayerUpload", "ecr:InitiateLayerUpload", "ecr:PutImage", "ecr:UploadLayerPart", "ecr:DescribeImages", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], att(sid + "Repository", "Arn")), allow(["ecs:RegisterTaskDefinition", "ecs:DescribeTaskDefinition"], "*"), allow(["ecs:UpdateService", "ecs:DescribeServices"], ref(sid + "Service")), allow("iam:PassRole", [att(sid + "ExecutionRole", "Arn"), att(sid + "TaskRole", "Arn")], Condition={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}})]
    if service in ("user-service", "product-service", "inventory-service", "notification-service"):
        arns = [att("Table" + name(table), "Arn") for table, schema in SCHEMAS.items() if schema["owner"] == service]
        statements.append(allow(["dynamodb:CreateTable", "dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Scan", "dynamodb:Query", "dynamodb:BatchWriteItem", "dynamodb:TransactWriteItems"], arns))
    R[sid + "GithubRole"] = resource("IAM::Role", {"RoleName": "luxeretail-trial-" + service + "-github", "AssumeRolePolicyDocument": trust, "Policies": [{"PolicyName": "Deploy", "PolicyDocument": policy(statements)}]})

for item in R.values():
    if item["Type"] == "AWS::IAM::Role" and item["Properties"].get("Policies") == []:
        del item["Properties"]["Policies"]

R["AlertTopic"] = resource("SNS::Topic", {"TopicName": "luxeretail-trial-alerts"})
R["AlertSubscription"] = resource("SNS::Subscription", {"Protocol": "email", "Endpoint": ref("BudgetEmail"), "TopicArn": ref("AlertTopic")})
R["MonthlyBudget"] = resource("Budgets::Budget", {"Budget": {"BudgetName": "luxeretail-trial", "BudgetType": "COST", "TimeUnit": "MONTHLY", "BudgetLimit": {"Amount": ref("MonthlyBudgetUsd"), "Unit": "USD"}, "CostTypes": {"IncludeCredit": False, "IncludeRefund": False}}, "NotificationsWithSubscribers": [{"Notification": {"NotificationType": "ACTUAL", "ComparisonOperator": "GREATER_THAN", "Threshold": 50, "ThresholdType": "PERCENTAGE"}, "Subscribers": [{"SubscriptionType": "EMAIL", "Address": ref("BudgetEmail")}]}, {"Notification": {"NotificationType": "FORECASTED", "ComparisonOperator": "GREATER_THAN", "Threshold": 100, "ThresholdType": "PERCENTAGE"}, "Subscribers": [{"SubscriptionType": "EMAIL", "Address": ref("BudgetEmail")}]}]})
R["DlqAlarm"] = resource("CloudWatch::Alarm", {"AlarmName": "luxeretail-trial-dlq-not-empty", "Namespace": "AWS/SQS", "MetricName": "ApproximateNumberOfMessagesVisible", "Dimensions": [{"Name": "QueueName", "Value": att("OrderDlq", "QueueName")}], "ComparisonOperator": "GreaterThanThreshold", "Threshold": 0, "EvaluationPeriods": 1, "Period": 60, "Statistic": "Maximum", "TreatMissingData": "notBreaching", "AlarmActions": [ref("AlertTopic")]})
R["GatewayErrorAlarm"] = resource("CloudWatch::Alarm", {"AlarmName": "luxeretail-trial-gateway-errors", "Namespace": "AWS/ApplicationELB", "MetricName": "HTTPCode_Target_5XX_Count", "Dimensions": [{"Name": "LoadBalancer", "Value": att("Alb", "LoadBalancerFullName")}], "ComparisonOperator": "GreaterThanThreshold", "Threshold": 5, "EvaluationPeriods": 1, "Period": 300, "Statistic": "Sum", "TreatMissingData": "notBreaching", "AlarmActions": [ref("AlertTopic")]})
R["Dashboard"] = resource("CloudWatch::Dashboard", {"DashboardName": "luxeretail-trial", "DashboardBody": sub('{"widgets":[{"type":"metric","x":0,"y":0,"width":12,"height":6,"properties":{"title":"API latency","region":"${AWS::Region}","metrics":[["AWS/ApplicationELB","TargetResponseTime","LoadBalancer","${Alb.LoadBalancerFullName}"]],"period":300,"stat":"Average"}}]}')})

O["ClusterName"] = {"Value": ref("Cluster")}
O["AlbDnsName"] = {"Value": att("Alb", "DNSName")}
O["UserPoolId"] = {"Value": ref("UserPool")}
O["WebClientId"] = {"Value": ref("WebClient")}
O["CognitoDomain"] = {"Value": sub("https://${UserPoolDomain}.auth.${AWS::Region}.amazoncognito.com")}
O["ImageBucketName"] = {"Value": ref("ImageBucketName")}
O["BackupBucketName"] = {"Value": ref("BackupBucketName")}
O["OrderQueueUrl"] = {"Value": ref("OrderQueue")}
O["DatabaseEndpoint"] = {"Value": att("OrdersDatabase", "Endpoint.Address")}
for service in SERVICES:
    O[name(service) + "GithubRoleArn"] = {"Value": att(name(service) + "GithubRole", "Arn")}

if __name__ == "__main__":
    output = HERE / "trial.json"
    output.write_text(json.dumps(t, indent=2) + "\n")
    print(f"Generated {output.name}: {len(R)} resources, {output.stat().st_size} bytes")
