#!/usr/bin/env python3
# Copyright 2026 Andy Robb
# SPDX-License-Identifier: Apache-2.0
"""Saves unfinished work on a claimed task, so that another agent can resume it.

  checkpoint.py save   T-014 [path:<file> ...] --meta <json file, or - for stdin>
                                       save the working tree and print the checkpoint's id
  checkpoint.py list   T-014           show id, Unix time, identity and status, oldest first
  checkpoint.py show   T-014 <id>      print a checkpoint's metadata as JSON
  checkpoint.py verify T-014 <id>      exit 0 only if the checkpoint is complete
  checkpoint.py resume T-014 <id>      restore it on a new local branch, under a new claim
  checkpoint.py drop   T-014           delete the task's checkpoints, after it is merged

CHECKPOINT_TO has no default, and every command fails until you set it:
  remote             a ref for each checkpoint on CLAIM_REMOTE. The remote gets all of the work.
  /absolute/folder   a Git bundle and a manifest for each checkpoint. No project content
                     goes to any remote.
Claims contain resource names, such as path:<file>, and always go to CLAIM_REMOTE. If those
names can't be public, CLAIM_REMOTE must also be an authorized private remote.

The metadata file needs these fields:
  {"status": "...", "checks": [{"command": "...", "exit_code": 1}],
   "known_failures": ["..."], "next_action": "..."}
Use null as the exit code of a check that hasn't run. `save` adds the format version, task,
identity, time, target branch, base, head and not_included.

save, resume and drop need AGENT_ID to hold a live claim on the task. `save` doesn't extend
the claim. It includes untracked files and lists them, but never includes ignored files. It
doesn't change HEAD, the index or any file. The checkpoint is a commit whose parent is HEAD.

A checkpoint can't hold the content of Git LFS files, submodules or nested repositories, and
leaves out changes to files marked skip-worktree or assume-unchanged. `save` keeps everything
else, warns, and lists those that differ from the target branch in not_included.

In remote mode, the checkpoint and the claims change in one atomic push, so the remote rejects
a worker that lost its claim. A folder can't do that. A worker that loses its claim just after
`save` or `drop` checked it can still add a checkpoint, or delete those that it listed before
the check. A folder checkpoint survives the loss of the workspace only if the folder does.

A remote upload can last until the claims expire. Under `claim.py run`, a renewal during the
upload makes the remote reject it. `save` then tries again, up to three times in all, so an
upload should take less than a quarter of the claim's lifetime.

If `resume` is interrupted, run it again in a new clone.

Exit codes are 0 for yes, 1 for no (the claim was lost, or a checkpoint is missing,
incomplete or unreadable) and 2 for an error, where the outcome may be unknown.

Environment: AGENT_ID, CHECKPOINT_TO, CHECKPOINT_PREFIX (refs/checkpoints/, or a prefix under
refs/heads/ for a host that accepts only branches), CLAIM_REMOTE and CLAIM_PREFIX.
"""
import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sys
import tempfile
import time

sys.dont_write_bytecode = True   # a cache folder would make the working tree dirty
import claim
from claim import Error, git

PREFIX = os.environ.get("CHECKPOINT_PREFIX", "refs/checkpoints/")
TIP = "refs/checkpoint/tip"      # the ref's name in bundles and scratch repositories
LONG = 1800                      # seconds allowed for copying a repository
FORMAT = 1
NAME = r"(\d+)-([0-9a-f]{40,64})"       # time in ms, then id
GIVEN = {"status": str, "checks": list, "known_failures": list, "next_action": str}
ADDED = {"format": int, "task": str, "identity": str, "time": (int, float), "branch": str,
         "base": (str, type(None)), "head": str, "not_included": list}


class Refused(Exception):
    pass


def say(text):
    print(text, file=sys.stderr)


def key_for(task):
    return hashlib.sha256(task.encode()).hexdigest()[:20]


def problem(meta, fields):
    """What is wrong with the metadata, or None."""
    if not isinstance(meta, dict):
        return "the metadata isn't a JSON object"
    for name, kind in fields.items():
        if not isinstance(meta.get(name, ...), kind):
            return f"the metadata field {name} is missing or has the wrong type"
        if kind is str and not meta[name].strip():
            return f"the metadata field {name} is empty"
    for c in meta["checks"]:
        if not (isinstance(c, dict) and isinstance(c.get("command"), str)
                and type(c.get("exit_code", ...)) in (int, type(None))):
            return "each check needs a command and an exit_code"
    return None


