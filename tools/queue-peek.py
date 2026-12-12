#!/usr/bin/env python3
"""Peek messages in the local ElasticMQ (SQS-compatible) order-events queue.

ElasticMQ's Docker images no longer ship a web UI, so use this script to inspect
what the order-service outbox publisher has sent.

Usage (from the infrastructure-service folder, with the stack running):
    python tools/queue-peek.py
    python tools/queue-peek.py --drain      # also delete the messages after reading

Requires: pip install boto3
"""
import argparse
import json
import os
import sys

import boto3

ENDPOINT = os.getenv("AWS_SQS_ENDPOINT", "http://localhost:9324")
QUEUE = os.getenv("AWS_SQS_ORDER_QUEUE", "order-events")


def main() -> int:
    parser = argparse.ArgumentParser(description="Peek the local ElasticMQ queue")
    parser.add_argument("--drain", action="store_true", help="delete messages after reading")
    parser.add_argument("--max", type=int, default=10, help="max messages to read (default 10)")
    args = parser.parse_args()

    sqs = boto3.client(
        "sqs",
        endpoint_url=ENDPOINT,
        region_name=os.getenv("AWS_REGION", "us-east-1"),
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "x"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "x"),
    )

    try:
        queue_url = sqs.get_queue_url(QueueName=QUEUE)["QueueUrl"]
    except Exception as exc:  # noqa: BLE001
        print(f"queue '{QUEUE}' not found at {ENDPOINT}: {exc}")
        return 1

    response = sqs.receive_message(
        QueueUrl=queue_url,
        MaxNumberOfMessages=min(args.max, 10),
        MessageAttributeNames=["All"],
        VisibilityTimeout=0,  # keep messages visible for other readers
        WaitTimeSeconds=0,
    )
    messages = response.get("Messages", [])
    print(f"endpoint={ENDPOINT}")
    print(f"queue={QUEUE}")
    print(f"messages={len(messages)}")

    for message in messages:
        attributes = message.get("MessageAttributes", {})
        print("-" * 64)
        print("eventType:", attributes.get("eventType", {}).get("StringValue"))
        print("orderId:  ", attributes.get("orderId", {}).get("StringValue"))
        try:
            print("body:", json.dumps(json.loads(message["Body"]), indent=2))
        except (KeyError, json.JSONDecodeError):
            print("body:", message.get("Body"))

        if args.drain:
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
            print("(deleted)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
