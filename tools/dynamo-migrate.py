#!/usr/bin/env python3
"""Apply the versioned DynamoDB table definitions kept in each service repo.

The product service applies its schema from Java (`--migrate`); User, Inventory
and Notification keep the same information as JSON files under
`db/migration/VNNN__*.json`. This tool creates any missing table from those
definitions and is safe to re-run. It never deletes tables or data.

Usage (from the workspace root):

    python infrastructure-service/tools/dynamo-migrate.py --service user --status
    python infrastructure-service/tools/dynamo-migrate.py --service user --endpoint http://127.0.0.1:8002
    python infrastructure-service/tools/dynamo-migrate.py --all --dry-run

AWS credentials come from the normal boto3 chain in production; local runs use
the DynamoDB Local endpoint and dummy credentials unless `--profile` is given.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError

ROOT = Path(__file__).resolve().parents[2]

SERVICES = {
    "user": "user-service",
    "inventory": "inventory-service",
    "notification": "notification-service",
}

LOCAL_ENDPOINTS = {
    "user": "http://127.0.0.1:8002",
    "inventory": "http://127.0.0.1:8003",
    "notification": "http://127.0.0.1:8004",
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--service", choices=sorted(SERVICES))
    target.add_argument("--all", action="store_true", help="apply every supported service")
    parser.add_argument("--endpoint", help="DynamoDB endpoint; defaults to DynamoDB Local")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "us-east-1"))
    parser.add_argument("--prefix", default=os.getenv("DYNAMODB_TABLE_PREFIX", ""))
    parser.add_argument("--profile", help="named AWS profile for a real account")
    parser.add_argument("--remote", action="store_true",
                        help="use the real AWS endpoint/default credential chain")
    parser.add_argument("--status", action="store_true", help="report only; create nothing")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without calling AWS")
    args = parser.parse_args()
    if args.status and args.dry_run:
        parser.error("--status and --dry-run are mutually exclusive")
    return args


def migration_files(service: str) -> list[Path]:
    directory = ROOT / SERVICES[service] / "db" / "migration"
    if not directory.is_dir():
        raise SystemExit(f"missing migration directory: {directory}")
    files = sorted(directory.glob("V*.json"))
    if not files:
        raise SystemExit(f"no V*.json migrations in {directory}")
    return files


def table_definitions(service: str) -> list[tuple[str, dict]]:
    definitions: list[tuple[str, dict]] = []
    for path in migration_files(service):
        content = json.loads(path.read_text(encoding="utf-8"))
        for table in content.get("tables", []):
            definitions.append((path.name, table))
    return definitions


def endpoint_for(service: str, args: argparse.Namespace) -> str | None:
    if args.endpoint:
        return args.endpoint
    if args.remote or args.profile or os.getenv("AWS_PROFILE"):
        return None  # real AWS endpoint, credentials from the normal chain
    return LOCAL_ENDPOINTS[service]


def client_for(service: str, args: argparse.Namespace):
    endpoint = endpoint_for(service, args)
    local = endpoint is not None and any(
        host in endpoint for host in ("localhost", "127.0.0.1", "0.0.0.0")
    )
    session_kwargs = {"region_name": args.region}
    if args.profile:
        session_kwargs["profile_name"] = args.profile
    session = boto3.Session(**session_kwargs)
    kwargs = {}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    if local:
        kwargs.update(
            aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "local"),
            aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "local"),
        )
    return session.client("dynamodb", **kwargs)


def describe(client, table_name: str):
    try:
        return client.describe_table(TableName=table_name)["Table"]
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            return None
        raise


def create_table(client, definition: dict, table_name: str) -> None:
    payload = dict(definition)
    payload["TableName"] = table_name
    # Pay-per-request is the correct default for the flash-sale workload and is
    # also what DynamoDB Local accepts without capacity units.
    payload.setdefault("BillingMode", "PAY_PER_REQUEST")
    client.create_table(**payload)
    client.get_waiter("table_exists").wait(TableName=table_name)


def apply_service(service: str, args: argparse.Namespace) -> int:
    definitions = table_definitions(service)
    endpoint = endpoint_for(service, args) or f"{args.region} (real AWS)"
    print(f"== {service}-service ({len(definitions)} table definition(s), endpoint {endpoint})")

    if args.dry_run:
        for migration, table in definitions:
            print(f"   {migration}: would ensure table '{args.prefix}{table['TableName']}'")
        return 0

    client = client_for(service, args)
    try:
        client.describe_table(TableName="__connectivity_probe__")
    except EndpointConnectionError as error:
        print(f"   cannot reach DynamoDB at {endpoint}: {error}", file=sys.stderr)
        return 2
    except ClientError:
        pass  # reachable; the probe table simply does not exist

    missing = 0
    for migration, table in definitions:
        name = f"{args.prefix}{table['TableName']}"
        current = describe(client, name)
        if current is None:
            missing += 1
            if args.status:
                print(f"   MISSING {name} (from {migration})")
                continue
            print(f"   creating {name} (from {migration})")
            create_table(client, table, name)
            print(f"   created  {name}")
        else:
            keys = ",".join(
                f"{item['AttributeName']}:{item['KeyType']}" for item in current["KeySchema"]
            )
            print(f"   exists   {name} ({keys})")

    if args.status and missing:
        print(f"   {missing} table(s) missing", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    args = parse_args()
    services = sorted(SERVICES) if args.all else [args.service]
    status = 0
    for service in services:
        status = max(status, apply_service(service, args))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