@contextlib.contextmanager
def scratch():
    """An empty repository, so that a read can't be satisfied by local objects."""
    with tempfile.TemporaryDirectory(prefix="checkpoint-", ignore_cleanup_errors=True) as repo:
        git("init", "-q", "--bare", "--template=",
            "--object-format=" + git("rev-parse", "--show-object-format"), repo)
        # Keep the remote's address and credentials, but copy every object.
        config = os.path.abspath(git("rev-parse", "--git-common-dir")) + "/config"
        git("--git-dir", repo, "config", "include.path", config)
        git("--git-dir", repo, "config", f"remote.{claim.REMOTE}.promisor", "false")
        yield repo


def check_claims(resources, owner):
    for r in resources:
        if not claim.held_by(claim.current(r)[1], owner):
            raise Refused(f"you have no live claim on {r}")


class Remote:
    """Each checkpoint has its own ref, <prefix><task key>/<time in ms>-<id>."""

    def find(self, key):
        """Map of (time, id) to the checkpoint's ref and commit."""
        found = {}
        for ref, sha in claim.remote_refs(f"{PREFIX}{key}/*").items():
            m = re.fullmatch(re.escape(f"{PREFIX}{key}/") + NAME, ref)
            if m:
                found[int(m[1]), m[2]] = ref, sha
        return found

    def source(self, entry):
        return claim.REMOTE, entry[0]

    def change(self, resources, owner, changes):
        ok, info = claim.publish(resources, owner, None, "", changes)
        if not ok:
            raise Refused(info)

    def save(self, key, ms, id, resources, owner):
        self.change(resources, owner, {f"{PREFIX}{key}/{ms}-{id}": ("", id)})

    def drop(self, entries, task, owner):
        self.change([task], owner, {ref: (sha, "") for ref, sha in entries})


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Folder:
    """Files are named <task key>-<time in ms>-<id>. The manifest is written last."""

    def __init__(self, path):
        self.path = path

    def find(self, key):
        """Map of (time, id) to the paths of the checkpoint's files."""
        found = {}
        for name in os.listdir(self.path):
            m = re.fullmatch(f"{key}-{NAME}\\..+", name)
            if m:
                found.setdefault((int(m[1]), m[2]), []).append(os.path.join(self.path, name))
        return found

    def source(self, entry):
        """The bundle to read. Raises Error if the manifest doesn't vouch for it."""
        folder, name = os.path.split(entry[0])
        stem = os.path.join(folder, name.partition(".")[0])
        try:
            with open(stem + ".json") as f:
                manifest = json.load(f)
        except FileNotFoundError:
            raise Error("it is incomplete, because it has no manifest")
        except ValueError:
            raise Error("its manifest is corrupt")
        if not os.path.exists(stem + ".bundle"):
            raise Error("its bundle is missing")
        if manifest != {"format": FORMAT, "sha256": digest(stem + ".bundle")}:
            raise Error("its bundle doesn't match its manifest")
        return stem + ".bundle", TIP

    def save(self, key, ms, id, resources, owner):
        stem = os.path.join(self.path, f"{key}-{ms}-{id}")
        bundle, manifest = stem + ".bundle", stem + ".json"
        temporary = [bundle + ".tmp", manifest + ".tmp"]
        if any(os.path.exists(p) for p in [bundle, manifest, *temporary]):
            raise Error(f"{stem} already exists")
        try:
            with scratch() as repo:
                with open(repo + "/objects/info/alternates", "w") as f:
                    f.write(os.path.abspath(git("rev-parse", "--git-path", "objects")) + "\n")
                git("--git-dir", repo, "update-ref", TIP, id)
                git("--git-dir", repo, "bundle", "create", "-q", temporary[0], TIP, limit=LONG)
            sync(temporary[0])
            with open(temporary[1], "w") as f:
                json.dump({"format": FORMAT, "sha256": digest(temporary[0])}, f)
            sync(temporary[1])
            with scratch() as repo:
                read_from(repo, (temporary[0], TIP), key, id)
            check_claims(resources, owner)
            os.rename(temporary[0], bundle)
            os.rename(temporary[1], manifest)
            sync(self.path)
        except BaseException:
            for p in temporary:
                with contextlib.suppress(FileNotFoundError):
                    os.remove(p)
            raise

    def drop(self, entries, task, owner):
        check_claims([task], owner)
        paths = [p for entry in entries for p in entry]
        for path in sorted(paths, key=lambda p: not p.endswith(".json")):    # manifests first
            os.remove(path)
        sync(self.path)


