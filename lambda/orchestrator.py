"""Lambda `EC2-ETL-news-scraper-orchestrator`: start the news ETL box, run etl/news_scraper.py through SSM, shut it down.

Triggered nightly by EventBridge Scheduler (`daily-etl-schedule`). Environment variables (set in the Lambda console):
  INSTANCE_ID     the news ETL box's instance ID
  OUTPUT_BUCKET   bucket for the SSM run output (s3://OUTPUT_BUCKET/automation-history/)
  TOPIC_ARN       SNS topic for alerts

What it does:
  1. If the box is NOT stopped (e.g. someone is working on it), it does nothing and sends an alert: the nightly would
     otherwise shut the box down under them. The next night's run picks up the emails it missed.
  2. Starts the box, waits until it is running AND its SSM agent reports Online (registered is not enough).
  3. Sends AWS-RunShellScript (as root, like before): a dead-man `shutdown -h +45` first (the box stops even if
     everything hangs), then the ETL, then `shutdown -h +1` (leaves SSM a minute to report), and exits with the ETL's
     code. news_scraper.py exits 1 on every abort, so a failed night shows as a Failed command (an EventBridge rule
     turns that into an alert). The old version ended with `exit 0`, so every night looked successful.
  4. If anything goes wrong after starting the box, it stops the box again and re-raises (the Lambda error alarm fires).
The Lambda does not wait for the pipeline itself; it returns once the command is accepted.
"""
import os
import time

import boto3

ec2 = boto3.client("ec2")
ssm = boto3.client("ssm")
sns = boto3.client("sns")

PROJECT = "/home/ec2-user/home/ETL-project"
EXECUTION_TIMEOUT_S = 1800          # SSM kills the script after this (old Lambda: 1200); the dead-man timer is longer
DEAD_MAN_MIN = 45
SSM_ONLINE_TIMEOUT_S = 300


def nightly_commands() -> list[str]:
    return [
        'echo "news ETL: start $(date -u +%FT%TZ)"',
        f"shutdown -h +{DEAD_MAN_MIN} 'news ETL: dead-man timer'",
        f"cd {PROJECT} || exit 1",
        f"{PROJECT}/venv/bin/python etl/news_scraper.py",
        "rc=$?",
        'echo "news ETL: news_scraper.py exit $rc at $(date -u +%FT%TZ)"',
        "shutdown -h +1 'news ETL: done'",
        "exit $rc",
    ]


def notify(subject: str, message: str) -> None:
    sns.publish(TopicArn=os.environ["TOPIC_ARN"], Subject=subject[:100], Message=message)


def instance_state(instance_id: str) -> str:
    r = ec2.describe_instances(InstanceIds=[instance_id])
    return r["Reservations"][0]["Instances"][0]["State"]["Name"]


def wait_ssm_online(instance_id: str, timeout_s: int) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        info = ssm.describe_instance_information(
            Filters=[{"Key": "InstanceIds", "Values": [instance_id]}]).get("InstanceInformationList", [])
        if info and info[0].get("PingStatus") == "Online":
            return
        time.sleep(10)
    raise TimeoutError(f"SSM agent on {instance_id} not Online after {timeout_s}s")


def lambda_handler(event, context):
    instance_id, bucket = os.environ["INSTANCE_ID"], os.environ["OUTPUT_BUCKET"]

    state = instance_state(instance_id)
    if state != "stopped":
        msg = (f"The news ETL box was '{state}' at the scheduled time, so tonight's run was skipped "
               f"(it would have shut the box down). Stop the box when you're done; the next run catches up.")
        print(msg)
        notify("news ETL: SKIPPED (box not stopped)", msg)
        return {"status": "skipped", "state": state}

    ec2.start_instances(InstanceIds=[instance_id])
    try:
        ec2.get_waiter("instance_running").wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 5, "MaxAttempts": 36})
        wait_ssm_online(instance_id, SSM_ONLINE_TIMEOUT_S)
        r = ssm.send_command(
            InstanceIds=[instance_id],
            DocumentName="AWS-RunShellScript",
            Comment="news ETL nightly",
            Parameters={"commands": nightly_commands(), "executionTimeout": [str(EXECUTION_TIMEOUT_S)]},
            OutputS3BucketName=bucket,
            OutputS3KeyPrefix="automation-history",
        )
    except Exception:
        ec2.stop_instances(InstanceIds=[instance_id])      # never leave the box running after a failed start
        raise
    command_id = r["Command"]["CommandId"]
    print(f"news ETL started: command {command_id}")
    return {"status": "started", "command_id": command_id}
