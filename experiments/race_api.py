"""Race non-forced ref updates through GitHub's REST API."""
import json, subprocess, sys, collections
from concurrent.futures import ThreadPoolExecutor
R="repos/arobb/agent-protocol-sandbox/git"
def api(method,path,body=None):
    p=subprocess.run(["gh","api","-X",method,f"{R}/{path}"]+(["--input","-"] if body else []),input=json.dumps(body) if body else None,text=True,capture_output=True)
    try: d=json.loads(p.stdout)
    except ValueError: d={"message":p.stderr[:200]}
    return p.returncode==0,d
def commit(parent,msg,tree):
    ok,d=api("POST","commits",{"message":msg,"tree":tree,"parents":[parent]}); assert ok,d; return d["sha"]
ok,d=api("GET","ref/heads/main"); assert ok,d; main=d["object"]["sha"]
tree=api("GET",f"commits/{main}")[1]["tree"]["sha"]
ok,d=api("POST","refs",{"ref":"refs/heads/ledger-race","sha":main}); print("create ledger-race:",ok,"" if ok else d.get("message"))
N=6; out=collections.Counter(); good=0
with ThreadPoolExecutor(N) as ex:
    for n in range(10):
        head=api("GET","ref/heads/ledger-race")[1]["object"]["sha"]
        cs=list(ex.map(lambda i:commit(head,f"round {n} agent {i}",tree),range(N)))
        res=list(ex.map(lambda c:api("PATCH","refs/heads/ledger-race",{"sha":c,"force":False}),cs))
        won=[c for c,(k,_) in zip(cs,res) if k]
        now=api("GET","ref/heads/ledger-race")[1]["object"]["sha"]
        for k,x in res: out["ok" if k else f"{x.get('status')} {x.get('message')}"]+=1
        g=len(won)==1 and now==won[0]; good+=g
        if not g: print("round",n,"winners",len(won),"final is a winner:",now in won)
print("rounds with exactly one winner:",good,"of 10"); print(dict(out))

# A stale agent reads the ledger, then another agent advances it.
head=api("GET","ref/heads/ledger-race")[1]["object"]["sha"]
stale=commit(head,"stale",tree); new=commit(head,"new",tree)
print("newer update accepted:",api("PATCH","refs/heads/ledger-race",{"sha":new,"force":False})[0])
stale_ok,x=api("PATCH","refs/heads/ledger-race",{"sha":stale,"force":False}); print("stale update accepted:",stale_ok,"|",x.get("status"),x.get("message"))
# Does creating a ref also pick one winner?
names=0
with ThreadPoolExecutor(N) as ex:
    for n in range(5):
        res=list(ex.map(lambda i:api("POST","refs",{"ref":f"refs/heads/create-race-{n}","sha":main}),range(N)))
        names+=sum(k for k,_ in res)==1; last=[x.get("message") for k,x in res if not k][:1]
        api("DELETE",f"refs/heads/create-race-{n}")
print("ref creation rounds with exactly one winner:",names,"of 5",last)
api("DELETE","refs/heads/ledger-race")
sys.exit(not(good==10 and names==5 and not stale_ok))
