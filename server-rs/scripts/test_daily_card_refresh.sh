#!/bin/bash
# Tests for daily-card-refresh.sh without network or real services: stub executables stand in for
# card-images, refresh-index.sh, the embed python and systemctl, systemd-run, curl, sensors, docker
# and sleep; every stub appends its name to a call log. Each case gets a fresh sandbox and cleans up
# after itself, also on failure.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
tmp=${TMPDIR:-$HOME/scratch/tmp}
mkdir -p "$tmp"
work=$(mktemp -d "$tmp/test-daily-card-refresh.XXXXXX")
trap 'rm -rf -- "$work"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
note_ok() { echo "ok - $*"; }

new_sandbox() {
  local name=$1 dir
  dir=$work/$name
  mkdir -p "$dir/scripts" "$dir/tools" "$dir/bin" "$dir/home" "$dir/state" \
    "$dir/index-root" "$dir/base" "$dir/catalogs" "$dir/catalogs-root" "$dir/objects" "$dir/daily"
  cp "$here/daily-card-refresh.sh" "$here/card-refresh-common.sh" "$here/app_embed.py" "$dir/scripts/"
  printf '{"id":"1","image":"stub.jpg"}\n' > "$dir/base/metadata.jsonl"
  echo '{"catalogs":[{"id":"pokemon_western"}]}' > "$dir/catalogs/index.json"
  cat > "$dir/scripts/refresh-index.sh" <<'EOF'
#!/bin/bash
echo refresh-index >> "$CALL_LOG"
new=$2
work=$3
mkdir -p "$new" "$work/index/plan"
: > "$work/index/plan/cardmeta.jsonl"
printf '{"id":"1","image":"stub-a.jpg"}\n{"id":"2","image":"none"}\n' > "$new/metadata.jsonl"
EOF
  cat > "$dir/scripts/card-images" <<'EOF'
#!/bin/bash
sub=${1:-}
echo "card-images $sub" >> "$CALL_LOG"
printf '%s\n' "$*" >> "$CI_ARGS"
# The lock tests hold the first heavy child: it says it is blocked, then waits to be released.
if [[ -n ${READY_FIFO:-} && $sub == audit && ! -e ${READY_FIFO}.released ]]; then
  touch "${READY_FIFO}.released"
  printf 'blocked\n' > "$READY_FIFO"
  timeout "${HOLD_SECONDS:-30}" cat "$HOLD_FIFO" > /dev/null
fi
out=''
while [[ $# -gt 0 ]]; do
  case $1 in
    --out) out=$2; shift 2 ;;
    *) shift ;;
  esac
done
case $sub in
  audit)
    : > "$out"
    echo '{"examined":1,"carried_over":0,"games":[{"placeholders":[]}]}' > "$out.report.json"
    ;;
  recover)
    mkdir -p "$out"
    echo '{"games":{}}' > "$out/report.json"
    ;;
  catalog-mark)
    mkdir -p "$out"
    jq '.catalogs += [{"id":"stub-revision"}]' "$CATALOGS/index.json" > "$out/index.json"
    # A revision's file can arrive as a hard link of the previous one: writing it in place would
    # change the published revision too. LINK_EMBEDDED_AT plants exactly that link.
    [[ -z ${LINK_EMBEDDED_AT:-} ]] || ln "$LINK_EMBEDDED_AT" "$out/embedded-at.json"
    exit "${MARK_EXIT:-0}"
    ;;
  *)
    echo "card-images stub: unhandled subcommand $sub" >&2
    exit 1
    ;;
esac
EOF
  cat > "$dir/tools/python" <<'EOF'
#!/bin/bash
echo app_embed >> "$CALL_LOG"
printf '%s\n' "$*" >> "$PY_ARGS"
report='' out=''
while [[ $# -gt 0 ]]; do
  case $1 in
    --report) report=$2; shift 2 ;;
    --out) out=$2; shift 2 ;;
    *) shift ;;
  esac
done
[[ -z $out ]] || : > "$out"
verdicts=${EMBED_VERDICTS:-'{"pokemon_western":"pass","pokemon_japanese":"pass","pokemon_chinese":"pass"}'}
[[ -z $report ]] || jq -cn --argjson v "$verdicts" '{catalogs: ($v | map_values({verdict:.}))}' > "$report"
exit "${EMBED_EXIT:-0}"
EOF
  cat > "$dir/bin/systemd-run" <<'EOF'
