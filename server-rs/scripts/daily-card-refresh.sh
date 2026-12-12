#!/bin/bash
# Entry point for pokoin-all-cardtrader-daily. DRY_RUN never changes objects or the worker.
set -euo pipefail
# shellcheck source=card-refresh-common.sh
source "$(dirname "$0")/card-refresh-common.sh"
refresh_paths
state=${CARD_STATE:-/home/nez/data/card-images}
dry=${DRY_RUN:-0}
run_keep_days=${RUN_KEEP_DAYS:-30}
date_id=$(date -u +%Y%m%d)
stamp=$(date -u +%Y-%m-%dT%H%M%SZ)
run_start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
catalogs_root=${CATALOGS_ROOT:-/home/nez/data/cardrails-catalogs}
mkdir -p "$state"
exec 9> "$state/lock"
flock -n 9 || { echo 'card refresh already running' >&2; exit 1; }
run=$state/runs/$stamp
mkdir -p "$run"
# Every child closes the lock descriptor (9>&-): an orphan that kept it would hold the lock and block the run after.
exec > >(tee -a "$run/run.log" 9>&-) 2>&1
unique_path() {
  local candidate=$1 suffix=2
  while [[ -e $candidate || -L $candidate ]]; do candidate=$1-$suffix; ((suffix+=1)); done
  printf '%s\n' "$candidate"
}
previous=()
if [[ -f $state/audit.jsonl ]]; then
  cp -p "$state/audit.jsonl" "$state/audit.prev.jsonl"
  previous=(--previous "$state/audit.prev.jsonl")
