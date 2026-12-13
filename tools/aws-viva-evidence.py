#!/usr/bin/env python3
"""Collect live evidence for the LuxeRetail single-host (EC2 + Docker Compose) demo.

The deployment runs on one EC2 instance. The images live in that host's Docker
daemon, so the AWS console cannot show them unless they are also pushed to ECR.
This tool produces the evidence pack used in the viva:

  * AWS inventory (EC2, VPC, subnet, EIP, security group, IAM role, SSM, ECR,
    ECS/DynamoDB/SQS state) -> aws-inventory.json / aws-inventory.md
  * `docker ps`, `docker images`, `docker compose ps`, health probes, git SHAs,
    bootstrap log -> host-evidence.txt
  * PostgreSQL (`orders` schema via `psql`) and the four DynamoDB Local databases
    (tables, keys, item counts via a throwaway `amazon/aws-cli` container) ->
    db-inventory.json / db-inventory.md / db-inventory.txt
  * machine-readable PASS/FAIL checks -> checks.json
  * a human summary + AWS console deep links -> summary.md

Usage (Windows PowerShell, from infrastructure-service/):

    python tools/aws-viva-evidence.py
    python tools/aws-viva-evidence.py --profile luxeretail --region ap-southeast-2

Requires: boto3, the instance role allowing SSM (already attached) and an
operator identity that may call ec2:Describe*, ssm:SendCommand, ecr:Describe*.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import json
import pathlib
import re
import sys
import time
import urllib.error
import urllib.request

import boto3
from botocore.exceptions import BotoCoreError, ClientError

SERVICES = [
    "api-gateway",
    "user-service",
    "product-service",
    "inventory-service",
    "order-service",
    "notification-service",
    "frontend",
]
EXPECTED_CONTAINERS = 14
SERVICE_HEALTH = ["user-service", "product-service", "inventory-service", "order-service", "notification-service"]
BRANCH = "backup"
COMPOSE = (
    "docker compose -f compose.yaml -f deploy/ec2/compose.prod.yaml "
    "--env-file /opt/luxeretail/.env"
)

HOST_SCRIPT = r"""
set -u
COMPOSE_DIR=/opt/luxeretail/infrastructure-service
EXTRA_ENV=""
[ -f /opt/luxeretail/tokens.env ] && EXTRA_ENV="--env-file /opt/luxeretail/tokens.env"
compose() { ( cd "$COMPOSE_DIR" && sudo docker compose -f compose.yaml -f deploy/ec2/compose.prod.yaml \
  --env-file /opt/luxeretail/.env $EXTRA_ENV "$@" ); }

echo "### hostname"; hostname; uptime
echo; echo "### kernel"; uname -srm
echo; echo "### container count"; sudo docker ps -q | wc -l
echo; echo "### docker ps"; sudo docker ps --format 'table {{.Names}}\t{{.Image}}\t{{.Status}}'
echo; echo "### docker images"; sudo docker images --format 'table {{.Repository}}\t{{.Tag}}\t{{.ID}}\t{{.Size}}\t{{.CreatedSince}}'
echo; echo "### compose ps"; compose ps
echo; echo "### compose images"; compose images
echo; echo "### docker system df"; sudo docker system df
echo; echo "### docker stats (snapshot)"; sudo docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}' | head -20
echo; echo "### gateway health"
for p in /actuator/health /health/user-service /health/product-service /health/inventory-service /health/order-service /health/notification-service; do
  code=$(curl -s -o /tmp/h.body -w '%{http_code}' "http://127.0.0.1:8080$p" || echo 000)
  body=$(head -c 160 /tmp/h.body 2>/dev/null | tr -d '\n')
  echo "$p -> $code $body"
