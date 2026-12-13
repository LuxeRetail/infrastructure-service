"""Offline structural checks for the generated CloudFormation template."""
import json
import re
from pathlib import Path

path = Path(__file__).with_name("prod.json")
template = json.loads(path.read_text())
resources = template["Resources"]
parameters = template["Parameters"]
names = set(resources) | set(parameters) | {"AWS::AccountId", "AWS::Region", "AWS::Partition", "AWS::NoValue"}


def check(value):
    if isinstance(value, list):
        for item in value: check(item)
    elif isinstance(value, dict):
        if "Ref" in value:
            assert value["Ref"] in names, value
        if "Fn::GetAtt" in value:
            assert value["Fn::GetAtt"][0] in resources, value
        if "Fn::Sub" in value:
            expression = value["Fn::Sub"]
            if isinstance(expression, str):
                for token in re.findall(r"\$\{([^}]+)\}", expression):
                    assert token.split(".")[0] in names, (token, expression)
        for nested in value.values(): check(nested)


check(template)
assert len(resources) <= 500
assert sum(item["Type"] == "AWS::DynamoDB::Table" for item in resources.values()) == 20
assert all(item["Properties"]["TableName"].startswith("prod_") for item in resources.values() if item["Type"] == "AWS::DynamoDB::Table")
assert sum(item["Type"] == "AWS::ECS::Service" for item in resources.values()) == 7  # six applications plus Jaeger
assert sum(item["Type"] == "AWS::ECR::Repository" for item in resources.values()) == 6
assert "ProductImagesBucket" in resources and "ProductServiceTaskRole" in resources
assert {"JaegerService", "FrontendDistribution", "BackupPlan", "Trail", "FrontendDeployRole"} <= set(resources)
print(f"Checked {len(resources)} resources and all intrinsic references")
