# Verified local integration - 12 December 2026

## Gateway and durable persistence recheck

The extended check passed using:

```powershell
python tools/integration-check.py --base-url http://127.0.0.1:8080 --verify-restart
```

This run found and fixed two restart issues: dependent services could initialize before
DynamoDB was ready, and the gateway could retain a service's old Docker IP address.
Compose now probes DynamoDB readiness and gates its dependents on health. The gateway
Docker profile caps its DNS cache lifetime at five seconds. The gateway Docker/Maven
build succeeded. Notification polling now waits for delivery records that initially return 404.

All five gateway health routes passed before and after restarting PostgreSQL, DynamoDB
and the five backends. Product price updates, Inventory quantities and version, Order status
and original price, User customer data and Notification delivery records survived.
Stock followed 5 -> 3 -> 5; replay and repeated cancellation did not alter it again.
Stale writes, adjustments below reserved stock and unavailable multi-item reservations
were rejected without changing persisted stock. Input/authentication checks also passed.

Evidence from the successful run:

- Order: `566d2582-132f-44de-9207-13b02193c9a0`
- Customer: `cust_9bc3f405b4b44f97bb5270e6ef91fdca`
- Product: `e0a39129-01e8-4458-866d-61d6a0ab8def`
- SKU: `INT-451b18717efd4eb3`

Test records remain available for inspection. Existing database volumes were preserved.
These are local functional checks, not load/concurrent saga recovery tests.

## Earlier integration baseline

All five backend services are healthy through http://localhost:8080.
The Docker Order build ran 24 tests with zero failures. Earlier fetched builds passed
User 8 and Notification 13 tests; Product has 27 passing tests. Gateway and Inventory
currently have no automated unit tests.

The final integration check verified real Order -> Product pricing, authenticated
Order -> User customer validation, Order -> Inventory reservations, PostgreSQL outbox ->
ElasticMQ -> Notification -> User contact lookup, and DynamoDB delivery persistence.
Forged client prices/names were ignored. Unknown SKU, missing customer and currency mismatch
were rejected before order creation. A later Product price change did not change replayed orders.

Stock changed 5 -> 3, stayed at 3 on idempotent replay, and returned to 5 after cancellation.
OrderCreated, OrderReserved and OrderCancelled notifications were recorded SENT using simulated
local email delivery. Invalid requests returned 400; protected endpoints rejected missing tokens.

No database volumes were deleted. PostgreSQL stores Order tables; service-owned NoSQL tables
remain in DynamoDB Local. No additional schema migration was needed for the HTTP integrations.
No AWS resources, real emails or pushes were created.

Database browsers:

- PostgreSQL: http://localhost:8086/?pgsql=postgres&username=luxeretail&db=orders
- DynamoDB: http://localhost:8001

## Final check output

```text
PASS user-service reachable through gateway
PASS product-service reachable through gateway
PASS inventory-service reachable through gateway
PASS order-service reachable through gateway
PASS notification-service reachable through gateway
PASS catalog creator references the employee created in User Service
PASS Order rejected unknown SKU, missing customer and currency mismatch
PASS Order reserved real Inventory stock
PASS Order independently resolved Product price; client tampering ignored
PASS stock availability decreased 5 -> 3
PASS idempotent replay preserves stored price after Product price changes
PASS idempotent checkout does not reserve stock twice
PASS Order outbox published Created + Reserved to SQS
PASS OrderCreated notification persisted as SENT (simulated email)
PASS OrderReserved notification persisted as SENT (simulated email)
PASS Order cancellation succeeded
PASS compensation released stock 3 -> 5
PASS OrderCancelled published to SQS
PASS OrderCancelled notification persisted as SENT
PASS invalid input and missing authentication rejected through gateway
RESULT: ALL FIVE SERVICES CONNECTED; CHECKS PASSED
Evidence: orderId=627d521b-578b-46da-a086-3565972f98f7 customerId=cust_5dd558916ebe448abd86880c891ca0c7 productId=eb11110a-5f1d-477f-8f10-6f9dba7bc17e sku=INT-38ad94d3c8164f43
```

See INTEGRATION.md for commands and remaining authentication, pricing policy and saga recovery limits.