done
echo; echo "### direct service health"
for pair in user-service:8081 product-service:8082 inventory-service:8083 order-service:8084 notification-service:8085; do
  name=${pair%%:*}; port=${pair##*:}
  body=$(sudo docker run --rm --network luxeretail_default curlimages/curl:latest -fsS --max-time 5 "http://$name:$port/actuator/health" 2>/dev/null || echo unavailable)
  echo "$name -> $body"
done
echo; echo "### frontend root (first 200 bytes)"
curl -s --max-time 10 http://127.0.0.1:3000/ | head -c 200; echo
echo; echo "### git commits"
for r in api-gateway user-service product-service inventory-service order-service notification-service frontend infrastructure-service; do
  printf '%-24s %s %s\n' "$r" "$(git -C /opt/luxeretail/$r rev-parse --short HEAD 2>/dev/null || echo missing)" \
    "$(git -C /opt/luxeretail/$r rev-parse --abbrev-ref HEAD 2>/dev/null || echo -)"
done
echo; echo "### disk"; df -h / | tail -1
echo; echo "### ecr credential check"
aws sts get-caller-identity --query Arn --output text 2>/dev/null || echo "no instance-role credentials"
echo; echo "### bootstrap log (tail 80)"; tail -n 80 /var/log/luxeretail-bootstrap.log 2>/dev/null || echo "no bootstrap log"
"""

DB_SCRIPT = r'''
cat > /tmp/luxeretail-db-inventory.py <<'PY'
import base64
import datetime
import gzip
import json
import os
import subprocess

PG_FALLBACK = "luxeretail-postgres-1"
PG_USER_DEFAULT = "luxeretail"
PG_PASSWORD_DEFAULT = "local-orders"
AWS_CLI_IMAGE = "amazon/aws-cli:latest"
DYNAMO = [
    ("user", "user-service", 8002, "luxeretail-user-db-1"),
    ("product", "product-service", 8000, "luxeretail-product-db-1"),
    ("inventory", "inventory-service", 8003, "luxeretail-inventory-db-1"),
    ("notification", "notification-service", 8004, "luxeretail-notification-db-1"),
]
SAMPLES = {
    "orders": (
        ["order_number", "status", "currency", "total_minor", "created_at"],
        "select order_number, status, currency, total_minor, created_at from orders order by created_at desc limit 5",
    ),
    "order_items": (
        ["order_id", "line_no", "sku", "product_name", "quantity", "line_total_minor"],
        "select order_id, line_no, sku, product_name, quantity, line_total_minor from order_items order by order_id, line_no limit 8",
    ),
    "order_status_history": (
        ["order_id", "from_status", "to_status", "changed_at"],
        "select order_id, from_status, to_status, changed_at from order_status_history order by changed_at desc limit 8",
    ),
    "order_outbox": (
        ["event_type", "published", "attempt_count", "occurred_at"],
        "select event_type, published_at is not null as published, attempt_count, occurred_at from order_outbox order by occurred_at desc limit 8",
    ),
    "flyway_schema_history": (
        ["version", "description", "success", "installed_on"],
        "select version, description, success, installed_on from flyway_schema_history order by installed_rank",
    ),
}


def run(args, timeout=180):
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return done.returncode, done.stdout.strip(), done.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def env_value(path, key, default):
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:]
                if line.startswith(key + "="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return default


def discover(port, fallback):
    code, out, _ = run(["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"])
    if code == 0:
        needle = "127.0.0.1:%d->" % port
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 2 and needle in parts[1]:
                return parts[0]
    return fallback


def rows(container, user, password, db, sql, columns):
    code, out, err = run([
        "docker", "exec", "-e", "PGPASSWORD=" + password, container,
        "psql", "-h", "127.0.0.1", "-U", user, "-d", db,
        "-At", "-F", "\t", "-c", sql,
    ])
    if code != 0:
        return {"error": (err or "psql failed")[:400]}
    result = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < len(columns):
            parts += [""] * (len(columns) - len(parts))
        result.append({name: parts[index][:300] for index, name in enumerate(columns)})
    return result


def aws(endpoint, *args):
    command = [
        "docker", "run", "--rm", "--network", "host",
        "-e", "AWS_ACCESS_KEY_ID=local",
        "-e", "AWS_SECRET_ACCESS_KEY=local",
        "-e", "AWS_DEFAULT_REGION=us-east-1",
        AWS_CLI_IMAGE, "dynamodb",
    ] + list(args) + ["--endpoint-url", endpoint, "--output", "json"]
    code, out, err = run(command, timeout=240)
    if code != 0:
        return None, (err or "aws cli failed")[:400]
    try:
        return json.loads(out or "{}"), None
    except ValueError as exc:
        return None, str(exc)


def key_list(table):
    types = {
        attribute.get("AttributeName"): attribute.get("AttributeType")
        for attribute in table.get("AttributeDefinitions", [])
    }
    return [
        {
            "name": key.get("AttributeName"),
            "type": types.get(key.get("AttributeName")),
            "role": key.get("KeyType"),
        }
        for key in table.get("KeySchema", [])
    ]


pg_user = env_value("/opt/luxeretail/.env", "POSTGRES_USER", PG_USER_DEFAULT)
pg_password = env_value("/opt/luxeretail/.env", "POSTGRES_PASSWORD", PG_PASSWORD_DEFAULT)
pg_container = discover(5432, PG_FALLBACK)

result = {
    "collectedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "postgres": {
        "container": pg_container,
        "user": pg_user,
        "databases": [],
        "orders": {"tables": []},
    },
    "dynamodb": {"services": {}},
}

listing = rows(pg_container, pg_user, pg_password, "postgres",
               "select datname from pg_database where not datistemplate and datallowconn order by datname",
               ["name"])
if isinstance(listing, dict):
    result["postgres"]["error"] = listing["error"]
else:
    result["postgres"]["databases"] = [row["name"] for row in listing]

if "error" not in result["postgres"]:
    tables = rows(pg_container, pg_user, pg_password, "orders",
                  "select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace "
                  "where n.nspname = 'public' and c.relkind in ('r','p') order by c.relname",
                  ["name"])
    if isinstance(tables, dict):
        result["postgres"]["orders"]["error"] = tables["error"]
    else:
        for table in tables:
            name = table["name"]
            quoted = 'public."' + name.replace('"', '""') + '"'
            count = rows(pg_container, pg_user, pg_password, "orders",
                         "select count(*) from " + quoted, ["rows"])
            size = rows(pg_container, pg_user, pg_password, "orders",
                        "select pg_size_pretty(pg_total_relation_size(to_regclass('" + quoted.replace("'", "''") + "')))",
                        ["size"])
            columns = rows(pg_container, pg_user, pg_password, "orders",
                           "select column_name, data_type, is_nullable, coalesce(column_default, '') "
                           "from information_schema.columns where table_schema = 'public' and table_name = '"
                           + name.replace("'", "''") + "' order by ordinal_position",
                           ["column", "type", "nullable", "default"])
            entry = {
                "name": name,
                "rows": count[0]["rows"] if isinstance(count, list) and count else None,
                "size": size[0]["size"] if isinstance(size, list) and size else None,
                "columns": columns if isinstance(columns, list) else [],
            }
            if name in SAMPLES:
                names, sql = SAMPLES[name]
                sample = rows(pg_container, pg_user, pg_password, "orders", sql, names)
                entry["sample"] = sample if isinstance(sample, list) else []
            result["postgres"]["orders"]["tables"].append(entry)

for service, application, port, fallback in DYNAMO:
    container = discover(port, fallback)
    endpoint = "http://127.0.0.1:%d" % port
    entry = {
        "application": application,
        "container": container,
        "endpoint": endpoint,
        "reachable": False,
        "tables": [],
    }
    table_list, error = aws(endpoint, "list-tables")
    if table_list is None:
        entry["error"] = error
    else:
        entry["reachable"] = True
        for name in sorted(table_list.get("TableNames", [])):
            table_entry = {"name": name}
            described, describe_error = aws(endpoint, "describe-table", "--table-name", name)
            if described and described.get("Table"):
                table = described["Table"]
                table_entry["status"] = table.get("TableStatus")
                table_entry["keys"] = key_list(table)
                table_entry["reportedItemCount"] = table.get("ItemCount")
                table_entry["sizeBytes"] = table.get("TableSizeBytes")
                table_entry["globalSecondaryIndexes"] = [
                    index.get("IndexName") for index in table.get("GlobalSecondaryIndexes", [])
                ]
            elif describe_error:
                table_entry["describeError"] = describe_error
            counted, count_error = aws(endpoint, "scan", "--table-name", name, "--select", "COUNT")
            if counted is not None:
                table_entry["itemCount"] = counted.get("Count")
            elif count_error:
                table_entry["countError"] = count_error
            entry["tables"].append(table_entry)
    result["dynamodb"]["services"][service] = entry

print("=== DB_SUMMARY ===")
pg = result["postgres"]
print("postgres container=%s user=%s databases=%s" % (
    pg.get("container"), pg.get("user"), ",".join(pg.get("databases", [])) or "-"))
for table in pg.get("orders", {}).get("tables", []):
    print("  orders.%-24s rows=%-6s size=%s" % (
        table.get("name"), table.get("rows"), table.get("size")))
for service, entry in result["dynamodb"]["services"].items():
    summary = ", ".join(
        "%s=%s" % (table.get("name"), table.get("itemCount"))
        for table in entry.get("tables", [])
    )
    print("dynamodb %-12s container=%s reachable=%s tables=%s" % (
        service, entry.get("container"), entry.get("reachable"), summary or "-"))
print("=== DB_INVENTORY_GZIP_B64 ===")
payload = json.dumps(result, separators=(",", ":"), default=str).encode("utf-8")
print(base64.b64encode(gzip.compress(payload)).decode("ascii"))
PY
# The .env file is 0600 root-owned and docker needs root on the host.
sudo python3 /tmp/luxeretail-db-inventory.py
'''

DYNAMODB_TABLES = {
    "user": [
        "auth_principals",
        "roles",
        "role_permissions",
        "role_assignments",
        "authorization_audit",
        "customers",
        "customer_addresses",
        "customer_email_claims",
        "employees",
    ],
    "product": ["categories", "products", "product_variants", "product_schema_migrations"],
    "inventory": ["inventory_locations", "stock", "stock_reservations"],
    "notification": ["notification_deliveries"],
}

EXPECTED_PG_TABLES = {
    "orders",
    "order_items",
    "order_addresses",
    "order_status_history",
    "order_outbox",
    "flyway_schema_history",
}


def iso_now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def http_probe(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "luxeretail-viva-evidence"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(65536).decode("utf-8", "replace")
            return {"url": url, "status": r.status, "via": r.headers.get("Via"), "body": body}
    except urllib.error.HTTPError as e:
        return {"url": url, "status": e.code, "via": e.headers.get("Via"), "body": e.read(512).decode("utf-8", "replace")}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"url": url, "status": None, "error": str(e)}


def ssm_run(ssm, instance_id: str, script: str, timeout: int = 420) -> dict:
    resp = ssm.send_command(
        InstanceIds=[instance_id],
        DocumentName="AWS-RunShellScript",
        Parameters={"commands": [script]},
        TimeoutSeconds=timeout,
        Comment="LuxeRetail viva evidence collection",
    )
    command_id = resp["Command"]["CommandId"]
    deadline = time.time() + timeout + 60
    status = "Pending"
    while time.time() < deadline:
        inv = ssm.get_command_invocation(CommandId=command_id, InstanceId=instance_id)
        status = inv["Status"]
        if status in ("Success", "Failed", "Cancelled", "TimedOut"):
            return {
                "commandId": command_id,
                "status": status,
                "stdout": inv.get("StandardOutputContent", ""),
                "stderr": inv.get("StandardErrorContent", ""),
            }
        time.sleep(3)
    return {"commandId": command_id, "status": "Timeout", "stdout": "", "stderr": "poller timed out"}


def tag(instance: dict, key: str) -> str | None:
    for t in instance.get("Tags", []):
        if t["Key"] == key:
            return t["Value"]
    return None


def find_instance(ec2, instance_id: str | None, name_tag: str) -> dict:
    if instance_id:
        filters = [{"Name": "instance-id", "Values": [instance_id]}]
    else:
        filters = [
            {"Name": "tag:Name", "Values": [name_tag]},
            {"Name": "instance-state-name", "Values": ["running", "stopped"]},
        ]
    reservations = ec2.describe_instances(Filters=filters)["Reservations"]
    instances = [i for r in reservations for i in r["Instances"]]
    if not instances:
        raise SystemExit(f"No instance found (id={instance_id} tag={name_tag})")
    return instances[0]


def collect_aws(session, instance: dict) -> dict:
    ec2 = session.client("ec2")
    iam = session.client("iam")
    ssm = session.client("ssm")
    ecr = session.client("ecr")
    ecs = session.client("ecs")
    ddb = session.client("dynamodb")
    sqs = session.client("sqs")
    sts = session.client("sts")

    iid = instance["InstanceId"]
    vpc_id = instance["VpcId"]
    inventory: dict = {
        "collectedAt": iso_now(),
        "region": session.region_name,
        "identity": sts.get_caller_identity(),
        "instance": {
            "id": iid,
            "name": tag(instance, "Name"),
            "state": instance["State"]["Name"],
            "type": instance["InstanceType"],
            "ami": instance["ImageId"],
            "privateIp": instance.get("PrivateIpAddress"),
            "publicIp": instance.get("PublicIpAddress"),
            "launched": instance["LaunchTime"].isoformat(),
            "availabilityZone": instance["Placement"]["AvailabilityZone"],
            "instanceProfile": instance.get("IamInstanceProfile", {}).get("Arn"),
            "tags": {t["Key"]: t["Value"] for t in instance.get("Tags", [])},
        },
        "vpc": {},
        "subnet": {},
        "securityGroup": {},
        "elasticIp": {},
        "iamRole": {},
        "ssm": {},
        "ecr": {},
        "ecs": {"clusters": []},
        "dynamodb": {"tables": []},
        "sqs": {"queues": []},
    }

    vpc = ec2.describe_vpcs(VpcIds=[vpc_id])["Vpcs"][0]
    inventory["vpc"] = {
        "id": vpc["VpcId"],
        "cidr": vpc["CidrBlock"],
        "name": next((t["Value"] for t in vpc.get("Tags", []) if t["Key"] == "Name"), None),
    }
    subnet = ec2.describe_subnets(SubnetIds=[instance["SubnetId"]])["Subnets"][0]
    inventory["subnet"] = {
        "id": subnet["SubnetId"],
        "cidr": subnet["CidrBlock"],
        "az": subnet["AvailabilityZone"],
        "publicIpOnLaunch": subnet.get("MapPublicIpOnLaunch"),
    }
    sg_ids = [g["GroupId"] for g in instance.get("SecurityGroups", [])]
    inventory["securityGroup"] = {
        "groups": [
            {
                "id": g["GroupId"],
                "name": g["GroupName"],
                "ingress": [
                    {
                        "protocol": p.get("IpProtocol"),
                        "fromPort": p.get("FromPort"),
                        "toPort": p.get("ToPort"),
                        "sources": [c.get("CidrIp") or c.get("GroupId") for c in p.get("IpRanges", []) + p.get("Ipv6Ranges", []) + p.get("UserIdGroupPairs", [])],
                    }
                    for p in g.get("IpPermissions", [])
                ],
                "egressAll": any(p.get("IpProtocol") == "-1" for p in g.get("IpPermissionsEgress", [])),
            }
            for g in ec2.describe_security_groups(GroupIds=sg_ids)["SecurityGroups"]
        ]
    }
    public_ip = instance.get("PublicIpAddress")
    if public_ip:
        addrs = ec2.describe_addresses(Filters=[{"Name": "public-ip", "Values": [public_ip]}])["Addresses"]
        if addrs:
            a = addrs[0]
            inventory["elasticIp"] = {"publicIp": a.get("PublicIp"), "allocationId": a.get("AllocationId"), "instanceId": a.get("InstanceId")}

    profile_arn = instance.get("IamInstanceProfile", {}).get("Arn")
    if profile_arn:
        profile_name = profile_arn.rsplit("/", 1)[-1]
        try:
            profile = iam.get_instance_profile(InstanceProfileName=profile_name)["InstanceProfile"]
            role_name = profile["Roles"][0]["RoleName"]
            role = iam.get_role(RoleName=role_name)["Role"]
            inventory["iamRole"] = {
                "name": role_name,
                "arn": role["Arn"],
                "attachedPolicies": [
                    p["PolicyName"] for p in iam.list_attached_role_policies(RoleName=role_name)["AttachedPolicies"]
                ],
                "inlinePolicies": iam.list_role_policies(RoleName=role_name)["PolicyNames"],
            }
        except ClientError as e:
            inventory["iamRole"] = {"error": str(e)}

    try:
        info = ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [iid]}]
        )["InstanceInformationList"]
        inventory["ssm"] = {
            "pingStatus": info[0]["PingStatus"] if info else "NotFound",
            "platform": info[0].get("PlatformName") if info else None,
            "agentVersion": info[0].get("AgentVersion") if info else None,
        }
    except ClientError as e:
        inventory["ssm"] = {"error": str(e)}

    for repo in ecr.describe_repositories()["repositories"]:
        name = repo["repositoryName"]
        try:
            details = ecr.describe_images(repositoryName=name)["imageDetails"]
        except ClientError:
            details = []
        inventory["ecr"][name] = {
            "uri": repo["repositoryUri"],
            "scanOnPush": repo["imageScanningConfiguration"]["scanOnPush"],
            "images": [
                {
                    "tags": d.get("imageTags", []),
                    "sizeBytes": d.get("imageSizeInBytes"),
                    "pushedAt": d.get("imagePushedAt").isoformat() if d.get("imagePushedAt") else None,
                }
                for d in details
            ],
        }

    clusters = ecs.list_clusters()["clusterArns"]
    inventory["ecs"]["clusters"] = clusters
    inventory["ecs"]["services"] = {}
    for arn in clusters:
        inventory["ecs"]["services"][arn] = ecs.list_services(cluster=arn).get("serviceArns", [])

    try:
        inventory["dynamodb"]["tables"] = ddb.list_tables().get("TableNames", [])
    except ClientError as e:
        inventory["dynamodb"]["error"] = str(e)
    try:
        inventory["sqs"]["queues"] = sqs.list_queues().get("QueueUrls", [])
    except ClientError as e:
        inventory["sqs"]["error"] = str(e)

    return inventory


def render_inventory_md(inv: dict) -> str:
    i = inv["instance"]
    lines = [
        f"# AWS inventory - {inv['collectedAt']}",
        "",
        f"Account `{inv['identity']['Account']}` | region `{inv['region']}` | caller `{inv['identity']['Arn']}`",
        "",
        "## EC2",
        "",
        "| Field | Value |",
        "|---|---|",
        f"| Instance | `{i['id']}` ({i['name']}) |",
        f"| State / type | {i['state']} / {i['type']} |",
        f"| Public IP (EIP) | {i['publicIp']} |",
        f"| Private IP / AZ | {i['privateIp']} / {i['availabilityZone']} |",
        f"| AMI | `{i['ami']}` |",
        f"| Launched | {i['launched']} |",
        f"| VPC / subnet | {inv['vpc'].get('id')} `{inv['vpc'].get('cidr')}` / {inv['subnet'].get('id')} `{inv['subnet'].get('cidr')}` |",
        f"| IAM role | `{inv['iamRole'].get('name')}` attached={inv['iamRole'].get('attachedPolicies')} inline={inv['iamRole'].get('inlinePolicies')} |",
        f"| SSM | {inv['ssm'].get('pingStatus')} (agent {inv['ssm'].get('agentVersion')}) |",
        "",
        "## Security group ingress",
        "",
    ]
    for g in inv["securityGroup"].get("groups", []):
        for rule in g["ingress"]:
            lines.append(f"- `{g['id']}` {rule['protocol']} {rule['fromPort']}-{rule['toPort']} from {rule['sources']}")
    lines += ["", "## ECR repositories", "", "| Repository | Images | Tags |", "|---|---|---|"]
    for name, repo in sorted(inv["ecr"].items()):
        tags = "; ".join(", ".join(img["tags"]) or "(untagged)" for img in repo["images"]) or "(empty)"
        lines.append(f"| `{name}` | {len(repo['images'])} | {tags} |")
    lines += ["", "## ECS (intentionally empty)", ""]
    if inv["ecs"]["clusters"]:
        lines.append(f"- Clusters: {inv['ecs']['clusters']}")
    else:
        lines.append("- No ECS clusters. The demo runs Docker Compose on the EC2 host; `terraform/` (ECS Fargate) was not applied.")
    lines += [
        "",
        "## Other managed services",
        "",
        f"- DynamoDB tables: {inv['dynamodb'].get('tables') or 'none'}",
        f"- SQS queues: {inv['sqs'].get('queues') or 'none'}",
        "",
    ]
    return "\n".join(lines)


def _cell(value) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def render_db_md(db: dict) -> str:
    lines = [
        f"# Database inventory - {db.get('collectedAt', '')}",
        "",
        "The demo keeps every service's data on the EC2 host. `order-service` owns a",
        "PostgreSQL 16 database migrated by Flyway; the other four services each own a",
        "DynamoDB table set served by `amazon/dynamodb-local` (the real DynamoDB API,",
        "one database per container).",
        "",
    ]
    if db.get("error"):
        lines += [f"> Inventory collection failed: {db['error']}", ""]

    pg = db.get("postgres", {})
    lines += [
        "## PostgreSQL 16 - `order-service`",
        "",
        f"Container `{pg.get('container')}` | user `{pg.get('user')}`",
        "",
        "Databases: " + (", ".join(f"`{name}`" for name in pg.get("databases", [])) or "(none)"),
        "",
    ]
    orders = pg.get("orders", {})
    tables = orders.get("tables", [])
    if orders.get("error"):
        lines += [f"> Could not inspect `orders`: {orders['error']}", ""]
    elif not tables:
        lines += ["> No tables found in the `orders` database.", ""]
    else:
        lines += ["| Table | Rows | Size |", "|---|---:|---:|"]
        for table in tables:
            lines.append(f"| `{table.get('name')}` | {_cell(table.get('rows'))} | {_cell(table.get('size'))} |")
        lines.append("")
        for table in tables:
            columns = table.get("columns") or []
            if columns:
                lines += [
                    f"### `{table.get('name')}` columns",
                    "",
                    "| Column | Type | Nullable | Default |",
                    "|---|---|---|---|",
                ]
                for column in columns:
                    default = _cell(column.get("default"))
                    lines.append(
                        f"| `{column.get('column')}` | {column.get('type')} | "
                        f"{column.get('nullable')} | `{default}` |"
                    )
                lines.append("")
            sample = table.get("sample") or []
            if sample:
                names = list(sample[0].keys())
                lines += [
                    f"### `{table.get('name')}` sample",
                    "",
                    "| " + " | ".join(names) + " |",
                    "|" + "---|" * len(names),
                ]
                for row in sample:
                    lines.append("| " + " | ".join(_cell(row.get(name)) for name in names) + " |")
                lines.append("")

    lines += [
        "## DynamoDB Local - one database per service",
        "",
        "| Service | Container | Endpoint | Tables |",
        "|---|---|---|---:|",
    ]
    services = db.get("dynamodb", {}).get("services", {})
    for service in ("user", "product", "inventory", "notification"):
        entry = services.get(service, {})
        lines.append(
            f"| {service} | `{entry.get('container') or '-'}` | `{entry.get('endpoint') or '-'}` "
            f"| {len(entry.get('tables', []))} |"
        )
    lines.append("")
    for service in ("user", "product", "inventory", "notification"):
        entry = services.get(service)
        if not entry:
            continue
        lines += [f"### {service}-service", ""]
        if not entry.get("reachable"):
            lines += [f"> Not reachable: {entry.get('error', 'no response')}", ""]
            continue
        service_tables = entry.get("tables", [])
        if not service_tables:
            lines += ["> No tables created yet.", ""]
            continue
        lines += [
            "| Table | Items (scan) | Partition key | Sort key | GSIs |",
            "|---|---:|---|---|---|",
        ]
        for table in service_tables:
            keys = {key.get("role"): key for key in table.get("keys", [])}
            partition = keys.get("HASH") or {}
            sort = keys.get("RANGE") or {}
            partition_key = (
                f"`{partition.get('name')}` ({partition.get('type')})" if partition else "-"
            )
            sort_key = f"`{sort.get('name')}` ({sort.get('type')})" if sort else "-"
            indexes = ", ".join(table.get("globalSecondaryIndexes") or []) or "-"
            lines.append(
                f"| `{table.get('name')}` | {_cell(table.get('itemCount'))} | "
                f"{partition_key} | {sort_key} | {_cell(indexes)} |"
            )
        lines.append("")
    lines += [
        "Raw host output: `db-inventory.txt`. Machine-readable copy: `db-inventory.json`.",
        "",
    ]
    return "\n".join(lines)


def parse_host_evidence(text: str) -> dict:
    count = None
    m = re.search(r"### container count\s*\n\s*(\d+)", text)
    if m:
        count = int(m.group(1))
    health = {}
    for line in text.splitlines():
        m = re.match(r"(/actuator/health|/api/health|/health/[\w-]+) -> (\d{3})", line)
        if m:
            health[m.group(1)] = int(m.group(2))
    return {"containerCount": count, "health": health}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--profile", default="luxeretail", help="AWS shared-credentials profile ('' for default chain)")
    ap.add_argument("--region", default="ap-southeast-2")
    ap.add_argument("--instance-id", default=None, help="default: look up tag Name=luxeretail-demo-app")
    ap.add_argument("--name-tag", default="luxeretail-demo-app")
    ap.add_argument("--out", default=None, help="output directory (default: evidence/viva-<UTC stamp>)")
    args = ap.parse_args()

    session = boto3.Session(profile_name=args.profile or None, region_name=args.region)
    ec2 = session.client("ec2")
    ssm = session.client("ssm")

    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out = pathlib.Path(args.out) if args.out else pathlib.Path(__file__).resolve().parent.parent / "evidence" / f"viva-{stamp}"
    out.mkdir(parents=True, exist_ok=True)

    print("[1/6] locating instance ...")
    instance = find_instance(ec2, args.instance_id, args.name_tag)
    iid = instance["InstanceId"]
    public_ip = instance.get("PublicIpAddress")
    print(f"      {instance['InstanceId']} {instance['State']['Name']} {instance['InstanceType']} public={public_ip}")

    print("[2/6] collecting AWS inventory ...")
    inv = collect_aws(session, instance)
    (out / "aws-inventory.json").write_text(json.dumps(inv, indent=2, default=str), encoding="utf-8")
    (out / "aws-inventory.md").write_text(render_inventory_md(inv), encoding="utf-8")

    print("[3/6] running docker/health probes on the host over SSM ...")
    host = ssm_run(ssm, iid, HOST_SCRIPT)
    (out / "host-evidence.txt").write_text(
        f"# SSM command {host['commandId']} status={host['status']}\n"
        f"# collected {iso_now()}\n\n{host['stdout']}\n\n# --- stderr ---\n{host['stderr']}\n",
        encoding="utf-8",
    )

    parsed = parse_host_evidence(host["stdout"])

    print("[4/6] probing the public endpoints ...")
    probes = []
    if public_ip:
        for path in ("/", "/api/health"):
            probes.append(http_probe(f"http://{public_ip}{path}"))
    (out / "public-probes.json").write_text(json.dumps(probes, indent=2), encoding="utf-8")

    print("[5/6] inspecting PostgreSQL + DynamoDB on the host over SSM ...")
    db_res = ssm_run(ssm, iid, DB_SCRIPT, timeout=900)
    stdout = db_res["stdout"]
    gzip_match = re.search(r"=== DB_INVENTORY_GZIP_B64 ===\s*([A-Za-z0-9+/=\s]+)\s*$", stdout, re.S)
    if gzip_match:
        encoded = "".join(gzip_match.group(1).split())
        readable = stdout[:gzip_match.start()]
        readable += f"=== DB_INVENTORY_GZIP_B64 ===\n<{len(encoded)} base64 chars; full JSON decoded into db-inventory.json>\n"
        try:
            payload = gzip.decompress(base64.b64decode(encoded))
            db = json.loads(payload)
        except (OSError, ValueError) as exc:
            db = {"collectedAt": iso_now(), "error": f"cannot decode DB payload: {exc}"}
    else:
        readable = stdout
        match = re.search(r"=== DB_INVENTORY_JSON ===\s*(\{.*\})\s*$", stdout, re.S)
        if match:
            try:
                db = json.loads(match.group(1))
            except json.JSONDecodeError as exc:
                db = {"collectedAt": iso_now(), "error": f"invalid JSON: {exc}"}
        else:
            db = {"collectedAt": iso_now(), "error": "no DB payload marker in SSM output"}
    (out / "db-inventory.txt").write_text(
        f"# SSM command {db_res['commandId']} status={db_res['status']}\n"
        f"# collected {iso_now()}\n\n{readable}\n\n# --- stderr ---\n{db_res['stderr']}\n",
        encoding="utf-8",
    )
    db.setdefault("postgres", {"container": None, "user": None, "databases": [], "orders": {"tables": []}})
    db.setdefault("dynamodb", {"services": {}})
    (out / "db-inventory.json").write_text(json.dumps(db, indent=2, default=str), encoding="utf-8")
    (out / "db-inventory.md").write_text(render_db_md(db), encoding="utf-8")

    print("[6/6] writing summary ...")
    ecr_ready = {
        svc: any("latest" in img["tags"] for img in inv["ecr"].get(f"luxeretail-{svc}", {}).get("images", []))
        for svc in SERVICES
    }
    health = parsed["health"]
    home = next((p for p in probes if p["url"].endswith("/")), {})
    api_health = next((p for p in probes if p["url"].endswith("/api/health")), {})
    pg_tables = {
        table["name"]
        for table in db.get("postgres", {}).get("orders", {}).get("tables", [])
        if isinstance(table, dict) and table.get("name")
    }
    dynamo_services = db.get("dynamodb", {}).get("services", {})

    def dynamo_has(service: str, expected: str) -> bool:
        names = {
            table.get("name", "")
            for table in dynamo_services.get(service, {}).get("tables", [])
            if isinstance(table, dict)
        }
        return any(name == expected or name.endswith("_" + expected) for name in names)

    dynamo_missing = {
        service: [table for table in tables if not dynamo_has(service, table)]
        for service, tables in DYNAMODB_TABLES.items()
    }
    dynamo_reachable = {
        service: bool(dynamo_services.get(service, {}).get("reachable"))
        for service in DYNAMODB_TABLES
    }
    checks = [
        ("EC2 instance running", instance["State"]["Name"] == "running", instance["State"]["Name"]),
        (f"{EXPECTED_CONTAINERS} containers running", parsed["containerCount"] == EXPECTED_CONTAINERS, f"{parsed['containerCount']} containers"),
        ("SSM agent online", inv["ssm"].get("pingStatus") == "Online", str(inv["ssm"].get("pingStatus"))),
        ("ECR: one repo per service", all(f"luxeretail-{s}" in inv["ecr"] for s in SERVICES), f"{len(inv['ecr'])} repos"),
        ("ECR: :latest pushed for every service", all(ecr_ready.values()), ", ".join(f"{k}={v}" for k, v in ecr_ready.items())),
        ("Gateway /actuator/health = 200", health.get("/actuator/health") == 200, str(health.get("/actuator/health"))),
        ("All 5 service health checks = 200", all(health.get(f"/health/{s}") == 200 for s in SERVICE_HEALTH), str({s: health.get(f"/health/{s}") for s in SERVICE_HEALTH})),
        ("Public storefront = 200", home.get("status") == 200, str(home.get("status"))),
        ("Storefront renders tagline + product", "Objects made to be kept" in home.get("body", "") and "Integration headphones" in home.get("body", ""), "tagline and product card found in server-rendered HTML"),
        ("Public /api/health = {status: ok}", api_health.get("status") == 200 and '"status":"ok"' in api_health.get("body", ""), str(api_health.get("body", ""))[:60]),
        ("Caddy in front (Via header)", any((p.get("via") or "").startswith("1.1 Caddy") for p in probes), str([(p["url"], p.get("via")) for p in probes])),
        ("PostgreSQL orders schema migrated", EXPECTED_PG_TABLES <= pg_tables, f"{len(pg_tables)} tables: {', '.join(sorted(pg_tables))}"),
        ("DynamoDB Local reachable (4 services)", all(dynamo_reachable.values()), str(dynamo_reachable)),
        ("DynamoDB tables created", not any(dynamo_missing.values()), "all expected tables present" if not any(dynamo_missing.values()) else json.dumps(dynamo_missing)),
    ]
    checks_json = [{"check": c, "pass": bool(ok), "detail": d} for c, ok, d in checks]
    (out / "checks.json").write_text(json.dumps(checks_json, indent=2), encoding="utf-8")

    console = (
        f"https://{args.region}.console.aws.amazon.com/ec2/home?region={args.region}#InstanceDetails:instanceId={iid}"
    )
    summary = [
        "# LuxeRetail - viva evidence",
        "",
        f"Collected {iso_now()} from account `{inv['identity']['Account']}` / `{args.region}`.",
        "",
        "| Check | Result | Detail |",
        "|---|---|---|",
    ]
    for c, ok, d in checks:
        summary.append(f"| {c} | {'PASS' if ok else 'FAIL'} | {d} |")
    summary += [
        "",
        "## Database evidence",
        "",
        "Databases are containers on the same EC2 host, not RDS/DynamoDB in the AWS",
        "account. `db-inventory.md` lists the PostgreSQL `orders` schema (Flyway-",
        "migrated tables, columns, row counts) and the four DynamoDB Local table sets",
        "with item counts, partition keys and GSIs.",
        "",
        "## Where to look in the AWS console (region: Asia Pacific (Sydney) `ap-southeast-2`)",
        "",
        f"- EC2 instance: {console}",
        f"- ECR repositories: https://{args.region}.console.aws.amazon.com/ecr/private-registry/repositories?region={args.region}",
        f"- SSM Session Manager: https://{args.region}.console.aws.amazon.com/systems-manager/session-manager?region={args.region}",
        f"- ECS clusters: https://{args.region}.console.aws.amazon.com/ecs/home?region={args.region}#/clusters",
        "",
        "ECS is empty on purpose: this deployment is a single EC2 host running the",
        "Compose stack. `terraform/` (Fargate + ALB + RDS) is the other, unapplied path.",
        "Images are in ECR only because `deploy/ec2/publish-ecr.sh` pushed them;",
        "Docker itself still runs them from the host's local daemon.",
        "",
        "## Files in this folder",
        "",
        "| File | Contents |",
        "|---|---|",
        "| `aws-inventory.json` | machine-readable AWS resources (EC2/VPC/SG/EIP/IAM/SSM/ECR/ECS) |",
        "| `aws-inventory.md` | same inventory as tables |",
        "| `host-evidence.txt` | raw SSM output: docker ps/images/compose ps/health/git/logs |",
        "| `db-inventory.json` | PostgreSQL + DynamoDB Local tables, keys and row counts |",
        "| `db-inventory.md` | the same database inventory, presentation-ready |",
        "| `db-inventory.txt` | raw SSM output from `psql` and the AWS CLI containers |",
        "| `public-probes.json` | HTTP responses from the Elastic IP |",
        "| `checks.json` | PASS/FAIL list |",
        "| `summary.md` | this file |",
        "",
        "Re-run with `python tools/aws-viva-evidence.py` right before the viva.",
        "",
    ]
    (out / "summary.md").write_text("\n".join(summary), encoding="utf-8")

    print()
    for c, ok, d in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {c}  ({d})")
    print(f"\nEvidence written to {out}")
    return 0 if all(ok for _, ok, _ in checks) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ClientError, BotoCoreError) as e:
        print(f"AWS error: {e}", file=sys.stderr)
        sys.exit(2)
