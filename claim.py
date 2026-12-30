#!/usr/bin/env python3
# Copyright 2026 Andy Robb
# SPDX-License-Identifier: Apache-2.0
"""Exclusive, expiring claims for agents that share a git remote.

  claim.py run     T-014 [path:<file> ...] -- <command>
                                       claim all, renew while it runs, release at exit
  claim.py publish T-014 [path:<file> ...] [--branch main]
                                       push HEAD only if you still hold every claim
  claim.py claim   T-014                take a claim and print its identity
  claim.py renew   T-014                extend a claim you hold
  claim.py check   T-014                exit 0 only if you still hold it
  claim.py release T-014
  claim.py list                         show resource, owner, expiry (Unix time) and time left

A resource is any string, such as a task ID, or path:<file> for an unmergeable file.
Exit codes are 0 for yes, 1 for no (someone else has it, you lost it, or the branch
has commits that HEAD lacks) and 2 for an error, where the outcome may be unknown.
`run` returns the command's own exit code, or 1 if a claim was refused or lost.
The command must cover the whole task through publish, because claims end when it does.

Every acquisition gets a new identity, so an old holder can't act on a later claim.
`run` passes the identity to its command as AGENT_ID. `claim` prints it, and you set
AGENT_ID to it for renew, check, release and publish. If `claim` exits with 2, it prints
the identity it tried, so that `check` can show whether the claim exists.

Each claim is one ref on the remote. Every write says which value it expects to
replace (--force-with-lease), so when agents race, the remote accepts only one.
`publish` updates the branch and the claims in one atomic push, so a lost claim
rejects the whole push. Expiry compares clocks, so keep machines in sync.

`renew` and `publish` stop their push when the claim expires. A push that has already
reached the remote can still finish after that, but only if no other agent has taken
the claim, because the remote compares the claim's value and not its expiry time.

`run` stops its command before the claims expire if it can't renew them. If `run`
itself is killed with SIGKILL, its command keeps going, but can't publish once another
agent has taken the claim.

Environment: AGENT_ID (a name for claim and run, the claim's identity elsewhere),
CLAIM_REMOTE (origin), CLAIM_PREFIX (refs/claims/).
"""
import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
import uuid

REMOTE = os.environ.get("CLAIM_REMOTE", "origin")
PREFIX = os.environ.get("CLAIM_PREFIX", "refs/claims/")


class Error(Exception):
    pass


stop_at = float("inf")   # run sets this so that no git call outlasts its claims


def kill_group(p, sig):
    try:
        os.killpg(p.pid, sig)
    except (ProcessLookupError, PermissionError):  # process is gone (macOS raises PermissionError)
        pass


