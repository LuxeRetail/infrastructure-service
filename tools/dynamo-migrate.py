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

Inventory cutover
-----------------

The legacy stock table can be copied into the inventory-service table with the
same tool, without ever running both writers:

    # 1. Freeze the legacy writers, then export the old table.
    python infrastructure-service/tools/dynamo-migrate.py \\
        --export-stock stock-cutover.jsonl --source-table <legacy-stock> \\
        --source-profile prod

    # 2. Import into the new table (conditional puts by default).
    python infrastructure-service/tools/dynamo-migrate.py \\
        --import-stock stock-cutover.jsonl --target-table stock \\
        --target-profile prod

    # 3. Verify on_hand_qty and reserved_qty for every exported key.
    python infrastructure-service/tools/dynamo-migrate.py \\
        --verify-stock stock-cutover.jsonl --target-table stock \\
        --target-profile prod

Both sides default to the real AWS endpoint when no `--source-endpoint` or
`--target-endpoint` is given. For a local rehearsal, point both at DynamoDB
Local. `--overwrite` skips the conditional put and should only be used after a
failed partial import.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from decimal import Decimal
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

STOCK_QUANTITIES = ("on_hand_qty", "reserved_qty")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--service", choices=sorted(SERVICES))
    target.add_argument("--all", action="store_true", help="apply every supported service")
    target.add_argument("--export-stock", metavar="FILE",
                        help="scan a stock table and write JSON lines to FILE")
    target.add_argument("--import-stock", metavar="FILE",
                        help="write JSON lines from FILE into the target stock table")
    target.add_argument("--verify-stock", metavar="FILE",
                        help="compare FILE key quantities with the target stock table")

    parser.add_argument("--endpoint", help="DynamoDB endpoint; defaults to DynamoDB Local")
    parser.add_argument("--region", default=os.getenv("AWS_REGION", "us-east-1"))
    parser.add_argument("--prefix", default=os.getenv("DYNAMODB_TABLE_PREFIX", ""))
    parser.add_argument("--profile", help="named AWS profile for a real account")
    parser.add_argument("--remote", action="store_true",
                        help="use the real AWS endpoint/default credential chain")
    parser.add_argument("--status", action="store_true", help="report only; create nothing")
    parser.add_argument("--dry-run", action="store_true", help="print the plan without calling AWS")

    parser.add_argument("--source-table", default="stock",
                        help="source table for --export-stock (default: stock)")
    parser.add_argument("--target-table", default="stock",
                        help="target table for --import-stock/--verify-stock (default: stock)")
    parser.add_argument("--source-endpoint", help="override endpoint for the source table")
    parser.add_argument("--target-endpoint", help="override endpoint for the target table")
    parser.add_argument("--source-region", help="override region for the source table")
    parser.add_argument("--target-region", help="override region for the target table")
    parser.add_argument("--source-profile", help="override profile for the source table")
    parser.add_argument("--target-profile", help="override profile for the target table")
    parser.add_argument("--overwrite", action="store_true",
                        help="overwrite existing target items during --import-stock")

    args = parser.parse_args()
    modes = [
        args.all,
        args.service is not None,
        args.export_stock is not None,
        args.import_stock is not None,
        args.verify_stock is not None,
    ]
    if sum(bool(mode) for mode in modes) != 1:
        parser.error("choose exactly one of --service, --all, --export-stock, "
                     "--import-stock or --verify-stock")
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
    return build_client(
        endpoint=endpoint,
        region=args.region,
        profile=args.profile,
    )


def stock_client(args: argparse.Namespace, role: str):
    return build_client(
        endpoint=getattr(args, f"{role}_endpoint"),
        region=getattr(args, f"{role}_region") or args.region,
        profile=getattr(args, f"{role}_profile") or args.profile,
    )


def build_client(*, endpoint: str | None, region: str, profile: str | None):
    local = endpoint is not None and any(
        host in endpoint for host in ("localhost", "127.0.0.1", "0.0.0.0")
    )
    session_kwargs = {"region_name": region}
    if profile:
        session_kwargs["profile_name"] = profile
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