#!/bin/bash
echo systemd-run >> "$CALL_LOG"
# The lock tests read this: the pid the work runs under and the pid of the driver that started it.
[[ -z ${SCOPE_LOG:-} ]] || printf '%s %s\n' $$ "$PPID" >> "$SCOPE_LOG"
while [[ $# -gt 0 ]]; do
  case $1 in
    --user|--scope|-q) shift ;;
    -p) shift 2 ;;
    -*) shift ;;
    *) break ;;
  esac
done
[[ $# -gt 0 ]] || { echo 'systemd-run stub: no command' >&2; exit 1; }
exec "$@"
EOF
  cat > "$dir/bin/systemctl" <<'EOF'
#!/bin/bash
echo "systemctl $*" >> "$CALL_LOG"
EOF
  cat > "$dir/bin/curl" <<'EOF'
#!/bin/bash
echo curl >> "$CALL_LOG"
url=${!#}
case $url in
  */health*)
    if [[ ${HEALTH_MODE:-ok} == mismatch ]]; then
      echo '{"index":"never-matches","n":0}'
    else
      conf=$HOME/.config/systemd/user/nezopt-cardscan-rs.service.d/60-index.conf
      index=$(sed -n 's/^Environment=CDN_MILO=//p' "$conf")
      n=$(( $(wc -l < "$index/metadata.jsonl") ))
      jq -cn --arg index "$(basename "$index")" --argjson n "$n" '{index:$index,n:$n}'
    fi
    ;;
  */identify*)
    # IDENTIFY_CT_ID lets a case answer with a card that is not the one the run planted.
    echo "{\"hits\":[{\"ct_id\":${IDENTIFY_CT_ID:-370861}}]}"
    ;;
  *)
    echo '{}'
    ;;
esac
EOF
  cat > "$dir/bin/sensors" <<'EOF'
#!/bin/bash
echo sensors >> "$CALL_LOG"
EOF
  cat > "$dir/bin/docker" <<'EOF'
#!/bin/bash
echo docker >> "$CALL_LOG"
EOF
  cat > "$dir/bin/sleep" <<'EOF'
#!/bin/bash
echo sleep >> "$CALL_LOG"
EOF
  chmod +x "$dir/scripts/refresh-index.sh" "$dir/scripts/card-images" "$dir/tools/python" \
    "$dir/bin/systemd-run" "$dir/bin/systemctl" "$dir/bin/curl" "$dir/bin/sensors" "$dir/bin/docker" \
    "$dir/bin/sleep"
  printf '%s\n' "$dir"
}

run_daily() {
  local dir=$1
  shift
  # DAILY_OUT names where the run's output goes; the lock tests give a second run one of its own.
  ( cd "$dir" && env \
    HOME="$dir/home" \
    PATH="$dir/bin:$PATH" \
    CARD_STATE="$dir/state" \
    INDEX_ROOT="$dir/index-root" \
    BASE_INDEX="$dir/base" \
    CATALOGS_ROOT="$dir/catalogs-root" \
    CATALOGS="$dir/catalogs" \
    OBJECTS="$dir/objects" \
    DAILY="$dir/daily" \
    EMBED_PYTHON="$dir/tools/python" \
    CALL_LOG="$dir/calls.log" \
    PY_ARGS="$dir/py-args.log" \
    CI_ARGS="$dir/ci-args.log" \
    "$@" \
    bash "$dir/scripts/daily-card-refresh.sh" ) > "${DAILY_OUT:-$dir/daily.out}" 2>&1
}

call_line() {
  local pattern=$1 log=$2
  { grep -n "$pattern" "$log" || true; } | head -n1 | cut -d: -f1
}

