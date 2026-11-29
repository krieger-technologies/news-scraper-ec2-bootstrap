"""Offline test of lambda/orchestrator.py with fake AWS clients (no AWS calls, no boto3 needed).
Run from the repo root:  python3 -I lambda/test_orchestrator.py
"""
import importlib, os, sys, types
calls = []
class Fake:
    def __init__(self, name): self.name = name; self.cfg = {}
    def __getattr__(self, op):
        def f(*a, **kw):
            kw = {**({"_args": a} if a else {}), **kw}
            calls.append((self.name, op, kw))
            v = self.cfg.get(op)
            if isinstance(v, Exception): raise v
            return v(kw) if callable(v) else v
        return f
clients = {n: Fake(n) for n in ("ec2", "ssm", "sns")}
sys.modules["boto3"] = types.SimpleNamespace(client=lambda n: clients[n])
os.environ.update(INSTANCE_ID="i-test", OUTPUT_BUCKET="test-bucket", TOPIC_ARN="arn:test")
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent)); o = importlib.import_module("orchestrator")
o.time.sleep = lambda s: None
clock = [0.0]; o.time.monotonic = lambda: clock.__setitem__(0, clock[0] + 10) or clock[0]
waiter = types.SimpleNamespace(wait=lambda **kw: calls.append(("ec2", "waiter.wait", kw)))
clients["ec2"].cfg["get_waiter"] = lambda kw: waiter
state = lambda s: {"Reservations": [{"Instances": [{"State": {"Name": s}}]}]}
online = {"InstanceInformationList": [{"PingStatus": "Online"}]}
ops = lambda: [(n, op) for n, op, _ in calls]
def case(title, setup, expect_raise=False):
    calls.clear(); clock[0] = 0
    for c in clients.values(): c.cfg = {"get_waiter": clients["ec2"].cfg["get_waiter"]} if c.name == "ec2" else {}
    setup()
    try:
        r = o.lambda_handler({}, None); raised = None
    except Exception as e:
        r, raised = None, e
    ok = (raised is not None) == expect_raise
    print(f"{'ok  ' if ok else 'FAIL'} {title}\n     result={r} raised={type(raised).__name__ if raised else None}\n     calls={ops()}")
    return r
def s_stopped():
    clients["ec2"].cfg["describe_instances"] = state("stopped")
    clients["ssm"].cfg["describe_instance_information"] = online
    clients["ssm"].cfg["send_command"] = {"Command": {"CommandId": "cmd-1"}}
case("A. stopped box: start, wait running + Online, send command", s_stopped)
sent = [kw for n, op, kw in calls if op == "send_command"][0]
print("     commands:"); [print("       ", c) for c in sent["Parameters"]["commands"]]
print("     timeout", sent["Parameters"]["executionTimeout"], "| output", sent["OutputS3BucketName"], sent["OutputS3KeyPrefix"])
def s_running():
    clients["ec2"].cfg["describe_instances"] = state("running")
case("B. box already running: skip + alert, never start", s_running)
print("     sns:", [kw["Subject"] for n, op, kw in calls if op == "publish"])
def s_pending():
    clients["ec2"].cfg["describe_instances"] = state("stopping")
case("B2. box stopping: also skipped", s_pending)
def s_never_online():
    s_stopped(); clients["ssm"].cfg["describe_instance_information"] = {"InstanceInformationList": [{"PingStatus": "ConnectionLost"}]}
case("C. agent registered but never Online: stop the box, raise", s_never_online, expect_raise=True)
def s_late_online():
    s_stopped(); seq = iter([{"InstanceInformationList": []}, {"InstanceInformationList": [{"PingStatus": "ConnectionLost"}]}, online])
    clients["ssm"].cfg["describe_instance_information"] = lambda kw: next(seq)
case("D. agent comes Online on the 3rd poll: proceeds", s_late_online)
def s_send_fails():
    s_stopped(); clients["ssm"].cfg["send_command"] = RuntimeError("InvalidInstanceId")
case("E. send_command fails: stop the box, raise", s_send_fails, expect_raise=True)
