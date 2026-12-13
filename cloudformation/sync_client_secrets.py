"""Copy generated Cognito M2M client secrets to SSM without printing them."""
import json
import subprocess


STACK = "luxeretail-trial"
CLIENTS = ("product-service", "order-service", "notification-service")


def aws(*args):
    return subprocess.run(["aws", *args], check=True, capture_output=True, text=True).stdout


def main():
    outputs = json.loads(aws("cloudformation", "describe-stacks", "--stack-name", STACK, "--query", "Stacks[0].Outputs", "--output", "json"))
    values = {entry["OutputKey"]: entry["OutputValue"] for entry in outputs}
    pool = values["UserPoolId"]
    for service in CLIENTS:
        clients = json.loads(aws("cognito-idp", "list-user-pool-clients", "--user-pool-id", pool, "--max-results", "60", "--output", "json"))["UserPoolClients"]
        client = next(item for item in clients if item["ClientName"] == service)
        detail = json.loads(aws("cognito-idp", "describe-user-pool-client", "--user-pool-id", pool, "--client-id", client["ClientId"], "--output", "json"))
        secret = detail["UserPoolClient"]["ClientSecret"]
        parameter = f"/{STACK}/{service}/cognito-client-secret"
        aws("ssm", "put-parameter", "--name", parameter, "--type", "SecureString", "--value", secret, "--overwrite")
        print(f"Updated SSM parameter {parameter}")


if __name__ == "__main__":
    main()