summary_path() {
  local dir=$1 found
  mapfile -t found < <(find "$dir/state/runs" -name summary.json | sort)
  [[ ${#found[@]} == 1 ]] || fail "expected one summary.json, found ${#found[@]}"
  printf '%s\n' "${found[0]}"
}

# Four nightly revisions of a catalogs root. The run stages a revision of its own, so a cleanup meets five:
# `current` on the oldest, the live one and the newest three stay and the one in between goes.
seed_catalogs() {
  local dir=$1 root=$2 i
  for i in 1 2 3 4; do
    mkdir -p "$root/2026010$i-auto-cards"
    echo "revision $i" > "$root/2026010$i-auto-cards/marker"
  done
}

# a. all succeed: the log shows app_embed, then catalog-mark, then the service restart; exit 0;
# summary has embed.status 0.
dir=$(new_sandbox case-a)
status=0
run_daily "$dir" || status=$?
[[ $status == 0 ]] || fail "case a: exit status $status, wanted 0"
a_line=$(call_line '^app_embed$' "$dir/calls.log")
m_line=$(call_line '^card-images catalog-mark$' "$dir/calls.log")
r_line=$(call_line '^systemctl --user restart' "$dir/calls.log")
[[ -n $a_line && -n $m_line && -n $r_line ]] || fail "case a: app_embed, catalog-mark or restart missing from the call log"
(( a_line < m_line && m_line < r_line )) || fail "case a: wrong order: app_embed@$a_line catalog-mark@$m_line restart@$r_line"
[[ -f $dir/home/.config/systemd/user/nezopt-cardscan-rs.service.d/60-index.conf ]] || fail "case a: no drop-in written"
summary=$(summary_path "$dir")
[[ $(jq -r .embed.status "$summary") == 0 ]] || fail "case a: embed.status is not 0"
mapfile -t tracked < "$dir/state/indexes.txt"
[[ ${#tracked[@]} == 1 && ${tracked[0]} == "$dir/index-root"/cdn_milo_* ]] || fail "case a: new index not recorded once"
note_ok "case a: embed then mark then swap, exit 0, embed.status 0"

# b. app_embed exits 1: no restart, no drop-in written, exit status 1, the new index is in indexes.txt.
dir=$(new_sandbox case-b)
status=0
run_daily "$dir" EMBED_EXIT=1 || status=$?
[[ $status == 1 ]] || fail "case b: exit status $status, wanted 1"
if grep -q '^systemctl --user restart' "$dir/calls.log"; then fail "case b: service restarted"; fi
if [[ -e $dir/home/.config/systemd/user/nezopt-cardscan-rs.service.d/60-index.conf ]]; then fail "case b: drop-in written"; fi
mapfile -t tracked < "$dir/state/indexes.txt"
[[ ${#tracked[@]} == 1 && -d ${tracked[0]} ]] || fail "case b: new index not recorded in indexes.txt"
note_ok "case b: app_embed exit 1 stops before the swap, index recorded"

# c. app_embed exits 4: restart happens, nothing published even with AUTOPUBLISH on, exit status 4,
# verdicts in the summary.
dir=$(new_sandbox case-c)
status=0
run_daily "$dir" EMBED_EXIT=4 \
  'EMBED_VERDICTS={"pokemon_western":"fail","pokemon_japanese":"pass","pokemon_chinese":"pass"}' \
  CARDRAILS_CATALOG_AUTOPUBLISH=1 || status=$?
[[ $status == 4 ]] || fail "case c: exit status $status, wanted 4"
grep -q '^card-images catalog-mark$' "$dir/calls.log" || fail "case c: catalog-mark did not run"
grep -q '^systemctl --user restart' "$dir/calls.log" || fail "case c: the swap did not happen"
if [[ -e $dir/catalogs-root/current ]]; then fail "case c: published despite exit 4"; fi
summary=$(summary_path "$dir")
[[ $(jq -r .embed.status "$summary") == 4 ]] || fail "case c: embed.status is not 4"
[[ $(jq -r .embed.verdicts.pokemon_western "$summary") == fail ]] || fail "case c: verdict missing from the summary"
[[ $(jq -r .catalog.published "$summary") == false ]] || fail "case c: published flag is true"
note_ok "case c: exit 4 swaps but never publishes, verdicts in the summary"

# d. catalog-mark fails: no restart.
dir=$(new_sandbox case-d)
status=0
run_daily "$dir" MARK_EXIT=3 || status=$?
[[ $status != 0 ]] || fail "case d: expected a failure"
if grep -q '^systemctl --user restart' "$dir/calls.log"; then fail "case d: service restarted"; fi
if [[ -e $dir/home/.config/systemd/user/nezopt-cardscan-rs.service.d/60-index.conf ]]; then fail "case d: drop-in written"; fi
note_ok "case d: catalog-mark failure stops before the swap"

# e. the health check never matches: previous drop-ins restored, exit status non-zero, nothing
# published; the retry sleep is short through the stubbed sleep.
dir=$(new_sandbox case-e)
dropins=$dir/home/.config/systemd/user/nezopt-cardscan-rs.service.d
mkdir -p "$dropins"
printf '# Previous CDN_MILO=%s/old\n[Service]\nEnvironment=CDN_MILO=%s/old\n' "$dir/index-root" "$dir/index-root" \
  > "$dropins/60-index.conf"
echo 'previous extra' > "$dropins/60-index-prev.conf"
status=0
run_daily "$dir" HEALTH_MODE=mismatch CARDRAILS_CATALOG_AUTOPUBLISH=1 || status=$?
[[ $status != 0 ]] || fail "case e: expected a failure"
wanted="# Previous CDN_MILO=$dir/index-root/old
[Service]
Environment=CDN_MILO=$dir/index-root/old"
[[ $(cat "$dropins/60-index.conf") == "$wanted" ]] || fail "case e: previous drop-ins not restored"
[[ -e $dropins/60-index-prev.conf ]] || fail "case e: extra previous drop-in not restored"
grep -q '^sleep$' "$dir/calls.log" || fail "case e: the retry sleep was not stubbed"
if [[ -e $dir/catalogs-root/current ]]; then fail "case e: published"; fi
note_ok "case e: failed health restores previous drop-ins, nothing published"

# f. CARD_REFRESH_CATALOGS unset, a list, and all: the arguments both tools receive.
dir=$(new_sandbox case-f-unset)
status=0
run_daily "$dir" || status=$?
[[ $status == 0 ]] || fail "case f unset: exit status $status, wanted 0"
if grep -q -- '--targets' "$dir/py-args.log"; then fail "case f unset: app_embed got --targets"; fi
grep '^catalog-mark' "$dir/ci-args.log" \
  | grep -q -- '--only pokemon_western,pokemon_japanese,pokemon_chinese' \
  || fail "case f unset: catalog-mark --only is not today's three"
note_ok "case f unset: no --targets, today's three --only"

dir=$(new_sandbox case-f-list)
status=0
run_daily "$dir" CARD_REFRESH_CATALOGS=alpha,beta || status=$?
[[ $status == 0 ]] || fail "case f list: exit status $status, wanted 0"
grep -q -- '--targets alpha,beta' "$dir/py-args.log" || fail "case f list: app_embed --targets is not the list"
grep '^catalog-mark' "$dir/ci-args.log" | grep -q -- '--only alpha,beta' \
  || fail "case f list: catalog-mark --only is not the list"
note_ok "case f list: the list goes to both tools"

dir=$(new_sandbox case-f-all)
status=0
run_daily "$dir" CARD_REFRESH_CATALOGS=all || status=$?
[[ $status == 0 ]] || fail "case f all: exit status $status, wanted 0"
grep -q -- '--targets all' "$dir/py-args.log" || fail "case f all: app_embed did not get --targets all"
if grep '^catalog-mark' "$dir/ci-args.log" | grep -q -- '--only'; then
  fail "case f all: catalog-mark got --only"
fi
note_ok "case f all: --targets all, no --only"

# g. publish on, all good: current points to the new revision.
dir=$(new_sandbox case-g)
status=0
run_daily "$dir" CARDRAILS_CATALOG_AUTOPUBLISH=1 || status=$?
[[ $status == 0 ]] || fail "case g: exit status $status, wanted 0"
summary=$(summary_path "$dir")
staged=$(jq -r .catalog.staged "$summary")
[[ $staged == "$dir"/catalogs-root/*-auto-cards ]] || fail "case g: staged revision outside the catalogs root: $staged"
[[ -L $dir/catalogs-root/current ]] || fail "case g: current is not a symlink"
[[ $(readlink -f "$dir/catalogs-root/current") == "$staged" ]] || fail "case g: current does not point at the staged revision"
[[ $(jq -r .catalog.published "$summary") == true ]] || fail "case g: published flag is false"
note_ok "case g: publish on, current points at the new revision"

# h. DRY_RUN=1 still changes no objects, no drop-ins, no worker and no live catalog.
dir=$(new_sandbox case-h-dry)
status=0
run_daily "$dir" DRY_RUN=1 || status=$?
[[ $status == 0 ]] || fail "case h: exit status $status, wanted 0"
if grep -q '^systemctl' "$dir/calls.log"; then fail "case h: systemctl called in a dry run"; fi
if [[ -e $dir/state/indexes.txt ]]; then fail "case h: indexes.txt written in a dry run"; fi
if [[ -e $dir/catalogs-root/current ]]; then fail "case h: published in a dry run"; fi
ls "$dir"/state/dry/*-auto-cards/index.json > /dev/null 2>&1 || fail "case h: dry catalog not staged"
summary=$(summary_path "$dir")
[[ $(jq -r .embed.status "$summary") == 0 ]] || fail "case h: embed.status is not 0"
note_ok "case h: dry run changes no objects, drop-ins, worker or live catalog"

# i. publish on, but a catalog was never checked: nothing published, the catalog is named, and the swap
# still happened. `insufficient` stays a legal verdict for a small new catalog and the exit stays 0.
dir=$(new_sandbox case-i-held-back)
status=0
run_daily "$dir" CARDRAILS_CATALOG_AUTOPUBLISH=1 \
  'EMBED_VERDICTS={"pokemon_western":"pass","pokemon_japanese":"insufficient","pokemon_chinese":"pass"}' || status=$?
[[ $status == 0 ]] || fail "case i: exit status $status, wanted 0"
grep -q '^systemctl --user restart' "$dir/calls.log" || fail "case i: the swap did not happen"
if [[ -e $dir/catalogs-root/current ]]; then fail "case i: published despite an unchecked catalog"; fi
summary=$(summary_path "$dir")
[[ $(jq -r .catalog.published "$summary") == false ]] || fail "case i: the published flag is true"
[[ $(jq -c .catalog.heldBackBy "$summary") == '["pokemon_japanese"]' ]] || fail "case i: heldBackBy is wrong"
grep -q 'catalog publish held back by: pokemon_japanese' "$dir/daily.out" \
  || fail "case i: the held-back catalog is not named"
note_ok "case i: an unchecked catalog holds the publish back, the swap still happens, exit 0"

# j. a pinned catalog is nothing to do, so it does not hold a revision back: it is published and
# heldBackBy is empty.
dir=$(new_sandbox case-j-pinned)
status=0
run_daily "$dir" CARDRAILS_CATALOG_AUTOPUBLISH=1 \
  'EMBED_VERDICTS={"pokemon_western":"pinned","pokemon_japanese":"pass","pokemon_chinese":"pass"}' || status=$?
[[ $status == 0 ]] || fail "case j: exit status $status, wanted 0"
summary=$(summary_path "$dir")
[[ $(jq -r .catalog.published "$summary") == true ]] || fail "case j: a pinned catalog held the publish back"
[[ $(jq -c .catalog.heldBackBy "$summary") == '[]' ]] || fail "case j: heldBackBy is not empty"
[[ $(readlink -f "$dir/catalogs-root/current") == "$(jq -r .catalog.staged "$summary")" ]] \
  || fail "case j: current does not point at the staged revision"
note_ok "case j: pinned does not hold the publish back, heldBackBy empty"

# k. a catalogs root behind a symlink: the live revision and the newest three stay, the one in between goes.
dir=$(new_sandbox case-k-symlink-root)
seed_catalogs "$dir" "$dir/catalogs-root"
ln -s "$dir/catalogs-root/20260101-auto-cards" "$dir/catalogs-root/current"
ln -s "$dir/catalogs-root" "$dir/catalogs-root-link"
status=0
run_daily "$dir" CATALOGS_ROOT="$dir/catalogs-root-link" || status=$?
[[ $status == 0 ]] || fail "case k: exit status $status, wanted 0"
[[ -f $dir/catalogs-root/20260101-auto-cards/marker ]] || fail "case k: the live revision was deleted"
[[ ! -e $dir/catalogs-root/20260102-auto-cards ]] || fail "case k: the revision that should go is still there"
for i in 3 4; do
  [[ -f $dir/catalogs-root/2026010$i-auto-cards/marker ]] || fail "case k: a newest revision was deleted"
done
[[ $(find -H "$dir/catalogs-root" -mindepth 1 -maxdepth 1 -type d -name '*-auto-cards*' | wc -l) == 4 ]] \
  || fail "case k: the run left an unexpected number of revisions"
note_ok "case k: a symlinked root keeps the live revision and the newest three"

# l. a catalogs root with a doubled slash: the same revision spelled two ways, and the live one still stays.
dir=$(new_sandbox case-l-doubled-slash)
seed_catalogs "$dir" "$dir/catalogs-root"
ln -s "$dir/catalogs-root/20260101-auto-cards" "$dir/catalogs-root/current"
status=0
run_daily "$dir" CATALOGS_ROOT="$dir/catalogs-root//" || status=$?
[[ $status == 0 ]] || fail "case l: exit status $status, wanted 0"
[[ -f $dir/catalogs-root/20260101-auto-cards/marker ]] || fail "case l: the live revision was deleted"
[[ ! -e $dir/catalogs-root/20260102-auto-cards ]] || fail "case l: the revision that should go is still there"
for i in 3 4; do
  [[ -f $dir/catalogs-root/2026010$i-auto-cards/marker ]] || fail "case l: a newest revision was deleted"
done
[[ $(find -H "$dir/catalogs-root" -mindepth 1 -maxdepth 1 -type d -name '*-auto-cards*' | wc -l) == 4 ]] \
  || fail "case l: the run left an unexpected number of revisions"
note_ok "case l: a doubled slash keeps the live revision and the newest three"

# m. a `current` that resolves to no directory: nothing is deleted and one line says so.
dir=$(new_sandbox case-m-dangling-current)
seed_catalogs "$dir" "$dir/catalogs-root"
ln -s "$dir/catalogs-root/gone" "$dir/catalogs-root/current"
status=0
run_daily "$dir" || status=$?
[[ $status == 0 ]] || fail "case m: exit status $status, wanted 0"
for i in 1 2 3 4; do
  [[ -f $dir/catalogs-root/2026010$i-auto-cards/marker ]] || fail "case m: a revision went behind a dangling current"
done
[[ $(find -H "$dir/catalogs-root" -mindepth 1 -maxdepth 1 -type d -name '*-auto-cards*' | wc -l) == 5 ]] \
  || fail "case m: a revision went behind a dangling current"
skips=$(grep -c 'catalog cleanup skipped' "$dir/daily.out" || true)
[[ $skips == 1 ]] || fail "case m: the skip is named $skips times, wanted once"
note_ok "case m: a dangling current deletes nothing and says so"

# n. the children close the lock descriptor: a heavy child holds no lock of its own, and a driver killed hard
# leaves the lock free for the run after it.
dir=$(new_sandbox case-n-orphan-lock)
mkfifo "$dir/ready" "$dir/hold"
run_daily "$dir" READY_FIFO="$dir/ready" HOLD_FIFO="$dir/hold" SCOPE_LOG="$dir/scopes.log" &
job=$!
first=$(timeout 60 cat "$dir/ready") || fail "case n: the heavy child never blocked"
[[ $first == blocked ]] || fail "case n: the heavy child signalled $first"
read -r heavy_pid driver_pid < "$dir/scopes.log" || fail "case n: the heavy child recorded no pids"
kill -0 "$driver_pid" || fail "case n: the driver was gone while the child was blocked"
ls -l "/proc/$driver_pid/fd" | grep -qF "$dir/state/lock" || fail "case n: the driver holds no lock at all"
if ls -l "/proc/$heavy_pid/fd" | grep -qF "$dir/state/lock"; then
  fail "case n: the heavy child holds the lock descriptor"
fi
# The 'Killed' line bash prints after this is the test's own SIGKILL of the driver.
kill -9 "$driver_pid"
wait "$job" 2>/dev/null || true
if ( exec 9>"$dir/state/lock"; flock -n 9 ); then
  :
else
  fail "case n: an orphan still holds the lock after the driver was killed"
fi
printf 'go\n' > "$dir/hold"
note_ok "case n: a heavy child holds no lock, and a killed driver leaves it free"

# o. a second run while the first is alive: it ends with 'card refresh already running' and changes nothing.
dir=$(new_sandbox case-o-second-run)
mkfifo "$dir/ready" "$dir/hold"
run_daily "$dir" READY_FIFO="$dir/ready" HOLD_FIFO="$dir/hold" SCOPE_LOG="$dir/scopes.log" &
job=$!
first=$(timeout 60 cat "$dir/ready") || fail "case o: the first run never blocked"
[[ $first == blocked ]] || fail "case o: the first run signalled $first"
DAILY_OUT="$dir/second.out"
status=0
run_daily "$dir" || status=$?
DAILY_OUT=
[[ $status == 1 ]] || fail "case o: the second run exited $status, wanted 1"
grep -q 'card refresh already running' "$dir/second.out" || fail "case o: the second run said why"
[[ $(find "$dir/state/runs" -mindepth 1 -maxdepth 1 | wc -l) == 1 ]] || fail "case o: the second run made a run folder"
if grep -q '^systemctl --user restart' "$dir/calls.log"; then fail "case o: the second run restarted the service"; fi
[[ -z $(ls -A "$dir/catalogs-root") ]] || fail "case o: the second run touched the catalogs root"
[[ ! -e $dir/state/indexes.txt ]] || fail "case o: the second run recorded an index"
printf 'go\n' > "$dir/hold"
wait "$job" || true
note_ok "case o: a second run while the first is alive changes nothing"

# p. run folders are kept for a month: an old one goes, a five-day-old one, one of another name and a link stay.
dir=$(new_sandbox case-p-run-retention)
runs=$dir/state/runs
recent=$(date -u -d '5 days ago' +%Y-%m-%dT%H%M%SZ)
mkdir -p "$runs/2000-01-01T000000Z" "$runs/another-name" "$runs/2000-01-01T00:00:00Z" "$runs/$recent" "$runs/target"
ln -s "$runs/target" "$runs/2001-01-01T000000Z"
touch -d '40 days ago' "$runs/2000-01-01T000000Z" "$runs/another-name" "$runs/2000-01-01T00:00:00Z" "$runs/target"
status=0
run_daily "$dir" || status=$?
[[ $status == 0 ]] || fail "case p: exit status $status, wanted 0"
[[ ! -e $runs/2000-01-01T000000Z ]] || fail "case p: a run folder older than the retention was kept"
[[ -d $runs/$recent ]] || fail "case p: a five-day-old run folder was removed"
[[ -d $runs/another-name ]] || fail "case p: a run folder of another name was removed"
[[ -d $runs/2000-01-01T00:00:00Z ]] || fail "case p: a folder outside the stamp format was removed"
[[ -L $runs/2001-01-01T000000Z && -d $runs/target ]] || fail "case p: a run folder was reached through a link"
[[ -d $(dirname "$(summary_path "$dir")") ]] || fail "case p: the current run folder was removed"
note_ok "case p: only a run folder older than the retention and in the stamp format goes"

# q. the retention is one variable: a shorter one takes the five-day-old folder with it.
dir=$(new_sandbox case-q-run-keep-days)
runs=$dir/state/runs
recent=$(date -u -d '5 days ago' +%Y-%m-%dT%H%M%SZ)
mkdir -p "$runs/$recent"
touch -d '5 days ago' "$runs/$recent"
status=0
run_daily "$dir" RUN_KEEP_DAYS=2 || status=$?
[[ $status == 0 ]] || fail "case q: exit status $status, wanted 0"
[[ ! -e $runs/$recent ]] || fail "case q: RUN_KEEP_DAYS=2 kept a five-day-old run folder"
note_ok "case q: RUN_KEEP_DAYS sets how long a run folder is kept"

# r. embedded-at.json is written through a temporary file: catalog-mark may hand the new revision a
# hard link of the previous one, and writing that in place would rewrite the published revision too.
dir=$(new_sandbox case-r-embedded-at)
prev=$dir/catalogs-root/20251231-auto-cards
mkdir -p "$prev"
printf '{"runStart":"2025-12-31T00:00:00Z"}\n' > "$prev/embedded-at.json"
status=0
run_daily "$dir" LINK_EMBEDDED_AT="$prev/embedded-at.json" || status=$?
[[ $status == 0 ]] || fail "case r: exit status $status, wanted 0"
mapfile -t revs < <(find "$dir/catalogs-root" -mindepth 1 -maxdepth 1 -type d ! -name '20251231-auto-cards' | sort)
[[ ${#revs[@]} == 1 ]] || fail "case r: expected the one new revision, found ${#revs[@]}"
new_at=${revs[0]}/embedded-at.json
[[ -f $new_at ]] || fail "case r: the new revision holds no embedded-at.json"
[[ $(jq -r .runStart "$prev/embedded-at.json") == 2025-12-31T00:00:00Z ]] \
  || fail "case r: writing the new revision changed the previous one"
[[ $(jq -r .runStart "$new_at") != 2025-12-31T00:00:00Z ]] \
  || fail "case r: the new revision kept the previous run's stamp"
[[ ! $prev/embedded-at.json -ef $new_at ]] || fail "case r: both revisions share one file"
note_ok "case r: embedded-at.json goes through a temporary file"

# s. the worker answers with a card that is not the one the run planted: the previous drop-ins come
# back and the run exits 1.
dir=$(new_sandbox case-s-identify)
dropins=$dir/home/.config/systemd/user/nezopt-cardscan-rs.service.d
mkdir -p "$dropins"
printf '# Previous CDN_MILO=%s/old\n[Service]\nEnvironment=CDN_MILO=%s/old\n' "$dir/index-root" "$dir/index-root" \
  > "$dropins/60-index.conf"
echo 'previous extra' > "$dropins/60-index-prev.conf"
status=0
run_daily "$dir" IDENTIFY_CT_ID=999999 || status=$?
[[ $status == 1 ]] || fail "case s: exit status $status, wanted 1"
grep -q '^swap failed; restoring previous drop-ins$' "$dir/daily.out" || fail "case s: no rollback reported"
wanted="# Previous CDN_MILO=$dir/index-root/old
[Service]
Environment=CDN_MILO=$dir/index-root/old"
[[ $(cat "$dropins/60-index.conf") == "$wanted" ]] || fail "case s: previous drop-ins not restored"
[[ -e $dropins/60-index-prev.conf ]] || fail "case s: extra previous drop-in not restored"
if [[ -e $dir/catalogs-root/current ]]; then fail "case s: published"; fi
note_ok "case s: a wrong identify answer rolls the swap back"

# t. index retention: the live index and the new one are never removed, however early they sit in the
# tracked list; only the tracked ones past the newest five go.
dir=$(new_sandbox case-t-index-retention)
date_id=$(date -u +%Y%m%d)
live=$dir/index-root/cdn_milo_live
mkdir -p "$live" "$dir/index-root/cdn_milo_old1" "$dir/index-root/cdn_milo_old2" \
  "$dir/index-root/cdn_milo_keep1" "$dir/index-root/cdn_milo_keep2" "$dir/index-root/cdn_milo_keep3"
printf '{"id":"1","image":"stub.jpg"}\n' > "$live/metadata.jsonl"
printf '%s\n' "$dir/index-root/cdn_milo_$date_id" "$live" "$dir/index-root/cdn_milo_old1" \
  "$dir/index-root/cdn_milo_old2" "$dir/index-root/cdn_milo_keep1" "$dir/index-root/cdn_milo_keep2" \
  "$dir/index-root/cdn_milo_keep3" > "$dir/state/indexes.txt"
status=0
run_daily "$dir" BASE_INDEX="$live" || status=$?
[[ $status == 0 ]] || fail "case t: exit status $status, wanted 0"
[[ -f $dir/index-root/cdn_milo_$date_id/metadata.jsonl ]] || fail "case t: the new index was removed"
[[ -f $live/metadata.jsonl ]] || fail "case t: the live index was removed"
[[ ! -e $dir/index-root/cdn_milo_old1 ]] || fail "case t: a tracked index past the newest five was kept"
for keep in old2 keep1 keep2 keep3; do
  [[ -d $dir/index-root/cdn_milo_$keep ]] || fail "case t: cdn_milo_$keep was removed"
done
mapfile -t kept < "$dir/state/indexes.txt"
[[ ${#kept[@]} == 7 ]] || fail "case t: indexes.txt is not the kept list"
kept_list=$(printf '%s\n' "${kept[@]}")
grep -qxF "$live" <<< "$kept_list" || fail "case t: the live index left the tracked list"
grep -qxF "$dir/index-root/cdn_milo_$date_id" <<< "$kept_list" \
  || fail "case t: the new index left the tracked list"
if grep -qxF "$dir/index-root/cdn_milo_old1" <<< "$kept_list"; then fail "case t: a removed index is still tracked"; fi
note_ok "case t: index retention never takes the live or the new index"

echo "all cases passed"