"""Local failure/recovery regression checks. Requires boto3; creates disposable test records.

Run after start-local.ps1. Briefly stops individual services and the broker, then restores them.
Never invokes AWS or sends real email: the Compose stack must use the local profile.
"""
import os
import concurrent.futures
import json
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# Placeholder accepted by the local emulators; not an AWS credential.
LOCAL_KEY = os.getenv('LOCAL_EMULATOR_KEY', 'local')

INFRA = Path(__file__).resolve().parent.parent
BASE = 'http://127.0.0.1:8080'
STAMP = uuid.uuid4().hex[:12]
SQS = boto3.client('sqs', endpoint_url='http://127.0.0.1:9324', region_name='us-east-1',
                   aws_access_key_id=LOCAL_KEY, aws_secret_access_key=LOCAL_KEY,
                   config=Config(connect_timeout=2, read_timeout=5, retries={'max_attempts': 0}))
checks = []
restore = False


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    checks.append(message)
    print('PASS ' + message, flush=True)


def call(method, path, body=None, headers=None, expected=200):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None,
            headers={'Content-Type': 'application/json', **globals().get('AUTH', {}), **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as response:
            code, data = response.status, response.read()
    except urllib.error.HTTPError as error:
        code, data = error.code, error.read()
    if code != expected:
        raise AssertionError(f'{method} {path}: expected {expected}, got {code}: {data.decode()[:300]}')
    return json.loads(data) if data else None


def compose(*args):
    subprocess.run(['docker', 'compose', '--project-directory', str(INFRA), *args], check=True)


def sql(query):
    return subprocess.check_output(['docker', 'compose', '--project-directory', str(INFRA), 'exec', '-T',
        'postgres', 'sh', '-c', 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d orders -tA -c "$1"', 'sh', query], text=True).strip()


def eventually(operation, label, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            value = operation()
            if value:
                check(True, label)
                return value
        except (AssertionError, urllib.error.URLError, TimeoutError, BotoCoreError, ClientError):
            pass
        time.sleep(1)
    raise AssertionError('Timed out: ' + label)


def health(service):
    eventually(lambda: call('GET', '/health/' + service)['status'] == 'UP', service + ' recovered')


def queue(name='order-events'):
    url = SQS.get_queue_url(QueueName=name)['QueueUrl']
    return 'http://127.0.0.1:9324' + urlparse(url).path


def send(payload):
    SQS.send_message(QueueUrl=queue(), MessageBody=json.dumps(payload), MessageAttributes={
        k: {'DataType': 'String', 'StringValue': str(payload[k])}
        for k in ('eventId', 'eventType', 'orderId', 'schemaVersion', 'correlationId')})


def deliveries(event_id):
    return call('GET', '/api/notifications/events/' + event_id, headers=AUTH)


def sent(event_id):
    rows = deliveries(event_id)
    return rows if rows and all(row['status'] == 'SENT' for row in rows) else None


def events(oid):
    oid = str(uuid.UUID(oid))
    return json.loads(sql(f"select coalesce(json_agg(row_to_json(t)),'[]'::json) from (select event_id,event_type,payload,published_at,attempt_count,next_attempt_at from order_outbox where order_id='{oid}')t"))


try:
    configuration = json.loads(subprocess.check_output(['docker', 'compose', '--project-directory', str(INFRA),
                                                       'config', '--format', 'json'], text=True))
    for service in ('user-service', 'product-service', 'inventory-service', 'order-service', 'notification-service'):
        assert configuration['services'][service]['environment']['SPRING_PROFILES_ACTIVE'] == 'docker'
    assert configuration['services']['order-service']['environment']['AWS_SQS_ENDPOINT'] == 'http://elasticmq:9324'
    restore = True
    AUTH = {'Authorization': 'Bearer ' + call('POST', '/api/users/auth/dev-token', {'subject': 'communication-check', 'roles': ['ADMIN']})['accessToken']}
    service_auth = {'Authorization': 'Bearer ' + call('POST', '/api/users/auth/dev-token', {'subject': 'product-service', 'roles': ['SERVICE']})['accessToken']}
    employee = call('POST', '/api/users/employees', {'employeeNumber': 'COMM-' + STAMP, 'firstName': 'Service', 'lastName': 'Check',
                    'workEmail': 'comm.' + STAMP + '@luxeretail.local'}, AUTH, 201)
    customer = call('POST', '/api/users/customers', {'firstName': 'Service', 'lastName': 'Check',
                    'contactEmail': 'buyer.' + STAMP + '@luxeretail.local'}, AUTH, 201)
    call('GET', '/api/users/employees/' + employee['employeeId'], headers=service_auth)
    call('POST', '/api/users/customers', {}, service_auth, 403)
    check(True, 'SERVICE identity can read reference records but cannot mutate User data')
    category_body = {'name': 'Communication', 'slug': 'comm-' + STAMP, 'employeeId': employee['employeeId']}
    call('POST', '/api/products/categories', {**category_body, 'employeeId': 'MISSING_EMPLOYEE'}, expected=404)
    call('PATCH', '/api/users/employees/' + employee['employeeId'], {'employmentStatus': 'INACTIVE'}, AUTH)
    call('POST', '/api/products/categories', category_body, expected=409)
    call('PATCH', '/api/users/employees/' + employee['employeeId'], {'employmentStatus': 'ACTIVE'}, AUTH)
    category = call('POST', '/api/products/categories', category_body, expected=201)['categoryId']
    call('PUT', '/api/products/categories/' + category + '/status', {'status': 'ACTIVE'}, expected=204)
    product_body = {'categoryId': category, 'name': 'Communication item', 'slug': 'comm-' + STAMP, 'employeeId': employee['employeeId']}
    call('POST', '/api/products', {**product_body, 'employeeId': 'MISSING_EMPLOYEE'}, expected=404)
    product = call('POST', '/api/products', product_body, expected=201)['productId']
    sku = 'COMM-' + STAMP
    call('POST', f'/api/products/{product}/variants', {'sku': sku, 'unitPriceMinor': 2500, 'currency': 'USD'}, expected=201)
    call('PUT', '/api/inventory/locations/CMB-01', {'name': 'Colombo', 'countryCode': 'LK', 'timezone': 'Asia/Colombo'})
    stock_path = f'/api/inventory/stock/{sku}/CMB-01'
    call('PUT', '/api/inventory/stock/MISSING-' + STAMP + '/CMB-01', {'onHandQty': 1, 'expectedVersion': 0}, expected=404)
    call('PUT', stock_path, {'onHandQty': 20, 'expectedVersion': 0})
    call('POST', '/api/inventory/reservations', {'orderId': 'draft-' + STAMP, 'idempotencyKey': 'draft-' + STAMP,
         'items': [{'sku': sku, 'quantity': 1}]}, expected=409)
    call('PUT', f'/api/products/{product}/variants/{sku}/status', {'status': 'ACTIVE'}, expected=204)
    call('PUT', f'/api/products/{product}/status', {'status': 'ACTIVE'}, expected=204)
    check(True, 'Missing/inactive employees and unknown/unsellable SKUs are rejected; drafts can be stocked')
    body = {'currency': 'USD', 'items': [{'sku': sku, 'quantity': 2}], 'shippingAddress': {
        'recipientName': 'Service Check', 'line1': '12 Galle Road', 'city': 'Colombo', 'postalCode': '00100', 'countryCode': 'LK'}}
    headers = {'X-Customer-Id': customer['customerId'], 'Idempotency-Key': 'comm-' + STAMP}
    call('POST', '/api/orders', {**body, 'discountMinor': 1}, headers, 400)
    check(sql(f"select count(*) from orders where idempotency_key='comm-{STAMP}'") == '0', 'Client price adjustments are rejected before writes')
    order = call('POST', '/api/orders', body, headers, 201)
    oid = str(uuid.UUID(order['orderId']))
    rows = eventually(lambda: events(oid) if all(row['published_at'] for row in events(oid)) else None, 'Versioned outbox events published')
    for event in rows:
        payload = event['payload']
        check(payload['eventId'] == event['event_id'] and payload['schemaVersion'] == 1 and payload['correlationId'] == oid
              and payload['source'] == 'order-service' and payload['occurredAt'], 'Outbox envelope identity/version/correlation preserved')
        eventually(lambda eid=event['event_id']: sent(eid), event['event_type'] + ' delivery persisted')
    original = rows[0]['payload']
    # Force a local SQL failure after Inventory has durably accepted the reservation.
    # The trigger only targets this run's unique synthetic idempotency key.
    failure_key = 'sql-failure-' + STAMP
    sql("create function audit_fail_reserved() returns trigger language plpgsql as $$ begin "
        f"if NEW.idempotency_key = '{failure_key}' and NEW.status = 'RESERVED' then raise exception 'audit injected commit failure'; end if; "
        "return NEW; end $$; create trigger audit_fail_reserved before update on orders for each row execute function audit_fail_reserved();")
    try:
        call('POST', '/api/orders', body, {**headers, 'Idempotency-Key': failure_key}, 500)
        pending_sql_id = str(uuid.UUID(sql(f"select order_id from orders where idempotency_key='{failure_key}'")))
        check(sql(f"select status from orders where order_id='{pending_sql_id}'") == 'PENDING',
              'SQL failure after Inventory success leaves durable recoverable PENDING order')
        held_stock = call('GET', stock_path)
    finally:
        sql('drop trigger if exists audit_fail_reserved on orders; drop function if exists audit_fail_reserved();')
    compose('restart', 'order-service'); health('order-service')
    recovered = call('POST', '/api/orders', body, {**headers, 'Idempotency-Key': failure_key})
    check(recovered['status'] == 'RESERVED' and call('GET', stock_path) == held_stock,
          'Restart and retry recover SQL partial workflow without reserving stock twice')
    call('POST', '/api/orders/' + pending_sql_id + '/cancel')
    before = deliveries(original['eventId'])
    send(original)
    time.sleep(4)
    check(deliveries(original['eventId']) == before, 'Duplicate event does not resend or modify SENT delivery')

    # Simulate termination after provider send but before durable SENT persistence.
    dynamo = boto3.client('dynamodb', endpoint_url='http://127.0.0.1:8004', region_name='us-east-1',
                          aws_access_key_id=LOCAL_KEY, aws_secret_access_key=LOCAL_KEY)
    uncertain_event = {**original, 'eventId': str(uuid.uuid4())}
    original_row = dynamo.get_item(TableName='notification_deliveries', Key={
        'event_id': {'S': original['eventId']}, 'channel_recipient_key': {'S': 'EMAIL'}}, ConsistentRead=True)['Item']
    unknown_row = {**original_row, 'event_id': {'S': uncertain_event['eventId']}, 'status': {'S': 'PROCESSING'},
                   'attempt_count': {'N': '1'}, 'next_attempt_at': {'S': '2000-01-01T00:00:00Z'}}
    unknown_row.pop('sent_at', None); unknown_row.pop('provider_message_id', None)
    dynamo.put_item(TableName='notification_deliveries', Item=unknown_row)
    unknown_dlq_before = int(SQS.get_queue_attributes(QueueUrl=queue('order-events-dlq'),
        AttributeNames=['ApproximateNumberOfMessages'])['Attributes']['ApproximateNumberOfMessages'])
    send(uncertain_event)
    eventually(lambda: any(row['status'] == 'FAILED' and row['lastErrorCode'] == 'DELIVERY_OUTCOME_UNKNOWN'
                           and row['attemptCount'] == 1 for row in deliveries(uncertain_event['eventId'])),
               'Expired delivery lease persisted for reconciliation without another send attempt')
    eventually(lambda: int(SQS.get_queue_attributes(QueueUrl=queue('order-events-dlq'),
        AttributeNames=['ApproximateNumberOfMessages'])['Attributes']['ApproximateNumberOfMessages']) >= unknown_dlq_before + 1,
        'Uncertain provider outcome durably quarantined for operator reconciliation')

    # Invalid contracts are durably quarantined before the source message is acknowledged.
    dead_before = int(SQS.get_queue_attributes(QueueUrl=queue('order-events-dlq'),
        AttributeNames=['ApproximateNumberOfMessages'])['Attributes']['ApproximateNumberOfMessages'])
    bad = {**original, 'eventId': str(uuid.uuid4()), 'schemaVersion': 99}
    send(bad)
    SQS.send_message(QueueUrl=queue(), MessageBody='{malformed')
    collision = {**original, 'customerId': 'DIFFERENT_CUSTOMER'}
    send(collision)
    eventually(lambda: int(SQS.get_queue_attributes(QueueUrl=queue('order-events-dlq'),
        AttributeNames=['ApproximateNumberOfMessages'])['Attributes']['ApproximateNumberOfMessages']) >= dead_before + 3,
        'Unsupported, malformed and conflicting-identity events reached dead-letter queue', 100)
    check(deliveries(original['eventId']) == before, 'Conflicting event ID cannot create a second customer delivery')

    compose('stop', 'notification-service')
    durable = {**original, 'eventId': str(uuid.uuid4())}
    send(durable)
    compose('restart', 'elasticmq')
    eventually(lambda: int(SQS.get_queue_attributes(QueueUrl=queue(), AttributeNames=['ApproximateNumberOfMessages'])
        ['Attributes']['ApproximateNumberOfMessages']) >= 1, 'Acknowledged queue message survived broker restart')
    compose('start', 'notification-service'); health('notification-service')
    eventually(lambda: sent(durable['eventId']), 'Persisted broker message delivered after restart')

    compose('stop', 'elasticmq')
    second_headers = {**headers, 'Idempotency-Key': 'broker-outage-' + STAMP}
    second = call('POST', '/api/orders', body, second_headers, 201)
    second_id = str(uuid.UUID(second['orderId']))
    eventually(lambda: any(not row['published_at'] and row['attempt_count'] > 0 and row['next_attempt_at']
        for row in events(second_id)), 'Broker outage retains unpublished outbox events with durable retry schedule', 45)
    compose('start', 'elasticmq')
    rows = eventually(lambda: events(second_id) if all(row['published_at'] for row in events(second_id)) else None,
                      'Outbox recovered automatically after broker returned')
    for event in rows:
        eventually(lambda eid=event['event_id']: sent(eid), 'Recovered outbox event delivered')

    compose('stop', 'user-service')
    call('POST', '/api/products/categories', {**category_body, 'slug': 'outage-' + STAMP}, expected=503)
    compose('start', 'user-service'); health('user-service')
    check(True, 'Product fails closed when User validation is unavailable')
    compose('stop', 'product-service')
    snapshot = call('GET', stock_path)
    call('PUT', stock_path, {'onHandQty': 50, 'expectedVersion': snapshot['version']}, expected=503)
    check(call('GET', stock_path) == snapshot, 'Inventory read remains available and writes fail closed during Product outage')
    call('POST', '/api/orders', body, {**headers, 'Idempotency-Key': 'product-outage-' + STAMP}, 503)
    check(sql(f"select count(*) from orders where idempotency_key='product-outage-{STAMP}'") == '0', 'Product outage cannot write an unpriced Order')
    call('POST', '/api/orders/' + oid + '/cancel')
    check(True, 'Compensation releases existing stock without depending on Product availability')
    compose('start', 'product-service'); health('product-service')

    compose('stop', 'inventory-service')
    pending_headers = {**headers, 'Idempotency-Key': 'pending-' + STAMP}
    def pending_order():
        # A just-restarted Product can still be absent from a caller's short DNS cache.
        # Retry the same key until the request reaches Inventory and leaves a durable PENDING row.
        call('POST', '/api/orders', body, pending_headers, 503)
        return sql(f"select order_id from orders where idempotency_key='pending-{STAMP}'")
    pending_id = str(uuid.UUID(eventually(pending_order, 'Inventory outage left a durable PENDING Order', 30)))
    call('POST', '/api/orders/' + pending_id + '/cancel', expected=503)
    check(sql(f"select status from orders where order_id='{pending_id}'") == 'PENDING', 'Uncertain Inventory outcome keeps Order PENDING for retry')
    compose('start', 'inventory-service'); health('inventory-service')
    call('POST', '/api/orders/' + pending_id + '/cancel')
    eventually(lambda: call('POST', '/api/inventory/reservations', {'orderId': pending_id, 'idempotencyKey': 'order-' + pending_id,
         'items': [{'sku': sku, 'quantity': 2}]}, expected=409) is not None,
         'Late reservation is rejected after pending cancellation')
    check(True, 'Pending cancellation creates a durable marker that rejects late reservation')

    baseline = call('GET', stock_path)
    def racing_pair(index):
        order_id = 'RACE-' + str(index) + '-' + STAMP; key = 'race-' + str(index) + '-' + STAMP
        def reserve():
            try:
                call('POST', '/api/inventory/reservations', {'orderId': order_id, 'idempotencyKey': key,
                     'items': [{'sku': sku, 'quantity': 1}]}, expected=201)
            except AssertionError as error:
                if 'got 409' not in str(error): raise
        def cancel():
            call('POST', '/api/inventory/reservations/cancel', {'orderId': order_id, 'idempotencyKey': key}, expected=204)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(reserve), executor.submit(cancel)]
            for job in jobs: job.result()
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        list(executor.map(racing_pair, range(10)))
    final = call('GET', stock_path)
    check(final['reservedQty'] == baseline['reservedQty'] and final['availableQty'] == baseline['availableQty'],
          'Ten concurrent reserve/cancel races left no leaked stock holds')
    call('POST', '/api/orders/' + second_id + '/cancel')
    check(call('GET', stock_path)['availableQty'] == 20, 'All test Orders compensated and stock returned to baseline')
    print('RESULT: communication, fail-closed validation, durable queue, deduplication, DLQ and compensation checks passed', flush=True)
finally:
    # Restore availability even if an assertion fails while a dependency is stopped.
    if restore:
        compose('start', 'elasticmq', 'user-service', 'product-service', 'inventory-service', 'order-service', 'notification-service')