fi
heavy "$bin/card-images" audit --objects "$objects" --out "$run/audit.before.jsonl" --threads 4 "${previous[@]}"
expansions "$run/expansions.tsv"
apply=()
[[ $dry == 0 ]] && apply=(--apply --backup "/home/nez/data/pokoin-leftovers/backup-placeholders-$stamp")
recover_images "$run/audit.before.jsonl" "$run" "${apply[@]}"
heavy "$bin/card-images" audit --objects "$objects" --previous "$run/audit.before.jsonl" --out "$run/audit.jsonl" --threads 4
cp -p "$run/audit.jsonl" "$state/audit.next.jsonl"
mv "$state/audit.next.jsonl" "$state/audit.jsonl"
# Resolve live index from the service, or read-only health in dry mode (no systemctl).
index_root=${INDEX_ROOT:-/home/nez/Projects/Startup/Pokoin/PokoinTest/index}
base=${BASE_INDEX:-}
if [[ -z $base ]]; then
  if [[ $dry == 1 ]]; then
    live_name=$(curl -fsS --max-time 10 http://127.0.0.1:8098/health 9>&- | jq -er .index)
    [[ $live_name != */* ]] || { echo 'invalid health index basename' >&2; exit 1; }
    base=$index_root/$live_name
  else
    environment=$(systemctl --user show nezopt-cardscan-rs -p Environment --value)
    base=$(printf '%s\n' "$environment" | tr ' ' '\n' | sed -n 's/^CDN_MILO=//p')
  fi
fi
[[ -d $base && -n $base ]] || { echo "missing live index: $base" >&2; exit 1; }
if [[ $dry == 1 ]]; then
  mkdir -p "$state/dry"
  new=$(unique_path "$state/dry/cdn_milo_$date_id")
else
  new=$(unique_path "$index_root/cdn_milo_$date_id")
fi
SKIP_AUDIT=1 AUDIT=$state/audit.jsonl "$script_dir/refresh-index.sh" "$base" "$new" "$run/index" 9>&-
# Record the new index as soon as it exists, so a run that ends before the swap does not leak it:
# later runs' retention removes it under the same guards as the ones that reach the swap.
if [[ -d $new && $dry == 0 ]]; then
  printf '%s\n' "$new" >> "$state/indexes.txt"
fi
# One variable chooses the catalogs for both tools: unset keeps today's three, a list goes to both,
# all goes to app_embed alone.
refresh_catalogs=${CARD_REFRESH_CATALOGS:-}
default_only=pokemon_western,pokemon_japanese,pokemon_chinese
embed_targets=()
mark_only=()
if [[ -z $refresh_catalogs ]]; then
  mark_only=(--only "$default_only")
elif [[ $refresh_catalogs == all ]]; then
  embed_targets=(--targets all)
else
  embed_targets=(--targets "$refresh_catalogs")
  mark_only=(--only "$refresh_catalogs")
fi
# Embed and mark before the swap: neither needs the swapped index, and a failure here must leave
# the worker serving the old one. app_embed exits 0 when no catalog failed and 4 when one is fail,
# refused or error with its jsonl and report complete; anything else means it did not finish.
embed_status=0
heavy "$python" "$script_dir/app_embed.py" --catalogs "$catalogs" --objects "$objects" \
  --audit "$state/audit.jsonl" --cardmeta "$run/index/plan/cardmeta.jsonl" --out "$run/app-embeddings.jsonl" \
  --report "$run/app-embed-report.json" "${embed_targets[@]}" || embed_status=$?
if [[ $embed_status != 0 && $embed_status != 4 ]]; then
  echo "app_embed did not finish: status $embed_status" >&2
  exit "$embed_status"
fi
if [[ $dry == 1 ]]; then catalog_out=$(unique_path "$state/dry/$date_id-auto-cards");
else catalog_out=$(unique_path "$catalogs_root/$date_id-auto-cards"); fi
heavy "$bin/card-images" catalog-mark --catalogs "$catalogs" --audit "$state/audit.jsonl" --out "$catalog_out" \
  "${mark_only[@]}" --embeddings "$run/app-embeddings.jsonl"
# When this revision's vectors were computed, from this run's start. Written through a temp file: catalog-mark
# may hard-link a file from the base revision, and writing in place would change the published revision too.
printf '{"runStart":"%s"}\n' "$run_start" > "$catalog_out/.embedded-at.json.tmp"
mv -f "$catalog_out/.embedded-at.json.tmp" "$catalog_out/embedded-at.json"
staged=''
# Ignore provenance-only changes; retain a revision only if rows/vectors/no-image state changed.
if jq -e -s '.[0].catalogs != .[1].catalogs' "$catalogs/index.json" "$catalog_out/index.json" >/dev/null; then
  staged=$catalog_out
else
  rm -rf -- "$catalog_out"
fi
swapped=false
rollback_needed=0
do_swap=false
[[ -d $new && $dry == 0 && ${SWAP:-1} == 1 ]] && do_swap=true
dropins=$HOME/.config/systemd/user/nezopt-cardscan-rs.service.d
rollback() {
  local status=$?
  if [[ $rollback_needed == 1 ]]; then
    echo 'swap failed; restoring previous drop-ins' >&2
    rm -f "$dropins/60-index.conf" "$dropins/.60-index.conf.tmp" "$dropins"/60-index-*.conf
    cp -a "$run/dropins/." "$dropins/"
    systemctl --user daemon-reload 9>&-
    systemctl --user restart nezopt-cardscan-rs 9>&-
    exit 1
  fi
  return "$status"
}
trap rollback EXIT
trap 'exit 1' INT TERM HUP
if [[ $do_swap == true ]]; then
  mkdir -p "$run/dropins" "$dropins"
  shopt -s nullglob
  old_dropins=("$dropins/60-index.conf" "$dropins"/60-index-*.conf)
  for file in "${old_dropins[@]}"; do [[ ! -e $file ]] || cp -a "$file" "$run/dropins/"; done
  rollback_needed=1
  printf '# Previous CDN_MILO=%s\n[Service]\nEnvironment=CDN_MILO=%s\n' "$base" "$new" > "$dropins/.60-index.conf.tmp"
  mv "$dropins/.60-index.conf.tmp" "$dropins/60-index.conf"
  rm -f "$dropins"/60-index-*.conf
  systemctl --user daemon-reload 9>&-
  systemctl --user restart nezopt-cardscan-rs 9>&-
  expected=$(wc -l < "$new/metadata.jsonl")
  healthy=0
  for ((attempt=0; attempt<90; attempt++)); do
    if curl -fsS --max-time 5 http://127.0.0.1:8098/health > "$run/health.json" 9>&- && \
       jq -e --arg index "$(basename "$new")" --argjson n "$expected" '.index==$index and .n==$n' "$run/health.json" >/dev/null; then
      healthy=1; break
    fi
    sleep 2 9>&-
  done
  [[ $healthy == 1 ]]
  # web.rs exposes /identify directly; /api/scan is the public proxy prefix.
  curl -fsS --max-time 120 -F "file=@$objects/370861_numel.jpg" \
    'http://127.0.0.1:8098/identify?top_k=1' > "$run/identify.json" 9>&-
  jq -e '(.hits[0].ct_id|tostring)=="370861"' "$run/identify.json" >/dev/null
  rollback_needed=0
  swapped=true
fi
if [[ -d $new && $dry == 0 ]]; then
  # Retention only removes tracked directories, never the current or previous worker index.
  mapfile -t tracked < "$state/indexes.txt"
  : > "$state/indexes.next"
  for ((i=0; i<${#tracked[@]}; i++)); do
    candidate=${tracked[i]}
    if (( i < ${#tracked[@]}-5 )) && [[ $candidate != "$base" && $candidate != "$new" && $candidate == "$index_root"/cdn_milo_* && -d $candidate && ! -L $candidate ]]; then
      rm -rf -- "$candidate"
    else
      printf '%s\n' "$candidate" >> "$state/indexes.next"
    fi
  done
  mv "$state/indexes.next" "$state/indexes.txt"
fi
# Publish only when the owner asked, the run is not dry, every catalog embedded cleanly and the
# swap (when there was one to do) succeeded. A catalog the check never proved holds the revision back:
# `pinned` is the one verdict that means nothing to do, a pack manifest already holds its vectors.
held_back=$(jq -c '[.catalogs | to_entries[]
  | select(.value.verdict != "pass" and .value.verdict != "pinned") | .key]' "$run/app-embed-report.json")
mapfile -t held_names < <(jq -r '.[]' <<< "$held_back")
if ((${#held_names[@]})); then echo "catalog publish held back by: ${held_names[*]}"; fi
published=false
swap_ok=$swapped
[[ $do_swap == true ]] || swap_ok=true
if [[ -n $staged && $dry == 0 && ${CARDRAILS_CATALOG_AUTOPUBLISH:-0} == 1 && $embed_status == 0 && $swap_ok == true
      && ${#held_names[@]} == 0 ]]; then
  current=$catalogs_root/current
  ln -s "$catalog_out" "$current.next-$stamp"
  mv -Tf "$current.next-$stamp" "$current"
  published=true
fi
[[ -z $staged ]] || echo "catalog staged: $staged published=$published"
# Unpublished nightly revisions pile up while publishing waits for the owner: keep the newest 3, never the live one.
# The live one is met as the directory it is, not as path text: a symlinked or doubled-slash CATALOGS_ROOT spells
# the same revision two ways, and comparing the spellings deletes the revision the app serves.
if [[ $dry == 0 ]]; then
  mapfile -t autos < <(find -H "$catalogs_root" -mindepth 1 -maxdepth 1 -type d -name '*-auto-cards*' | sort)
  current=$catalogs_root/current
  if [[ -d $current ]]; then
    for ((i=0; i<${#autos[@]}-3; i++)); do
      [[ ${autos[i]} -ef $current ]] || rm -rf -- "${autos[i]}"
    done
  elif (( ${#autos[@]} )) || [[ -L $current ]]; then
    echo "catalog cleanup skipped: no live catalog revision at $current" >&2
  fi
fi
active=$base
[[ ! -d $new ]] || active=$new
rows=$(wc -l < "$active/metadata.jsonl")
no_image=$(jq -s '[.[]|select(.image=="none")]|length' "$active/metadata.jsonl")
embed_verdicts=$(jq -c '.catalogs | map_values(.verdict)' "$run/app-embed-report.json")
jq -n --slurpfile before "$run/audit.before.jsonl.report.json" --slurpfile audit "$run/audit.jsonl.report.json" --slurpfile recovery "$run/recover/report.json" \
  --argjson rows "$rows" --argjson no_image "$no_image" --argjson swapped "$swapped" \
  --arg staged "$staged" --argjson published "$published" --argjson held_back "$held_back" \
  --argjson embed_status "$embed_status" --argjson embed_verdicts "$embed_verdicts" \
  '{audit:{examined:$before[0].examined,carried_over:$before[0].carried_over,placeholders:([$audit[0].games[].placeholders]|add),recheck_examined:$audit[0].examined,recheck_carried_over:$audit[0].carried_over}, recovered:($recovery[0].games|map_values(.recovered)), missing:($recovery[0].games|map_values(.missing)), index:{rows:$rows,no_image:$no_image}, swapped:$swapped, catalog:{staged:$staged,published:$published,heldBackBy:$held_back}, embed:{status:$embed_status, verdicts:$embed_verdicts}}' > "$run/summary.json"
printf 'card-refresh summary: %s\n' "$(jq -c . "$run/summary.json")"
# Run folders pile up while publishing waits for the owner: keep $run_keep_days days of them, never this one
# and never a folder that is a link.
if [[ $dry == 0 ]]; then
  find "$state/runs" -mindepth 1 -maxdepth 1 -type d ! -name "$stamp" \
    -name '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z' \
    -mtime +"$run_keep_days" -exec rm -rf -- {} +
fi
if [[ $embed_status == 4 ]]; then exit 4; fi