def git(*args, stdin="", until=float("inf"), limit=60, env=None):
    """Run git, with env added to the environment. Give up at `until`, or after `limit` seconds."""
    limit = min(limit, stop_at - time.time(), until - time.time())
    if limit <= 0:
        raise Error(f"no time left for git {args[0]}")
    p = subprocess.Popen(["git", *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, errors="surrogateescape",
                         start_new_session=True, env={**os.environ, **(env or {})})
    try:
        out, err = p.communicate(stdin, timeout=limit)
    except BaseException as e:   # also stop git's helpers, which can hold the pipes open
        kill_group(p, signal.SIGKILL)
        p.communicate()
        if isinstance(e, subprocess.TimeoutExpired):
            raise Error(f"git {args[0]} timed out")
        raise
    if p.returncode:
        kill_group(p, signal.SIGKILL)    # a helper can outlive a git that failed
        raise Error(f"git {args[0]}: {err.strip()}")
    return out.rstrip("\n")


def ref_for(resource):
    return PREFIX + hashlib.sha256(resource.encode()).hexdigest()[:20]


def remote_refs(*patterns):
    """Map of ref name to commit id on the remote."""
    lines = git("ls-remote", REMOTE, *patterns).splitlines()
    return {ref: sha for sha, ref in (line.split("\t") for line in lines)}


def read(ref, sha):
    git("fetch", "-q", "--no-write-fetch-head", REMOTE, ref)
    return json.loads(git("log", "-1", "--format=%B", sha))


def swap(ref, old, new, until=float("inf")):
    """Replace old with new on the remote. False if someone else got there first.

    An empty old means the ref must not exist. An empty new deletes it.
    """
    try:
        git("push", "-q", "--no-follow-tags", f"--force-with-lease={ref}:{old}", REMOTE, f"{new}:{ref}",
            until=until)
        return True
    except Error:
        now = remote_refs(ref).get(ref, "")
        if now == new:       # the push succeeded, but the reply was lost
            return True
        if now != old:
            return False
        raise                # nothing changed, so this was a real failure


def current(resource):
    """(commit id, claim) for a resource, or ("", None) if unclaimed."""
    ref = ref_for(resource)
    sha = remote_refs(ref).get(ref, "")
    while sha:
        try:
            return sha, read(ref, sha)
        except Error:
            now = remote_refs(ref).get(ref, "")
            if now == sha:
                raise
            sha = now            # the claim changed during the read, so read it again
    return "", None


def held_by(claim, owner):
    return bool(claim) and claim["owner"] == owner and claim["expires"] > time.time()


def new_claim(resource, owner, ttl, published=None, floor=0):
    """Create a claim commit. Returns (commit id, expiry).

    published identifies the last publish operation that changed this claim. The expiry is
    never earlier than floor, because a supervisor may rely on the expiry that it saw.
    """
    expires = max(floor, time.time() + ttl)
    body = json.dumps({"resource": resource, "owner": owner, "expires": expires,
                       "published": published, "nonce": uuid.uuid4().hex})
    return git("-c", "user.name=claims", "-c", "user.email=claims@localhost",
               "commit-tree", "-m", body, git("mktree")), expires


def identity(name):
    return f"{name or 'agent'}-{uuid.uuid4().hex[:12]}"


def take(resource, owner, ttl):
    """Acquire an unclaimed or expired resource. Returns (ok, who has it)."""
    sha, claim = current(resource)
    if claim and claim["expires"] > time.time():
        return False, claim["owner"]
    new, expires = new_claim(resource, owner, ttl)
    if not swap(ref_for(resource), sha, new, until=expires):
        return False, "another agent"
    if time.time() >= expires:
        return False, "nobody, because the claim expired before it was confirmed"
    return True, owner


def renew(resource, owner, ttl):
    """Extend a live claim. False if it was lost or expired. Never acquires."""
    for _ in range(3):   # a publish by the same owner can change the ref first
        sha, claim = current(resource)
        if not held_by(claim, owner):
            return False
        new, expires = new_claim(resource, owner, ttl, claim["published"], claim["expires"])
        if swap(ref_for(resource), sha, new, until=claim["expires"]):
            return time.time() < expires
    raise Error(f"{resource} kept changing during renewal")


def contains(new, old):
    """True if commit new includes commit old."""
    p = subprocess.run(["git", "merge-base", "--is-ancestor", old, new],
                       capture_output=True, text=True)
    if p.returncode > 1:
        raise Error(f"git merge-base: {p.stderr.strip()}")
    return p.returncode == 0


def branch_tip(target):
    tip = remote_refs(target).get(target, "")
    if tip:
        git("fetch", "-q", "--no-write-fetch-head", REMOTE, target)
    return tip


def publish(resources, owner, ttl, branch, changes=None):
    """Push HEAD to branch and renew every claim, or change nothing.

    changes replaces the branch. It maps full ref names to (old, new) commit ids, which are
    empty for a ref that doesn't exist. That push may last until the claims expire. If ttl
    is None, each claim keeps its expiry. Returns (True, commit) or (False, reason).
    """
    head, target = git("rev-parse", "HEAD"), f"refs/heads/{branch}"
    if changes:
        old, new_refs = ({ref: c[i] for ref, c in changes.items()} for i in (0, 1))

    def state():
        if not changes:
            return branch_tip(target)
        refs = remote_refs(*changes)
        return {ref: refs.get(ref, "") for ref in changes}

    operation = uuid.uuid4().hex     # shows later whether this push succeeded
    for _ in range(3):   # a renewal by the same owner can change a ref first
        leases, updates, before = [], [], {}
        until = renewed = float("inf")
        for r in resources:
            sha, claim = current(r)
            if not held_by(claim, owner):
                return False, f"lost claim on {r}"
            ref = ref_for(r)
            before[ref] = sha
            new, expires = new_claim(r, owner, ttl or 0, operation, claim["expires"])
            until = min(until, claim["expires"])
            renewed = min(renewed, expires)
            leases.append(f"--force-with-lease={ref}:{sha}")
            updates.append(f"{new}:{ref}")
        tip = state()
        if changes:
            if tip != old:
                return False, "another agent changed the refs"
            leases += [f"--force-with-lease={ref}:{sha}" for ref, sha in old.items()]
            updates += [f"{sha}:{ref}" for ref, sha in new_refs.items()]
        elif tip and not contains(head, tip):
            return False, f"{branch} has commits that HEAD lacks"
        else:
            updates.append(f"{head}:{target}")
        try:
            git("push", "-q", "--no-follow-tags", "--atomic", *leases, REMOTE, *updates,
                until=until, **({"limit": float("inf")} if changes else {}))
        except Error:
            claims = [current(r) for r in resources]
            mine = [bool(c) and c["owner"] == owner for _, c in claims]
            # The push changes everything or nothing, so one claim shows that it succeeded.
            if not any(m and c["published"] == operation for m, (_, c) in zip(mine, claims)):
                now = state()
                if not all(mine) and (now == new_refs if changes else now and contains(now, head)):
                    raise Error("lost a claim, but the remote already has the change, "
                                "so this push or another agent's may have made it")
                if now == tip and [sha for sha, _ in claims] == list(before.values()):
                    raise                # nothing changed, so this was a real failure
                continue
        if time.time() >= renewed:
            raise Error(f"published {head}, but the claims have expired")
        return True, head
    return False, "renewals or other pushes kept getting in first, so nothing was pushed. Try again"


def release(resource, owner):
    sha, claim = current(resource)
    return bool(claim) and claim["owner"] == owner and swap(ref_for(resource), sha, "")


def stop(child, grace):
    """Stop the command and everything in its process group."""
    kill_group(child, signal.SIGTERM)
    try:
        child.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        pass
    kill_group(child, signal.SIGKILL)
    child.wait()


def release_all(resources, owner):
    for r in resources:
        try:
            release(r, owner)
        except Error as e:
            print(f"release failed, {r} will expire: {e}", file=sys.stderr)


def renew_all(resources, owner, ttl):
    """Renew every claim. False if any was lost."""
    for r in resources:
        if not renew(r, owner, ttl):
            print(f"lost claim on {r}, stopping", file=sys.stderr)
            return False
    return True


def run(resources, owner, ttl, command):
    global stop_at
    child, taken = None, []
    grace = min(10, ttl / 10)
    margin = 2 * grace           # stop this long before expiry
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        stop_at = time.time() + ttl - margin
        for r in resources:      # take all or none without waiting, to avoid deadlock
            taken.append(r)      # release it even if the outcome is unknown
            ok, info = take(r, owner, ttl)
            if not ok:
                taken.pop()
                print(f"refused: {r} is held by {info}", file=sys.stderr)
                return 1
        child = subprocess.Popen(command, start_new_session=True,
                                 env={**os.environ, "AGENT_ID": owner})
        while True:
            try:
                return child.wait(timeout=max(0, min(ttl / 4, stop_at - time.time())))
            except subprocess.TimeoutExpired:
                pass
            started = time.time()
            try:
                if not renew_all(taken, owner, ttl):
                    return 1
                stop_at = started + ttl - margin
            except Error as e:   # on network errors, run until claims near expiry
                print(f"renew failed: {e}", file=sys.stderr)
                if time.time() >= stop_at:
                    print("claims about to expire, stopping", file=sys.stderr)
                    return 1
    finally:
        if child:
            stop(child, grace)
        stop_at = time.time() + 30
        release_all(taken, owner)


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["run", "publish", "claim", "renew", "check", "release", "list"])
    p.add_argument("resource", nargs="*")
    p.add_argument("--ttl", type=float, default=30, help="minutes (default 30)")
    p.add_argument("--branch", default="main", help="where publish pushes (default main)")
    argv = sys.argv[1:]
    command = []
    if "--" in argv:
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    a = p.parse_args(argv)
    ttl, owner = a.ttl * 60, os.environ.get("AGENT_ID", "")

    if a.action == "list":
        for ref, sha in remote_refs(PREFIX + "*").items():
            c = read(ref, sha)
            left = (c["expires"] - time.time()) / 60
            print(f"{c['resource']}\t{c['owner']}\t{c['expires']:.3f}\t"
                  + (f"{left:.0f} min left" if left > 0 else "expired"))
        return 0
    if not a.resource:
        p.error("a resource is required")
    resources = list(dict.fromkeys(a.resource))
    if a.action == "run":
        if not command:
            p.error("run needs a command after --")
        return run(resources, identity(owner), ttl, command)
    if a.action != "publish" and len(resources) > 1:
        p.error("only run and publish take several resources")
    resource = resources[0]
    if a.action == "claim":
        owner = identity(owner)
        try:
            ok, info = take(resource, owner, ttl)
        except Error:
            print(owner)     # the claim may exist, so the caller needs its identity
            raise
        print(info if ok else f"refused: held by {info}", file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if not owner:
        p.error("set AGENT_ID to the identity that claim printed")
    if a.action == "publish":
        ok, info = publish(resources, owner, ttl, a.branch)
        print(f"published {info}" if ok else f"refused: {info}",
              file=sys.stdout if ok else sys.stderr)
        return 0 if ok else 1
    if a.action == "renew":
        return 0 if renew(resource, owner, ttl) else 1
    if a.action == "check":
        return 0 if held_by(current(resource)[1], owner) else 1
    return 0 if release(resource, owner) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Error as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)
