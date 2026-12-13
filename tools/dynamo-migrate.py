"""Versioned, non-destructive DynamoDB schema migrations. Requires requirements.txt.

An interrupted RUNNING migration is deliberately not stolen. After confirming the
previous process is dead, use --recover VERSION to permit an idempotent forward retry.
Never delete migration history or reset a database to recover.
"""
import argparse
import hashlib
import json
import re
from pathlib import Path
import uuid
from datetime import datetime, timezone
import boto3
from botocore.config import Config

ROOT = Path(__file__).resolve().parents[2]


def schema(table):
    result = {key: table[key] for key in ('KeySchema', 'AttributeDefinitions')}
    for key in ('GlobalSecondaryIndexes', 'LocalSecondaryIndexes'):
        if table.get(key):
            result[key] = [{field: index[field] for field in ('IndexName', 'KeySchema', 'Projection')}
                           for index in table[key]]
    # API order is not semantically significant.
    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return sorted((normalize(item) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
        return value
    return normalize(result)


def run(args):
    client = boto3.client('dynamodb', endpoint_url=args.endpoint, region_name=args.region,
                          **({'aws_access_key_id': 'local', 'aws_secret_access_key': 'local'} if args.local else {}),
                          config=Config(connect_timeout=3, read_timeout=10, retries={'max_attempts': 2}))
    history = args.prefix + args.service.replace('-', '_') + '_schema_migrations'
    try:
        client.create_table(TableName=history, KeySchema=[{'AttributeName': 'version', 'KeyType': 'HASH'}],
                            AttributeDefinitions=[{'AttributeName': 'version', 'AttributeType': 'S'}],
                            BillingMode='PAY_PER_REQUEST')
    except client.exceptions.ResourceInUseException:
        pass
    client.get_waiter('table_exists').wait(TableName=history)
    token = str(uuid.uuid4())
    lock = {'version': {'S': '__LOCK__'}}
    # No expiring lease: schema operations can outlive an arbitrary timeout.
    if args.recover:
        client.delete_item(TableName=history, Key=lock)
        client.update_item(TableName=history, Key={'version': {'S': args.recover}},
                           UpdateExpression='SET #s = :failed', ConditionExpression='#s = :running',
                           ExpressionAttributeNames={'#s': 'state'},
                           ExpressionAttributeValues={':failed': {'S': 'FAILED'}, ':running': {'S': 'RUNNING'}})
    client.put_item(TableName=history, Item={**lock, 'owner': {'S': token}},
                    ConditionExpression='attribute_not_exists(version) OR #o = :owner',
                    ExpressionAttributeNames={'#o': 'owner'}, ExpressionAttributeValues={':owner': {'S': token}})
    try:
        files = sorted((Path(args.migration_dir) if args.migration_dir else ROOT / args.service / 'db' / 'migration').glob('V*.json'))
        if not files:
            raise RuntimeError('No migration files found')
        if any(not re.fullmatch(r'V[0-9]{3}__[a-z0-9_]+\.json', file.name) for file in files):
            raise RuntimeError('Migration names must use VNNN__description.json')
        versions = [file.name.split('__')[0] for file in files]
        if len(versions) != len(set(versions)):
            raise RuntimeError('Duplicate migration version')
        for file, version in zip(files, versions):
            normalized = file.read_text(encoding='utf-8').replace('\r\n', '\n')
            checksum = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
            compatible_checksums = {checksum, hashlib.sha256(normalized.replace('\n', '\r\n').encode('utf-8')).hexdigest()}
            key = {'version': {'S': version}}
            previous = client.get_item(TableName=history, Key=key, ConsistentRead=True).get('Item', {})
            if previous and previous['checksum']['S'] not in compatible_checksums:
                raise RuntimeError('Applied/attempted migration changed: ' + file.name)
            migration = json.loads(file.read_text(encoding='utf-8'))
            tables = migration['tables']
            if previous.get('state', {}).get('S') == 'RUNNING':
                raise RuntimeError('Interrupted migration requires explicit recovery: ' + version)
            if args.status:
                print(previous.get('state', {}).get('S', 'PENDING'), file.name)
                continue
            if previous.get('state', {}).get('S') != 'APPLIED':
                client.put_item(TableName=history, Item={**key, 'checksum': {'S': checksum},
                    'state': {'S': 'RUNNING'}, 'owner': {'S': token}, 'file': {'S': file.name}})
            try:
                for definition in tables:
                    definition = {**definition, 'TableName': args.prefix + definition['TableName']}
                    try:
                        actual = client.describe_table(TableName=definition['TableName'])['Table']
                    except client.exceptions.ResourceNotFoundException:
                        if previous.get('state', {}).get('S') == 'APPLIED':
                            raise RuntimeError('Schema drift: missing applied table ' + definition['TableName'])
                        client.create_table(**definition, BillingMode='PAY_PER_REQUEST')
                        client.get_waiter('table_exists').wait(TableName=definition['TableName'])
                        actual = client.describe_table(TableName=definition['TableName'])['Table']
                    if schema(actual) != schema(definition):
                        raise RuntimeError('Schema drift; refusing baseline: ' + definition['TableName'])
                if migration.get('backfill') == 'customer_email_claims' and previous.get('state', {}).get('S') != 'APPLIED':
                    owners = {}
                    for page in client.get_paginator('scan').paginate(TableName=args.prefix + 'customers', ConsistentRead=True):
                        for item in page['Items']:
                            email = item['contact_email']['S'].strip().lower()
                            owner = item['customer_id']['S']
                            if email in owners and owners[email] != owner:
                                raise RuntimeError('Duplicate normalized legacy email requires business resolution')
                            if email != item['contact_email']['S']:
                                raise RuntimeError('Legacy email normalization requires explicit data correction')
                            owners[email] = owner
                    for email, owner in owners.items():
                        client.put_item(TableName=args.prefix + 'customer_email_claims',
                            Item={'email': {'S': email}, 'customer_id': {'S': owner}},
                            ConditionExpression='attribute_not_exists(email) OR customer_id = :owner',
                            ExpressionAttributeValues={':owner': {'S': owner}})
                if previous.get('state', {}).get('S') != 'APPLIED':
                    client.update_item(TableName=history, Key=key,
                        UpdateExpression='SET #s = :state, finished_at = :now',
                        ExpressionAttributeNames={'#s': 'state'}, ExpressionAttributeValues={
                            ':state': {'S': 'APPLIED'}, ':now': {'S': datetime.now(timezone.utc).isoformat()}})
                print('APPLIED AND VALIDATED', file.name)
            except Exception:
                if previous.get('state', {}).get('S') != 'APPLIED':
                    client.update_item(TableName=history, Key=key, UpdateExpression='SET #s = :state',
                        ExpressionAttributeNames={'#s': 'state'}, ExpressionAttributeValues={':state': {'S': 'FAILED'}})
                raise
    finally:
        client.delete_item(TableName=history, Key=lock, ConditionExpression='attribute_not_exists(version) OR #o = :owner',
                          ExpressionAttributeNames={'#o': 'owner'}, ExpressionAttributeValues={':owner': {'S': token}})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('service', choices=['user-service', 'inventory-service', 'notification-service'])
    parser.add_argument('--endpoint', help='Omit for real AWS; required with --local')
    parser.add_argument('--migration-dir', help='Override migration directory for independent repository CI')
    parser.add_argument('--local', action='store_true', help='Use dummy credentials for isolated local databases')
    parser.add_argument('--region', default='us-east-1')
    parser.add_argument('--prefix', default='')
    parser.add_argument('--status', action='store_true')
    parser.add_argument('--recover', metavar='VERSION')
    args = parser.parse_args()
    if args.local and not args.endpoint:
        parser.error('--local requires --endpoint')
    run(args)
