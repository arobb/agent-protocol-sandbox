#!/usr/bin/env bash
set -eu
export CHECKPOINT_TO=remote; T=cp-$GITHUB_RUN_ID; git config user.name t; git config user.email t@t
echo '{"status":"half done","checks":[{"command":"make test","exit_code":1}],"known_failures":["test 3"],"next_action":"fix test 3"}' > /tmp/m.json
A=$(AGENT_ID=a ./claim.py claim "$T"); echo unfinished > new.txt; printf '\nchanged\n' >> README.md
id=$(AGENT_ID=$A ./checkpoint.py save "$T" --meta /tmp/m.json); echo "saved ${id:0:12}"
url=$(git remote get-url origin); header=$(git config --get-regexp '^http.*extraheader' | cut -d' ' -f2- || true)
AGENT_ID=$A ./claim.py release "$T"; B=$(AGENT_ID=b ./claim.py claim "$T")
AGENT_ID=$A ./checkpoint.py save "$T" --meta /tmp/m.json && echo "STALE SAVE ACCEPTED" || echo "stale save refused with $?"
git stash -q -u; ./checkpoint.py verify "$T" "$id" && echo "verified from GitHub"
AGENT_ID=$B ./checkpoint.py resume "$T" "$id" | grep next_action
[ "$(cat new.txt)" = unfinished ]; grep -q '^changed$' README.md; echo "work restored"
AGENT_ID=$B ./checkpoint.py drop "$T"; AGENT_ID=$B ./claim.py release "$T"; echo "refs left: $(git ls-remote origin "refs/checkpoints/*" | wc -l)"
# rerun
# rerun 2