def destination():
    to = os.environ.get("CHECKPOINT_TO", "")
    if to == "remote":
        p, q = PREFIX, claim.PREFIX
        if not re.fullmatch(r"refs/([\w-]+/)+", p) or p.startswith(q) or q.startswith(p):
            raise Error("CHECKPOINT_PREFIX must look like refs/checkpoints/ and be separate "
                        "from CLAIM_PREFIX")
        return Remote()
    if not os.path.isabs(to):
        raise Error("set CHECKPOINT_TO to `remote` or to the absolute path of a local folder. "
                    "Nothing was saved or sent")
    if not os.path.isdir(to):
        raise Error(f"the checkpoint folder {to} doesn't exist")
    folder = os.path.realpath(to)
    for inside in (os.getcwd(), git("rev-parse", "--git-common-dir")):
        inside = os.path.realpath(inside)
        if os.path.commonpath([inside, folder]) == inside:
            raise Error(f"the checkpoint folder {to} is in the workspace, which can be lost")
    return Folder(folder)


def read_from(repo, source, key, id):
    """Copy a checkpoint into repo and return its metadata. Raises Error if it isn't usable."""
    where, ref = source
    git("--git-dir", repo, "fetch", "-q", "--no-tags", "--no-filter", where, f"+{ref}:{TIP}",
        limit=LONG)
    if git("--git-dir", repo, "rev-parse", TIP) != id:
        raise Error("it holds another commit")
    parent, _, message = git("--git-dir", repo, "log", "-1", "--format=%P%n%B", id).partition("\n")
    try:
        meta = json.loads(message)
    except ValueError:
        raise Error("its commit has no metadata")
    bad = problem(meta, {**ADDED, **GIVEN})
    if bad:
        raise Error(bad)
    if (meta["format"], key_for(meta["task"]), meta["head"]) != (FORMAT, key, parent):
        raise Error("its metadata doesn't match its format, task or parent")
    return meta


def read_all(store, key):
    """Yield (id, metadata, None) or (id, None, what is wrong) for each one, oldest first."""
    with scratch() as repo:
        for (_, id), entry in sorted(store.find(key).items()):
            try:
                yield id, read_from(repo, store.source(entry), key, id), None
            except Error as e:
                yield id, None, e


def last_complete(checkpoints):
    ids = [id for id, _, bad in checkpoints if not bad]
    return (f"The task's last complete checkpoint is {ids[-1]}. To use it, name it yourself"
            if ids else "The task has no complete checkpoint")


def usable(store, key, id, repo):
    """Copy a checkpoint into repo and return its metadata. Raises Refused if it isn't usable."""
    found = store.find(key)
    names = sorted(n for n in found if n[1] == id)
    try:
        if not names:
            raise Error("it doesn't exist")
        meta = read_from(repo, store.source(found[names[0]]), key, id)
    except Error as e:
        raise Refused(f"checkpoint {id} can't be used: {e}. " + last_complete(read_all(store, key)))
    if names[0] != max(found):
        say(f"checkpoint {id} is not the newest. {max(found)[1]} is newer")
    return meta


def split(text):
    return text.split("\0")[:-1]


def changes(raw):
    """(new mode, path) for each file that a raw diff doesn't delete."""
    fields = split(raw)      # ":<old mode> <new mode> <old id> <new id> <status>", then the path
    return [(c.split()[1], p) for c, p in zip(fields[::2], fields[1::2]) if not c.endswith("D")]


