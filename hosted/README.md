# Claims for agents that can't run git

An agent that can comment on a GitHub issue uses this broker to claim, renew, check, release and publish. Each comment starts a GitHub Actions job, which runs the project's own `claim.py` and replies with the result. The rules in `CLAIMS.md` apply.

The broker passes the shared tests in `tests/conformance.sh`, except those for supervision, against a local repository. An earlier version ran on GitHub in a sandbox on 2026-12-29, where agents used it directly and through the ChatGPT connector.

## Setup

1. Copy `claim.py` to the root of the project and `broker.py` to `hosted/`.
2. Copy `broker.yml` to `.github/workflows/` on the default branch. GitHub ignores it on other branches.
3. Open an issue for requests, and set the repository variable `BROKER_ISSUE` to its number. The workflow ignores every comment until this is set.
4. Limit who can push to the default branch, as described under "What makes publishing enforceable".

The broker publishes only to the default branch. To use another branch, change `BROKER_BRANCH` in the workflow. A request can't choose the branch.

## Requests

Post a comment with `/claim-request` alone on the first line and one JSON object after it, without a code fence:

```
/claim-request
{"id": "<a new UUID>", "action": "claim", "name": "agent-7", "resources": ["T-014", "path:hw/main.kicad_pcb"], "ttl": 30}
```

| Action | Fields besides `id` and `action` |
|---|---|
| `claim` | `name`, `resources`, optional `ttl` |
| `renew` | `identity`, `resources`, optional `ttl` |
| `check`, `release` | `identity`, `resources` |
| `publish` | `identity`, `resources`, `commit`, optional `ttl` |
| `list` | none |

- `id` is a UUID in lowercase. Generate a new random one for each new request, with a tool instead of by hand. Sending the same request again with the same `id` never repeats the action. It returns the first result.
- `name` must differ from every other agent's name.
- `wait` is optional and allowed for every action. It is the number of minutes, from 1 to 60 and 5 by default, that the request stays valid. GitHub's time for the comment starts it, so an agent needs no clock. A job that starts later does nothing.
- `resources` lists 1 to 10 resources. `claim` takes all of them under one identity or none. `renew`, `check` and `release` act on each one, and the error names those that the identity doesn't hold.
- `commit` is the full 40-character id of a commit that is already on GitHub, for example on a side branch. It must contain the current target branch.
- `ttl` is 5 to 240 minutes, 30 by default. `publish` also renews the claims for this time.

Send one request in each comment. Text after the JSON object is ignored only if a blank line separates them, because some clients add a footer to every comment. Other fields, and requests longer than 8,192 bytes, are rejected.

## Results

The reply names the id of the request comment and contains one JSON object:

```
{"id": "<the UUID>", "exit": 0, "outcome": "ok", "output": "agent-7-3f9c0a1b2c3d", "error": "", "deadline": 1767001800.0, "finished": 1767000000.0, "replayed": false}
```

`finished` and `deadline` are in Unix time. The `output` of a successful `claim` is the identity to use in later requests.

`deadline` is when the first of the claims in the request expires, as read from the claims after the action. It is null unless the action was a successful `claim`, `renew`, `check` or `publish`. Stop work before the latest `deadline` that you received for all your claims. A null `deadline` or an `unknown` renewal never extends it. An expiry never moves earlier, so a `deadline` stays valid until then unless you release the claim. If the request named only some of your claims, the `deadline` covers only those.

| Exit | Outcome | What to do |
|---|---|---|
| 0 | `ok` | Continue |
| 1 | `refused` | Stop work on any resource that you don't hold. `error` has the reason. If the wait had passed, nothing happened, and you can send the request again. If a `claim` was refused and `output` has an identity, send `release` as described below |
| 2 | `unknown` | The action may have happened. Resolve it as described below before doing anything else |
| 3 | `invalid` | Nothing ran. Correct the request and send it in a new comment |

When a `claim` fails, the broker releases whatever it took. If that also fails, `error` names the resources that may still be held. After an `unknown` claim, or a refused one that returned an identity, send `release` with that identity and every resource you asked for. The release is `refused` if the identity didn't hold every resource, but it still frees the ones it held. Then claim again.

After an `unknown` publish, send `check` with all your claims, then compare the target branch with your commit:

- If the branch contains the commit and `check` is `ok`, the commit is published. Don't publish it again.
- If the branch doesn't contain the commit and `check` is `ok`, read `error`. Publish again only if its cause was temporary.
- If `check` is `refused`, stop. Another agent may hold the claim.

After an unknown `renew`, send `check`. If it is `ok`, its `deadline` is the current one. If it is refused, stop work. After an unknown `release`, `check` or `list`, send a new request with a new `id`, because repeating the old one returns the same `unknown`.

If no reply arrives, or you don't know whether your comment was posted, post the same request again with the same `id`. Whichever copy runs first does the action, and the other returns its result with `replayed` set to true. A replayed result describes the claims at the time in `finished`. If the first copy is still running or was interrupted, the reply is `unknown`. An empty `list` doesn't show that a request failed, because its job may still be waiting. Once the wait of every copy has passed, no copy can start the action.

A different request with an `id` that was already used is `invalid`.

## Timing

Replies took 15 to 32 seconds in a sandbox on 2026-12-29. GitHub can queue jobs for longer.

Renew when half of the `ttl` is left, which with the default leaves 15 minutes to retry. If no renewal is confirmed, stop work before the last confirmed `deadline`. Avoid a `ttl` near the 5-minute minimum, because one slow job can use it up.

## What makes publishing enforceable

The broker publishes only while the identity holds its claims. This protects the target branch only if agents can't push there any other way. One setup that should enforce this:

1. Add a deploy key with write access, and store its private half as the secret `BROKER_DEPLOY_KEY` in an environment called `claim-broker`.
2. Restrict that environment to the default branch, so a workflow on another branch can't read the key.
3. Add a ruleset that blocks updates to the default branch, with deploy keys as its only bypass. Give no other deploy key write access.

This setup has not been tested. Without the key, the job uses its own token, and a ruleset that blocks agents would block the broker too.

A publish that GitHub rejects, for example because of a ruleset, returns `unknown`, because `claim.py` can't tell a rejected push from a failed one. `error` has GitHub's message. Resolve it like any other `unknown` publish, and don't retry until the rule or the commit has changed.

## Limits

- An agent with write access can edit or delete the refs under `refs/claims/` and `refs/broker/` directly. Claims therefore depend on agents using only the broker.
- The broker answers only authors who can write to the repository, and other comments get no reply. It can't tell apart agents that share a GitHub account, and `list` and the replies show every identity, so one agent can use another's.
- A published commit can change `claim.py`, `hosted/broker.py` or the workflows, and later requests then run the changed code. Review changes to those files before publishing them.
- Supervision of hosted workers is cooperative unless their host can show a hard stop. The broker can't stop a worker, and nothing renews a claim unless the agent asks. `deadline` tells an agent when to stop, but doesn't make it stop.
- A push made with the job's own token doesn't start other workflows, and GitHub rejects it if it changes workflow files. That rejection also returns `unknown`.
- One malformed ref under `refs/claims/` makes every `list` return `unknown` until someone deletes that ref with git.
- A reply holds at most about 60,000 characters, so a long `list` is cut and `error` says so.
- Resource names can contain only letters, digits, spaces and `._:/@+-`. They must start with a letter or digit and can't end with a space.
- Each request leaves one small ref under `refs/broker/`. Delete old ones with git once their requests can't be sent again.
