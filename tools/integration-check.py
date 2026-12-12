"""Local-only integration evidence. Python standard library; never sends real email."""
import argparse
import http.cookiejar
import json
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--base-url', default='http://localhost:8080')
parser.add_argument('--storefront-url', default=None,
                    help='Optional Next.js storefront URL, e.g. http://localhost:3000')
parser.add_argument('--verify-restart', action='store_true',
                    help='Restart local databases and backend services to verify durable data (brief downtime)')
args = parser.parse_args()
base = args.base_url.rstrip('/')
storefront = args.storefront_url.rstrip('/') if args.storefront_url else None
infra = Path(__file__).resolve().parent.parent


def call(method, path, body=None, headers=None, expected=200, missing_ok=False):
    request = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None,
                                     {'Content-Type': 'application/json', **(headers or {})}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=25) as response:
            code, content = response.status, response.read()
    except urllib.error.HTTPError as error:
        code, content = error.code, error.read()
    if code == 404 and missing_ok:
        return None
    if code != expected:
        raise AssertionError(f'{method} {path}: expected {expected}, received {code}: {content.decode()[:400]}')
    return json.loads(content) if content else None


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print('PASS', message, flush=True)


def eventually(operation, message, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = operation()
        if result:
            print('PASS', message, flush=True)
            return result
        time.sleep(1)
    raise AssertionError('Timed out: ' + message)


for service in ('user-service', 'product-service', 'inventory-service', 'order-service', 'notification-service'):
    check(call('GET', '/health/' + service)['status'] == 'UP', service + ' reachable through gateway')

# Check running topology, not only YAML: distinct volumes and database-only networks.
def container_details(service):
    container_id = subprocess.check_output(['docker', 'compose', '--project-directory', str(infra),
                                            'ps', '-q', service], text=True).strip()
    if not container_id:
        raise AssertionError('No running container for ' + service)
    output = subprocess.check_output(['docker', 'inspect', '--format',
                                     '{{json .NetworkSettings.Networks}}|{{json .Mounts}}', container_id], text=True)
    networks, mounts = (json.loads(part) for part in output.strip().split('|'))
    return set(networks), {mount['Name'] for mount in mounts if mount['Type'] == 'volume'}


database_networks, database_volumes = {}, {}
for owner in ('user', 'product', 'inventory', 'notification', 'order'):
    db = 'postgres' if owner == 'order' else owner + '-db'
    networks, volumes = container_details(db)
    check(len(networks) == 1 and len(volumes) == 1, owner + ' database has one dedicated network and volume')
    database_networks[owner] = next(iter(networks))
    database_volumes[owner] = next(iter(volumes))
check(len(set(database_volumes.values())) == 5 and len(set(database_networks.values())) == 5,
      'all five databases use distinct persistent volumes and networks')
for owner in database_networks:
    networks, _ = container_details(owner + '-service')
    joined = networks.intersection(database_networks.values())
    check(joined == {database_networks[owner]}, owner + ' service joins only its own database network')

def dev_token(subject, roles=None, scopes=None):
    payload = {'subject': subject}
    if roles is not None:
        payload['roles'] = roles
    if scopes is not None:
        payload['scopes'] = scopes
    return call('POST', '/api/users/auth/dev-token', payload)['accessToken']


stamp = uuid.uuid4().hex[:16]
auth = {'Authorization': 'Bearer ' + dev_token('integration-check', roles=['ADMIN'])}

# The gateway derives checkout identity from the validated token and ignores
# any client-supplied X-Customer-Id, so the check must onboard a real customer.
customer_auth = {'Authorization': 'Bearer ' + dev_token('integration-customer-' + stamp, roles=['CUSTOMER'])}
me = call('POST', '/api/users/me/customer', {'firstName': 'Integration', 'lastName': 'Check',
           'contactEmail': f'integration-{stamp}@luxeretail.local', 'locale': 'en-US'}, customer_auth, 201)
customer = me['customerProfile']
employee = call('POST', '/api/users/employees', {'employeeNumber': 'INT-' + stamp, 'firstName': 'Integration',
                'lastName': 'Employee', 'workEmail': f'employee-{stamp}@luxeretail.local'}, auth, 201)
call('POST', '/api/products/categories', {'name': 'Invalid creator', 'slug': 'invalid-' + stamp,
     'employeeId': 'MISSING_EMPLOYEE'}, auth, expected=404)
call('PATCH', '/api/users/employees/' + employee['employeeId'], {'employmentStatus': 'INACTIVE'}, auth)
call('POST', '/api/products/categories', {'name': 'Inactive creator', 'slug': 'inactive-' + stamp,
     'employeeId': employee['employeeId']}, auth, expected=409)
call('PATCH', '/api/users/employees/' + employee['employeeId'], {'employmentStatus': 'ACTIVE'}, auth)
print('PASS Product rejects missing/inactive User employees before catalog writes', flush=True)
category = call('POST', '/api/products/categories', {'name': 'Integration category', 'slug': 'integration-' + stamp,
                'employeeId': employee['employeeId']}, auth, expected=201)['categoryId']
call('PUT', f'/api/products/categories/{category}/status', {'status': 'ACTIVE'}, auth, expected=204)
product = call('POST', '/api/products', {'categoryId': category, 'name': 'Integration headphones',
                'slug': 'headphones-' + stamp, 'employeeId': employee['employeeId']}, auth, expected=201)['productId']
sku = 'INT-' + stamp
call('POST', f'/api/products/{product}/variants', {'sku': sku, 'variantName': 'Black', 'optionValues': {'color': 'Black'},
     'unitPriceMinor': 4999, 'currency': 'USD'}, auth, expected=201)
call('PUT', f'/api/products/{product}/variants/{sku}/status', {'status': 'ACTIVE'}, auth, expected=204)
call('PUT', f'/api/products/{product}/status', {'status': 'ACTIVE'}, auth, expected=204)
catalog = call('GET', '/api/products/variants/' + sku)
check(call('GET', '/api/products/' + product)['createdByEmployeeId'] == employee['employeeId'],
      'catalog creator references the employee created in User Service')

# Every run owns a unique SKU; never overwrite another developer's stock.
location = 'CMB-01'
call('PUT', '/api/inventory/locations/' + location, {'name': 'Colombo Warehouse', 'countryCode': 'LK',
     'timezone': 'Asia/Colombo'}, auth)
stock_path = f'/api/inventory/stock/{sku}/{location}'
call('PUT', f'/api/inventory/stock/MISSING-{stamp}/{location}', {'onHandQty': 1, 'expectedVersion': 0}, auth, expected=404)
print('PASS Inventory rejects unknown Product SKUs before stock writes', flush=True)
call('PUT', stock_path, {'onHandQty': 5, 'expectedVersion': 0}, auth)
initial_stock = call('GET', stock_path, headers=auth)
call('PUT', stock_path, {'onHandQty': 99, 'expectedVersion': 0}, auth, expected=409)
check(call('GET', stock_path, headers=auth) == initial_stock, 'stale stock update rejected without changing persisted data')

# A failed multi-item transaction must not hold any units of the available SKU.
call('POST', '/api/inventory/reservations', {'orderId': 'atomic-' + stamp,
     'idempotencyKey': 'atomic-' + stamp,
     'items': [{'sku': sku, 'quantity': 1}, {'sku': 'MISSING-' + stamp, 'quantity': 1}]}, auth, expected=409)
check(call('GET', stock_path, headers=auth) == initial_stock, 'unavailable cart rejected without partially reserving stock')

# Deliberately submit forged names/prices; Order must resolve its own Product snapshot.
body = {'currency': catalog['currency'], 'items': [{'sku': sku, 'productId': product,
        'productName': 'FORGED NAME', 'unitPriceMinor': 1, 'quantity': 2}],
        'shippingAddress': {'recipientName': 'Integration Customer', 'line1': '12 Galle Road',
        'city': 'Colombo', 'postalCode': '00100', 'countryCode': 'LK'}}
bad_sku = json.loads(json.dumps(body))
bad_sku['items'][0]['sku'] = 'MISSING-' + stamp
call('POST', '/api/orders', bad_sku, {**customer_auth, 'Idempotency-Key': 'missing-sku-' + stamp}, 409)
# A token without a linked customer profile cannot check out; the gateway must
# reject it instead of trusting a header.
unknown = dev_token('no-profile-' + stamp, roles=['CUSTOMER'])
call('POST', '/api/orders', body, {'Authorization': 'Bearer ' + unknown,
     'Idempotency-Key': 'no-profile-' + stamp}, 403)
wrong_currency = {**body, 'currency': 'LKR'}
call('POST', '/api/orders', wrong_currency, {**customer_auth, 'Idempotency-Key': 'wrong-currency-' + stamp}, 400)
print('PASS Order rejected unknown SKU, unlinked customer and currency mismatch', flush=True)
order = call('POST', '/api/orders', body, {**customer_auth, 'Idempotency-Key': 'integration-' + stamp}, 201)
order_id = str(uuid.UUID(order['orderId']))  # Validate before using the identifier in evidence SQL.
check(order['status'] == 'RESERVED', 'Order reserved real Inventory stock')
check(order['totalMinor'] == 9998 and order['items'][0]['productName'] == catalog['productName'], 'Order independently resolved Product price; client tampering ignored')
check(call('GET', stock_path, headers=auth)['availableQty'] == 3, 'stock availability decreased 5 -> 3')
reserved_stock = call('GET', stock_path, headers=auth)
call('PUT', stock_path, {'onHandQty': 1, 'expectedVersion': reserved_stock['version']}, auth, expected=409)
check(call('GET', stock_path, headers=auth) == reserved_stock, 'stock adjustment cannot remove reserved units')
call('PUT', f'/api/products/{product}/variants/{sku}/price', {'unitPriceMinor': 6500, 'currency': 'USD'}, auth, expected=204)
replay = call('POST', '/api/orders', body, {**customer_auth, 'Idempotency-Key': 'integration-' + stamp})
check(replay['totalMinor'] == 9998, 'idempotent replay preserves stored price after Product price changes')
check(replay['orderId'] == order_id and call('GET', stock_path, headers=auth)['availableQty'] == 3,
      'idempotent checkout does not reserve stock twice')


def events():
    # Use the container's configured database user, without printing credentials.
    sql = f"select event_id || '|' || event_type || '|' || (published_at is not null)::text from order_outbox where order_id='{order_id}';"
    command = ['docker', 'compose', '--project-directory', str(infra), 'exec', '-T', 'postgres', 'sh', '-c',
               'exec psql -U "$POSTGRES_USER" -d orders -tA -c "$1"', 'sh', sql]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return [line.strip().split('|') for line in result.stdout.splitlines() if '|' in line]


def published(types):
    rows = events()
    return rows if all(any(row[1] == kind and row[2] == 'true' for row in rows) for kind in types) else None


rows = eventually(lambda: published(('OrderCreated', 'OrderReserved')), 'Order outbox published Created + Reserved to SQS')


def sent(event_id):
    deliveries = call('GET', '/api/notifications/events/' + event_id, headers=auth, missing_ok=True)
    return any(delivery['status'] == 'SENT' for delivery in (deliveries or []))


for event_id, kind, _ in rows:
    if kind in ('OrderCreated', 'OrderReserved'):
        eventually(lambda event_id=event_id: sent(event_id), kind + ' notification persisted as SENT (simulated email)')

cancel = call('POST', '/api/orders/' + order_id + '/cancel?reason=integration-check', headers=customer_auth)
check(cancel['status'] == 'CANCELLED', 'Order cancellation succeeded')
check(call('GET', stock_path, headers=auth)['availableQty'] == 5, 'compensation released stock 3 -> 5')
rows = eventually(lambda: published(('OrderCancelled',)), 'OrderCancelled published to SQS')
cancel_id = next(row[0] for row in rows if row[1] == 'OrderCancelled')
eventually(lambda: sent(cancel_id), 'OrderCancelled notification persisted as SENT')
released_stock = call('GET', stock_path, headers=auth)
call('POST', '/api/orders/' + order_id + '/cancel?reason=integration-check', headers=customer_auth)
check(call('GET', stock_path, headers=auth) == released_stock, 'repeated cancellation does not release stock twice')

if args.verify_restart:
    # Restart existing containers, preserving configuration and named volumes.
    # Stop clients first so database downtime cannot interrupt a delivery in flight.
    services = ['user-service', 'product-service', 'inventory-service', 'order-service', 'notification-service']

    def compose(*arguments):
        subprocess.run(['docker', 'compose', '--project-directory', str(infra), *arguments], check=True)

    print('Checking durable persistence across database and backend restarts...', flush=True)
    databases = ['postgres', 'user-db', 'product-db', 'inventory-db', 'notification-db']
    compose('stop', *services)
    try:
        compose('restart', *databases)
        compose('up', '-d', '--wait', '--no-recreate', *databases)
    finally:
        compose('start', *services)

    def healthy(service):
        try:
            return call('GET', '/health/' + service)['status'] == 'UP'
        except (AssertionError, urllib.error.URLError, TimeoutError):
            return False

    for service in services:
        eventually(lambda service=service: healthy(service), service + ' healthy after restart', seconds=120)
    check(call('GET', '/api/products/variants/' + sku)['unitPriceMinor'] == 6500,
          'updated Product price survived database and service restarts')
    check(call('GET', stock_path, headers=auth) == released_stock, 'Inventory quantities and version survived database and service restarts')
    stored_order = call('GET', '/api/orders/' + order_id, headers=customer_auth)
    check(stored_order['status'] == 'CANCELLED' and stored_order['totalMinor'] == 9998,
          'Order status and original price snapshot survived database and service restarts')
    check(call('GET', '/api/users/customers/' + customer['customerId'], headers=auth)['customerId'] == customer['customerId'],
          'User customer survived database and service restarts')
    check(sent(cancel_id), 'Notification delivery survived database and service restarts')

# Boundary validation and authentication must survive routing.
call('POST', '/api/products', {}, auth, expected=400)
call('PUT', stock_path, {'onHandQty': -1, 'expectedVersion': 0}, auth, expected=400)
call('POST', '/api/orders', {}, customer_auth, expected=400)
call('POST', '/api/users/customers', {}, auth, expected=400)
call('GET', '/api/users/customers', expected=401)
call('GET', '/api/notifications/events/' + cancel_id, expected=401)
call('POST', '/api/products', {}, expected=401)
call('PUT', stock_path, {'onHandQty': 1, 'expectedVersion': 0}, expected=401)
call('GET', '/api/orders/' + order_id, expected=401)
print('PASS invalid input and missing authentication rejected through gateway', flush=True)

if storefront:
    def storefront_get(path):
        with urllib.request.urlopen(storefront + path, timeout=25) as response:
            return response.status, response.read().decode('utf-8', 'replace')

    status, body = storefront_get('/api/health')
    check(status == 200 and '"ok"' in body, 'Storefront health endpoint responds')
    status, body = storefront_get('/')
    check(status == 200 and 'LuxeRetail' in body, 'Storefront catalog page renders')
    status, body = storefront_get('/login')
    check(status == 200 and 'Sign in' in body, 'Storefront sign-in page renders')

    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    storefront_email = f'storefront-{uuid.uuid4().hex[:8]}@example.com'
    form = urllib.parse.urlencode({
        'email': storefront_email,
        'next': '/account',
    }).encode()
    request = urllib.request.Request(
        storefront + '/api/auth/login', form,
        {'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
    with opener.open(request, timeout=25) as response:
        page = response.read().decode('utf-8', 'replace')
        final_url = response.url
    check('/account' in final_url and 'Complete your profile' in page,
          'Storefront local sign-in sets a session and renders the account page')

    form = urllib.parse.urlencode({
        'firstName': 'Storefront',
        'lastName': 'Shopper',
        'email': storefront_email,
    }).encode()
    request = urllib.request.Request(
        storefront + '/api/auth/onboard', form,
        {'Content-Type': 'application/x-www-form-urlencoded'}, method='POST')
    with opener.open(request, timeout=25) as response:
        page = response.read().decode('utf-8', 'replace')
        final_url = response.url
    check('/account' in final_url and 'Customer profile' in page,
          'Storefront onboarding creates a customer profile through the gateway')

    checkout_body = {
        'currency': 'USD',
        'items': [{'sku': sku, 'productId': product, 'productName': 'Storefront item',
                   'variantLabel': 'Black', 'unitPriceMinor': 1, 'quantity': 1}],
        'shippingAddress': {'recipientName': 'Storefront Shopper', 'email': storefront_email,
                            'line1': '12 Galle Road', 'city': 'Colombo',
                            'postalCode': '00100', 'countryCode': 'LK'},
        'billingAddress': None,
    }
    request = urllib.request.Request(
        storefront + '/api/checkout', json.dumps(checkout_body).encode(),
        {'Content-Type': 'application/json'}, method='POST')
    with opener.open(request, timeout=25) as response:
        storefront_order = json.loads(response.read())
    storefront_order_id = str(uuid.UUID(storefront_order['orderId']))
    check(storefront_order_id != order_id,
          'Storefront checkout created an order through the gateway')

    with opener.open(storefront + '/account/orders/' + storefront_order_id, timeout=25) as response:
        page = response.read().decode('utf-8', 'replace')
    check('RESERVED' in page and sku in page,
          'Storefront order page shows the reserved order')

    request = urllib.request.Request(
        storefront + '/api/orders/' + storefront_order_id + '/cancel', b'', method='POST')
    with opener.open(request, timeout=25) as response:
        page = response.read().decode('utf-8', 'replace')
        final_url = response.url
    check(storefront_order_id in final_url and 'CANCELLED' in page,
          'Storefront cancellation releases the order')

print('RESULT: ALL FIVE SERVICES CONNECTED; CHECKS PASSED', flush=True)
print(f'Evidence: orderId={order_id} customerId={customer["customerId"]} productId={product} sku={sku}', flush=True)
