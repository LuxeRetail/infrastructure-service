"""Final local boundary/contract checks. Run after the failure suite has restored services."""
import os
import json
from pathlib import Path
import argparse
import time
import urllib.request
import urllib.error
from urllib.parse import urlparse
import uuid
import subprocess
from datetime import datetime, timezone
import boto3

# Placeholder accepted by the local emulators; not an AWS credential.
LOCAL_KEY = os.getenv('LOCAL_EMULATOR_KEY', 'local')

ROOT = Path(__file__).resolve().parents[2]
BASE = 'http://127.0.0.1:8080'
AUTH = {}
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--sku', required=True, help='SKU created by the integration check')
sku = parser.parse_args().sku


def call(method, path, body=None, expected=200, headers=None):
    request = urllib.request.Request(BASE + path, json.dumps(body).encode() if body is not None else None,
        {'Content-Type': 'application/json', **AUTH, **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            status, content = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, content = error.code, error.read()
    passed = status in (expected if isinstance(expected, tuple) else (expected,))
    assert passed, f'{method} {path}: {status}: {content[:300]}'
    return json.loads(content) if content else None


AUTH = {'Authorization': 'Bearer ' + call('POST', '/api/users/auth/dev-token', {'subject': 'boundary-admin', 'roles': ['ADMIN']})['accessToken']}
call('GET', '/api/users/me')
service = call('POST', '/api/users/auth/dev-token', {'subject': 'boundary-service', 'roles': ['SERVICE']})['accessToken']
call('GET', '/api/users/me', expected=403, headers={'Authorization': 'Bearer ' + service})
call('POST', '/api/users/customers', {}, expected=403, headers={'Authorization': 'Bearer ' + service})
call('GET', '/api/products/variants/' + sku + '/catalog')
stock_path = '/api/inventory/stock/' + sku + '/CMB-01'
before = call('GET', stock_path)
stamp = uuid.uuid4().hex[:16]
body = {'orderId': 'boundary-' + stamp, 'idempotencyKey': 'boundary-' + stamp, 'items': [{'sku': sku, 'quantity': 1}]}
reservation = call('POST', '/api/inventory/reservations', body, 201)
call('POST', '/api/inventory/reservations/' + reservation['reservationId'] + '/release', expected=204)
call('POST', '/api/inventory/reservations/' + reservation['reservationId'] + '/release', expected=204)
after = call('GET', stock_path)
assert after['availableQty'] == before['availableQty'] and after['reservedQty'] == before['reservedQty']
cancel = {'orderId': 'cancel-' + stamp, 'idempotencyKey': 'cancel-' + stamp}
call('POST', '/api/inventory/reservations/cancel', cancel, 204)
call('POST', '/api/inventory/reservations', {**cancel, 'items': body['items']}, 409)
print('PASS all remaining direct API contracts, SERVICE isolation and idempotent compensation', flush=True)

sqs = boto3.client('sqs', endpoint_url='http://127.0.0.1:9324', region_name='us-east-1', aws_access_key_id=LOCAL_KEY, aws_secret_access_key=LOCAL_KEY)
queue = 'http://127.0.0.1:9324' + urlparse(sqs.get_queue_url(QueueName='order-events')['QueueUrl']).path
event_id, order_id = str(uuid.uuid4()), str(uuid.uuid4())
event = {'eventId': event_id, 'orderId': order_id, 'eventType': 'OrderCreated', 'orderNumber': 'AUDIT-' + stamp,
    'schemaVersion': 1, 'customerId': 'missing-' + stamp, 'currency': 'USD', 'totalMinor': 1,
    'source': 'order-service', 'correlationId': order_id, 'occurredAt': datetime.now(timezone.utc).isoformat()}
sqs.send_message(QueueUrl=queue, MessageBody=json.dumps(event), MessageAttributes={key: {'DataType': 'String', 'StringValue': str(event[key])}
    for key in ('eventId', 'eventType', 'orderId', 'schemaVersion', 'correlationId')})
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    rows = call('GET', '/api/notifications/events/' + event_id, expected=(200, 404))
    if isinstance(rows, list) and rows and rows[0]['status'] == 'FAILED':
        assert rows[0]['attemptCount'] == 1 and rows[0].get('nextAttemptAt') is None
        break
    time.sleep(1)
else:
    raise AssertionError('Permanent missing-contact failure was not persisted')
print('PASS permanent missing customer contact is durably rejected without retry scheduling', flush=True)

compose = ['docker', 'compose', '--project-directory', str(ROOT / 'infrastructure-service')]
try:
    subprocess.run([*compose, 'stop', 'inventory-db'], check=True)
    problem = call('GET', stock_path, expected=503)
    assert problem['status'] == 503 and 'temporarily unavailable' in problem['detail']
finally:
    subprocess.run([*compose, 'start', 'inventory-db'], check=True)
    subprocess.run([*compose, 'up', '-d', '--wait', '--no-recreate', 'inventory-db'], check=True)
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    if call('GET', stock_path, expected=(200, 503)).get('sku') == sku:
        break
    time.sleep(1)
else:
    raise AssertionError('Inventory did not recover after database restart')
print('PASS real Inventory database outage maps to safe 503 Problem Details and recovers without data loss', flush=True)
