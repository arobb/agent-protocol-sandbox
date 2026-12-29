#!/usr/bin/env bash
# Publishes a target branch and a ledger branch in one atomic push that requires the
# exact ledger commit that the publisher read.
set -u
G="git -c user.name=t -c user.email=t@t"; id=$GITHUB_RUN_ID; t=refs/heads/target-$id; l=refs/heads/ledger-$id
tip() { git ls-remote origin "$1" | cut -f1; }
commit() { $G commit-tree -m "$1" -p "$2" "$(git rev-parse "$2^{tree}")"; }
git push -q origin "HEAD:$t" "HEAD:$l"; base=$(git rev-parse HEAD)
work=$(commit work "$base"); note=$(commit "published $work" "$base")
git push -q --atomic "--force-with-lease=$l:$base" origin "$work:$t" "$note:$l"; echo "authorized publish: exit $?"
work2=$(commit work2 "$work"); note2=$(commit "published $work2" "$note"); rival=$(commit takeover "$note")
printf '#!/bin/sh\nrm "$0"\ngit push -q origin %s:%s\n' "$rival" "$l" > .git/hooks/pre-push; chmod +x .git/hooks/pre-push
git push --atomic "--force-with-lease=$l:$note" origin "$work2:$t" "$note2:$l" 2>&1 | grep reject; rc=${PIPESTATUS[0]}
echo "publish after a takeover: exit $rc"
ok=1; [ "$rc" != 0 ] && [ "$(tip "$t")" = "$work" ] && [ "$(tip "$l")" = "$rival" ] && ok=0
echo "target unchanged and takeover kept: $([ $ok = 0 ] && echo yes || echo no)"
git push -q origin ":$t" ":$l"; exit $ok
