"""Print CloudFormation parameter overrides that keep each service on the image it is running now.

Without these a stack update would put every task definition back on the bootstrap tag.
Run with AWS credentials: python cloudformation/current_images.py
"""
import json
import subprocess

CLUSTER = "luxeretail-prod"
SERVICES = ["api-gateway", "user-service", "product-service", "inventory-service", "order-service", "notification-service"]


def aws(*args):
    return json.loads(subprocess.run(["aws", *args, "--output", "json"], check=True, capture_output=True, text=True).stdout)


def pascal(name):
    return "".join(part.title() for part in name.split("-"))


for service in SERVICES:
    described = aws("ecs", "describe-services", "--cluster", CLUSTER, "--services", service)["services"]
    if not described:
        continue  # first deployment: the template falls back to the bootstrap tag
    task = aws("ecs", "describe-task-definition", "--task-definition", described[0]["taskDefinition"])["taskDefinition"]
    image = next(c["image"] for c in task["containerDefinitions"] if c["name"] == service)
    print(f"{pascal(service)}Image={image}")
