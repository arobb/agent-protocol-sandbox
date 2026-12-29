"""Run one claim request and push the result as results/<id>."""
import json, os, re, subprocess, sys, time
name = os.environ["ID"].removeprefix("requests/")
r = json.load(open("request.json"))
ok = lambda s: isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,100}", s)
who = r.get("identity") or r.get("name")
if r["action"] not in ("claim", "renew", "check", "release", "publish") or not ok(who) or not all(map(ok, r["resources"])):
    sys.exit("invalid request")
if r["action"] == "publish":
    if not re.fullmatch(r"[0-9a-f]{40}", r["commit"]): sys.exit("invalid commit")
    subprocess.run(["git", "fetch", "-q", "origin", r["commit"]], check=True)
    subprocess.run(["cp", "claim.py", "/tmp/claim.py"], check=True)
    subprocess.run(["git", "checkout", "-q", "-f", r["commit"]], check=True)
tool = "/tmp/claim.py" if r["action"] == "publish" else "claim.py"
p = subprocess.run([sys.executable, tool, r["action"], *r["resources"], "--ttl", str(float(r.get("ttl", 30)))],
                   env={**os.environ, "AGENT_ID": who}, capture_output=True, text=True)
result = json.dumps({"exit": p.returncode, "output": p.stdout.strip(), "error": p.stderr.strip(), "finished": time.time()})
print(result)
git = ["git", "-c", "user.name=broker", "-c", "user.email=broker@localhost"]
tree = subprocess.run(["git", "mktree"], input="100644 blob " + subprocess.run(["git", "hash-object", "-w", "--stdin"], input=result, text=True, capture_output=True).stdout.strip() + "\tresult.json\n", text=True, capture_output=True).stdout.strip()
c = subprocess.run([*git, "commit-tree", "-m", "result", tree], capture_output=True, text=True).stdout.strip()
subprocess.run(["git", "push", "-q", "origin", f"{c}:refs/heads/results/{name}"], check=True)
