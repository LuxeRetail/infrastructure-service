"""Exercise Flyway in disposable PostgreSQL/Order containers; never use the application database."""
import json
from pathlib import Path
import subprocess
import time
import uuid

INFRA = Path(__file__).resolve().parents[1]
COMPOSE = ['docker', 'compose', '--project-directory', str(INFRA)]
database = 'tests'
postgres = 'luxeretail-postgres-test-' + uuid.uuid4().hex[:12]
container = 'luxeretail-order-test-' + uuid.uuid4().hex[:12]


def command(args, check=True):
    return subprocess.run(args, text=True, capture_output=True, check=check)


def sql(query, check=True):
    return command(['docker', 'exec', postgres, 'psql', '-v', 'ON_ERROR_STOP=1',
                    '-U', 'test', '-d', database, '-tA', '-c', query], check)


owner_id = command([*COMPOSE, 'ps', '-q', 'postgres']).stdout.strip()
if not owner_id:
    raise RuntimeError('Start the local Compose stack first')
owner = json.loads(command(['docker', 'inspect', owner_id]).stdout)[0]
network = next(name for name in owner['NetworkSettings']['Networks'] if name.endswith('_order-data'))
try:
    command(['docker', 'run', '-d', '--name', postgres, '--network', network,
        '-e', 'POSTGRES_USER=test', '-e', 'POSTGRES_PASSWORD=local-test-only',
        '-e', 'POSTGRES_DB=' + database, 'postgres:16-alpine'])
    deadline = time.monotonic() + 60
    while command(['docker', 'exec', postgres, 'pg_isready', '-h', '127.0.0.1', '-U', 'test', '-d', database], check=False).returncode:
        if time.monotonic() >= deadline:
            raise RuntimeError('Disposable PostgreSQL did not become ready')
        time.sleep(1)
    for attempt in range(2):
        command([*COMPOSE, 'run', '-d', '--no-deps', '--name', container,
            '-e', 'SPRING_DATASOURCE_URL=jdbc:postgresql://' + postgres + ':5432/' + database,
            '-e', 'SPRING_DATASOURCE_USERNAME=test', '-e', 'SPRING_DATASOURCE_PASSWORD=local-test-only',
            '-e', 'OUTBOX_PUBLISHER_ENABLED=false', 'order-service'])
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            logs = command(['docker', 'logs', container]).stdout
            if 'Started OrderServiceApplication' in logs:
                break
            if 'APPLICATION FAILED TO START' in logs:
                raise AssertionError(logs[-4000:])
            time.sleep(1)
        else:
            raise AssertionError('Isolated Order application did not become ready')
        assert sql('select count(*) from flyway_schema_history where success').stdout.strip() == '6'
        if attempt == 0:
            # Real SQL constraint failure: an unrelated valid change in the same local
            # transaction must roll back too. No existing business records are touched.
            failure = sql("begin; insert into orders(order_id,order_number,customer_id,status,currency) values ('11111111-1111-1111-1111-111111111111','AUDIT','audit','PENDING','USD'); update orders set total_minor=-1 where order_number='AUDIT'; commit;", check=False)
            assert failure.returncode != 0
            assert sql("select count(*) from orders where order_number='AUDIT'").stdout.strip() == '0'
            sql("insert into orders(order_id,order_number,customer_id,status,currency) values ('11111111-1111-1111-1111-111111111111','AUDIT-PRESERVED','audit','PENDING','USD')")
        else:
            assert sql("select count(*) from orders where order_number='AUDIT-PRESERVED'").stdout.strip() == '1'
        command(['docker', 'stop', container])
        command(['docker', 'rm', container])
    print('PASS PostgreSQL/Flyway fresh V1-V6 initialization, repeat startup, constraint enforcement, transaction rollback and data preservation')
finally:
    command(['docker', 'rm', '-f', container], check=False)
    command(['docker', 'rm', '-fv', postgres], check=False)