def json_default(value):
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    raise TypeError(f"cannot serialise {type(value).__name__}")


def stock_key_names(client, table_name: str) -> list[str]:
    table = describe(client, table_name)
    if table is None:
        raise SystemExit(f"table not found: {table_name}")
    return [item["AttributeName"] for item in table["KeySchema"]]


def export_stock(args: argparse.Namespace) -> int:
    from boto3.dynamodb.types import TypeDeserializer

    client = stock_client(args, "source")
    deserializer = TypeDeserializer()
    count = 0
    path = Path(args.export_stock)
    with path.open("w", encoding="utf-8") as handle:
        paginator = client.get_paginator("scan")
        for page in paginator.paginate(TableName=args.source_table):
            for item in page.get("Items", []):
                record = {
                    name: deserializer.deserialize(value)
                    for name, value in item.items()
                }
                handle.write(json.dumps(record, default=json_default, sort_keys=True) + "\n")
                count += 1
    print(f"exported {count} item(s) from {args.source_table} to {path}")
    return 0


def import_stock(args: argparse.Namespace) -> int:
    from boto3.dynamodb.types import TypeSerializer

    client = stock_client(args, "target")
    keys = stock_key_names(client, args.target_table)
    serializer = TypeSerializer()
    imported = skipped = 0
    path = Path(args.import_stock)

    def serialise(record: dict) -> dict:
        return {
            name: serializer.serialize(value)
            for name, value in record.items()
            if value is not None
        }

    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            item = serialise(record)
            if args.overwrite:
                client.put_item(TableName=args.target_table, Item=item)
                imported += 1
                continue
            try:
                client.put_item(
                    TableName=args.target_table,
                    Item=item,
                    ConditionExpression="attribute_not_exists(#pk)",
                    ExpressionAttributeNames={"#pk": keys[0]},
                )
                imported += 1
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                    skipped += 1
                    print(f"   line {line_number}: key already exists, skipped", file=sys.stderr)
                    continue
                raise
    print(f"imported {imported} item(s) into {args.target_table}; skipped {skipped}")
    return 0 if skipped == 0 else 1


def verify_stock(args: argparse.Namespace) -> int:
    from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

    client = stock_client(args, "target")
    keys = stock_key_names(client, args.target_table)
    serializer = TypeSerializer()
    deserializer = TypeDeserializer()
    missing = mismatched = checked = 0
    path = Path(args.verify_stock)

    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            if not line.strip():
                continue
            record = json.loads(line)
            key = {name: serializer.serialize(record[name]) for name in keys if name in record}
            if len(key) != len(keys):
                print(f"   line {line_number}: missing key attributes {keys}", file=sys.stderr)
                mismatched += 1
                continue
            response = client.get_item(
                TableName=args.target_table, Key=key, ConsistentRead=True
            )
            item = response.get("Item")
            if item is None:
                missing += 1
                print(f"   line {line_number}: missing item {key}", file=sys.stderr)
                continue
            actual = {
                name: deserializer.deserialize(value)
                for name, value in item.items()
            }
            for attribute in STOCK_QUANTITIES:
                if attribute in record and str(record[attribute]) != str(actual.get(attribute)):
                    mismatched += 1
                    print(
                        f"   line {line_number}: {attribute} expected {record[attribute]} "
                        f"got {actual.get(attribute)}",
                        file=sys.stderr,
                    )
            checked += 1

    print(f"verified {checked} item(s); missing {missing}; mismatched {mismatched}")
    return 0 if missing == 0 and mismatched == 0 else 1


def main() -> int:
    args = parse_args()
    if args.export_stock:
        return export_stock(args)
    if args.import_stock:
        return import_stock(args)
    if args.verify_stock:
        return verify_stock(args)

    services = sorted(SERVICES) if args.all else [args.service]
    status = 0
    for service in services:
        status = max(status, apply_service(service, args))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