def snapshot(head, base):
    """Write the working tree as a git tree, using a copy of the index.

    Returns its id and the paths that differ from base but whose content it can't hold.
    """
    others = split(git("ls-files", "-z", "--others", "--exclude-standard"))
    nested = [p.rstrip("/") for p in others if p.endswith("/")]
    new = [p for p in others if not p.endswith("/")]
    say(f"{len(new)} untracked files included" + "".join(f"\n  {json.dumps(n)}" for n in new))
    with tempfile.TemporaryDirectory(prefix="checkpoint-", ignore_cleanup_errors=True) as d:
        env = {"GIT_INDEX_FILE": d + "/index"}
        with contextlib.suppress(FileNotFoundError):
            # copy2 keeps the time, which git needs to notice edits made just after the index
            shutil.copy2(git("rev-parse", "--git-path", "index"), d + "/index")
        git("add", "-A", "--sparse", "--", ".", *(f":(exclude,literal){p}" for p in nested),
            env=env, limit=LONG)
        tree = git("write-tree", env=env)
        # Clear the marks that hide changes, then list what the snapshot missed.
        marked = [line[2:] for line in split(git("ls-files", "-v", "-z", env=env))
                  if line[0].islower() or line[0] == "S" and os.path.lexists(line[2:])]
        for flag in ("--no-assume-unchanged", "--no-skip-worktree"):
            git("update-index", flag, "-z", "--stdin", stdin="".join(p + "\0" for p in marked),
                env=env)
        git("update-index", "-q", "--refresh", env=env, limit=LONG)
        missed = split(git("diff-files", "--name-only", "-z", "--ignore-submodules=none", env=env))
    changed = {c for new_tree in (head, tree) for c in changes(git(
        "diff-tree", "-r", "-z", "--raw", "--no-renames", "--ignore-submodules=none",
        base or git("mktree"), new_tree))}
    filters = split(git("check-attr", "-z", "--stdin", "filter",
                        stdin="".join(p + "\0" for _, p in changed)))
    return tree, sorted({*nested, *missed, *(p for mode, p in changed if mode == "160000"),
                         *(p for p, f in zip(filters[::3], filters[2::3]) if f == "lfs")})


def warn(paths):
    if paths:
        say("warning: the checkpoint doesn't hold the content of these changed Git LFS files, "
            "submodules, nested repositories or files marked skip-worktree or assume-unchanged:"
            + "".join(f"\n  {json.dumps(p)}" for p in paths))


def save(store, resources, owner, given, branch):
    task, key = resources[0], key_for(resources[0])
    bad = problem(given, GIVEN)
    if bad:
        raise Error(bad)
    if set(given) & set(ADDED):
        raise Error("save sets these metadata fields itself: " + ", ".join(set(given) & set(ADDED)))
    if git("rev-parse", "--is-shallow-repository") == "true":
        raise Error("this clone is shallow. Run git fetch --unshallow first")
    if os.path.exists(git("rev-parse", "--git-path", "MERGE_HEAD")):
        say("a merge is in progress. The checkpoint keeps the files but not the merge's parents")
    check_claims(resources, owner)
    head, tip = git("rev-parse", "HEAD"), claim.branch_tip(f"refs/heads/{branch}")
    try:
        base = git("merge-base", head, tip) if tip else None
    except Error:
        base = None                  # HEAD and the branch share no history
    tree, missing = snapshot(head, base)
    warn(missing)
    ms = time.time_ns() // 1_000_000
    meta = {"format": FORMAT, "task": task, "identity": owner, "time": ms / 1000,
            "branch": branch, "base": base, "head": head, "not_included": missing, **given}
    id = git("-c", "user.name=checkpoints", "-c", "user.email=checkpoints@localhost",
             "commit-tree", tree, "-p", head, stdin=json.dumps(meta, indent=1))
    store.save(key, ms, id, resources, owner)
    try:
        with scratch() as repo:
            usable(store, key, id, repo)
    except (Error, Refused) as e:
        raise Error(f"checkpoint {id} was sent, but reading it back failed: {e}")
    print(id)


def show_all(store, key):
    checkpoints = list(read_all(store, key))
    for id, meta, bad in checkpoints:
        print(f"{id}\tunusable: {bad}" if bad else "\t".join(
            [id, f"{meta['time']:.3f}", meta["identity"], " ".join(meta["status"].split())]))
    if not checkpoints:
        raise Refused("the task has no checkpoints")
    if any(bad for _, _, bad in checkpoints):
        raise Refused("some checkpoints can't be used. " + last_complete(checkpoints))


def overwritten(*trees):
    """Ignored local files that checking out the trees would replace."""
    files = {p for t in trees for p in split(git("ls-tree", "-r", "-z", "--name-only", t))}

    def parents(path):
        return {path[:i] for i, c in enumerate(path) if c == "/"}
    folders = {d for p in files for d in parents(p)}
    ignored = split(git("ls-files", "-z", "--others", "--ignored", "--exclude-standard"))
    return [p for p in ignored if p.rstrip("/") in files | folders or parents(p) & files]


