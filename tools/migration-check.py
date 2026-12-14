"""Test migrations against a disposable DynamoDB container; application databases are never accessed."""
import os
import json
import hashlib
from pathlib import Path
import subprocess
import sys
import uuid
import time
from botocore.config import Config
import boto3

# Placeholder accepted by the local emulators; not an AWS credential.
LOCAL_KEY = os.getenv('LOCAL_EMULATOR_KEY', 'local')

ROOT = Path(__file__).resolve().parents[2]

def verify(endpoint):
    prefix = 'test_' + uuid.uuid4().hex[:10] + '_'
    for service in ('user-service', 'inventory-service', 'notification-service'):
        client = boto3.client('dynamodb', endpoint_url=endpoint, region_name='us-east-1',
                              aws_access_key_id=LOCAL_KEY, aws_secret_access_key=LOCAL_KEY)
        command = [sys.executable, str(Path(__file__).with_name('dynamo-migrate.py')), service,
                   '--endpoint', endpoint, '--local', '--prefix', prefix]
        def invoke(extra=(), success=True):
            result = subprocess.run([*command, *extra], text=True, capture_output=True)
            assert (result.returncode == 0) == success, result.stdout + result.stderr
            return result
        invoke()
        manifest = json.loads((ROOT / service / 'db/migration/V001__baseline.json').read_text())
        definition = manifest['tables'][0]
        sentinel = {key['AttributeName']: {'S': 'migration-preservation-sentinel'} for key in definition['KeySchema']}
        table = prefix + definition['TableName']
        client.put_item(TableName=table, Item=sentinel)
        invoke()
        assert client.get_item(TableName=table, Key=sentinel, ConsistentRead=True)['Item'] == sentinel
        history = prefix + service.replace('-', '_') + '_schema_migrations'
        # Windows/Linux checkouts must not report schema drift solely for CRLF/LF.
        baseline = (ROOT / service / 'db/migration/V001__baseline.json').read_text().replace('\r\n', '\n')
        client.update_item(TableName=history, Key={'version': {'S': 'V001'}}, UpdateExpression='SET checksum = :checksum',
            ExpressionAttributeValues={':checksum': {'S': hashlib.sha256(baseline.replace('\n', '\r\n').encode()).hexdigest()}})
        invoke()
        client.put_item(TableName=history, Item={'version': {'S': '__LOCK__'}, 'owner': {'S': 'other-process'}})
        invoke(success=False)
        client.delete_item(TableName=history, Key={'version': {'S': '__LOCK__'}})
        client.update_item(TableName=history, Key={'version': {'S': 'V001'}}, UpdateExpression='SET #s = :running',
                           ExpressionAttributeNames={'#s': 'state'}, ExpressionAttributeValues={':running': {'S': 'RUNNING'}})
        invoke(success=False)
        invoke(['--recover', 'V001'])
        assert client.get_item(TableName=table, Key=sentinel, ConsistentRead=True)['Item'] == sentinel
        # An incompatible existing key schema must fail before it can be baselined.
        drift_prefix = prefix + 'drift_'
        client.create_table(TableName=drift_prefix + definition['TableName'],
            KeySchema=[{'AttributeName': 'wrong_key', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'wrong_key', 'AttributeType': 'S'}], BillingMode='PAY_PER_REQUEST')
        invoke(['--prefix', drift_prefix], success=False)
        print('PASS', service, 'fresh initialization, replay, data preservation, lock, crash recovery, schema-drift rejection', flush=True)


def main():
    name = 'luxeretail-dynamo-test-' + uuid.uuid4().hex[:12]
    try:
        subprocess.run(['docker', 'run', '-d', '--name', name, '-p', '127.0.0.1::8000',
            'amazon/dynamodb-local:2.6.1', '-jar', 'DynamoDBLocal.jar', '-inMemory', '-sharedDb'],
            check=True, capture_output=True, text=True)
        details = json.loads(subprocess.check_output(['docker', 'inspect', name], text=True))[0]
        port = details['NetworkSettings']['Ports']['8000/tcp'][0]['HostPort']
        endpoint = 'http://127.0.0.1:' + port
        client = boto3.client('dynamodb', endpoint_url=endpoint, region_name='us-east-1',
            aws_access_key_id=LOCAL_KEY, aws_secret_access_key=LOCAL_KEY,
            config=Config(connect_timeout=1, read_timeout=2, retries={'max_attempts': 0}))
        deadline = time.monotonic() + 45
        while True:
            try:
                client.list_tables()
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        verify(endpoint)
    finally:
        subprocess.run(['docker', 'rm', '-fv', name], capture_output=True, check=False)


if __name__ == '__main__':
    main()