def resume(store, task, owner, id):
    check_claims([task], owner)
    if git("status", "--porcelain", "--untracked-files=all"):
        raise Error("the working tree has changes. Resume in a new clone")
    with scratch() as repo:
        meta = usable(store, key_for(task), id, repo)
        if meta["identity"] == owner:
            raise Refused("this checkpoint was saved under your current claim. Take a new claim")
        # Copy the objects into this clone, without making a ref.
        git("fetch", "-q", "--no-tags", "--no-write-fetch-head", repo, TIP, limit=LONG)
    lost = overwritten(meta["head"], id)
    if lost:
        raise Error("resume would overwrite these ignored files. Move them, or resume in a new "
                    "clone: " + json.dumps(lost))
    taken = git("for-each-ref", "--format=%(refname:short)", "refs/heads/").splitlines()
    name, n = f"checkpoint-{id[:12]}", 1
    while name in taken:
        n += 1
        name = f"checkpoint-{id[:12]}-{n}"
    # Without this, Git LFS stops the checkout when it can't find a file's content.
    env = {"GIT_LFS_SKIP_SMUDGE": "1"} if meta["not_included"] else None
    try:
        git("checkout", "-q", "--no-track", "-b", name, meta["head"], limit=LONG, env=env)
        # The index keeps the snapshot too, so that no file in it can become an ignored file.
        git("read-tree", "-m", "-u", "HEAD", id, limit=LONG, env=env)
    except Error as e:
        raise Error(f"the checkpoint was only partly restored. Resume in a new clone: {e}")
    print(json.dumps(meta, indent=1))
    warn(meta["not_included"])
    say(f"restored on the local branch {name}, with the unfinished changes staged")
    branch, tip = meta["branch"], claim.branch_tip(f"refs/heads/{meta['branch']}")
    if not tip or not meta["base"]:
        say(f"can't compare with {branch}, because it is missing or the checkpoint has no base")
    elif tip == meta["base"]:
        say(f"{branch} is still at the checkpoint's base")
    else:
        say(f"{branch} has moved from {meta['base']} to {tip}. Update to it, and check the "
            "task's dependencies and contracts again")
    say("A checkpoint is not an approval. Run every gate again before you publish")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["save", "list", "show", "verify", "resume", "drop"])
    p.add_argument("task")
    p.add_argument("more", nargs="*", help="save: other claimed resources. Otherwise: an id")
    p.add_argument("--meta", help="save: JSON file, or - for stdin")
    p.add_argument("--branch", default="main", help="save: where publish will push (default main)")
    a = p.parse_args()
    if a.action != "save" and len(a.more) != (a.action in ("show", "verify", "resume")):
        p.error(f"wrong number of arguments for {a.action}")
    if a.action == "save" and not a.meta:
        p.error("save needs --meta")
    owner = os.environ.get("AGENT_ID", "")
    if a.action in ("save", "resume", "drop") and not owner:
        p.error("set AGENT_ID to the claim's identity")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))    # so that temporary files go
    given = None
    if a.meta:
        try:
            with contextlib.nullcontext(sys.stdin) if a.meta == "-" else open(a.meta) as f:
                given = json.load(f)
        except ValueError as e:
            raise Error(f"the metadata is not valid JSON: {e}")
    os.chdir(git("rev-parse", "--show-toplevel"))
    store, key = destination(), key_for(a.task)
    if a.action == "save":
        save(store, list(dict.fromkeys([a.task, *a.more])), owner, given, a.branch)
    elif a.action == "list":
        show_all(store, key)
    elif a.action == "resume":
        resume(store, a.task, owner, a.more[0])
    elif a.action == "drop":
        entries = list(store.find(key).values())
        if not entries:
            raise Refused("the task has no checkpoints")
        store.drop(entries, a.task, owner)
    else:
        with scratch() as repo:
            meta = usable(store, key, a.more[0], repo)
        if a.action == "show":
            print(json.dumps(meta, indent=1))


if __name__ == "__main__":
    try:
        main()
    except Refused as e:
        say(f"refused: {e}")
        sys.exit(1)
    except (Error, OSError) as e:
        say(f"error: {e}")
        sys.exit(2)
