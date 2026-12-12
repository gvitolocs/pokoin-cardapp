#!/usr/bin/env python3
"""Parity-checked CPU MiloCNN updates for the positional app catalogs.

A catalog is refused only when parity cannot be proved: fewer than --verify of its comparable rows are
unchanged. A large changed share on its own refuses nothing, because those rows are exactly the ones that
need a new vector; a run names one as a bulk change and embeds and writes it like any other catalog.

Exit codes: 0 when no catalog failed, 2 for a usage error and 4 when any catalog's verdict is fail,
refused or error. The output jsonl and the report are complete before code 4 is returned.
"""
import argparse
import hashlib
import json
import os
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from PIL import Image

SCANNER = Path('/home/nez/Projects/Startup/Pokoin/pokoin-scanner')

PREFIX = 'https://cdn.pokoin.com/'
TARGETS = ('pokemon_western', 'pokemon_japanese', 'pokemon_chinese')
FACE_EXTS = ('.jpg', '.jpeg', '.png', '.webp')
# Mirror of const SKIP at server-rs/card-images/src/main.rs:19-27: trees under --objects that hold no card face.
SKIP = ('previews', 'figure-masks', 'figure-masks-clean', 'tcgdex', 'expansions', 'artist-profiles', 'poko-video')
# A run refuses a catalog only when it cannot prove parity at all, so it lets parity_check skip every row.
# parity_check keeps its own 0.20 default for callers that pass nothing.
RUN_MAX_SKIPPED_FRACTION = float('inf')
# More than this share of a catalog's rows skipped as changed is a bulk change a run names on stdout.
BULK_CHANGE_FRACTION = 0.20


def face_order(key):
    """Rank one card's face files: shallowest path first, then today's jpg -> png -> webp preference."""
    file = Path(key)
    return (len(file.parts), FACE_EXTS.index(file.suffix.lower()), key)


def build_faces(objects):
    """ct_id -> objects-relative face files, best first, from every game folder of --objects.

    A previews component, a SKIP name or a file whose stem ends in _homepage marks a derivative, never a face.
    """
    faces = {}
    for dirpath, dirnames, filenames in os.walk(objects):
        dirnames[:] = [d for d in dirnames if d not in SKIP]
        where = Path(dirpath).relative_to(objects)
        folder = '' if str(where) == '.' else f'{where}/'
        for name in filenames:
            file = Path(name)
            if file.suffix.lower() not in FACE_EXTS or file.stem.endswith('_homepage'):
                continue
            ct = name.split('_', 1)[0]
            # isdigit() alone is true for superscripts and non-ASCII digits, which int() then refuses.
            if ct.isascii() and ct.isdigit():
                faces.setdefault(int(ct), []).append(folder + name)
    for candidates in faces.values():
        candidates.sort(key=face_order)
    return faces


def pins(value):
    if isinstance(value, dict):
        if isinstance(value.get('catalog_sha256'), str):
            yield value['catalog_sha256']
        for v in value.values():
            yield from pins(v)
    elif isinstance(value, list):
        for v in value:
            yield from pins(v)


def finite(value):
    """A cosine as strict JSON holds it: the number when it is finite, null for NaN and the infinities."""
    return None if value is None or not np.isfinite(value) else value


def worst_rows(cosines, ids, images, count=3):
    """Up to `count` lowest-parity rows as (cosine, row id, image key): non-finite first, then ascending by id.

    NaN compares false against everything, so it has to be ranked by hand rather than left to sorted().
    """
    def rank(row):
        cosine, row_id, _ = row
        return (bool(np.isfinite(cosine)), cosine if np.isfinite(cosine) else 0.0, row_id)

    return sorted(((float(cosine), row_id, image) for cosine, row_id, image in zip(cosines, ids, images)),
                  key=rank)[:count]


def image_key(image):
    """The objects-relative file of a catalog image URL, or '' when it names no file we can read."""
    key = image[len(PREFIX):] if image and image.startswith(PREFIX) else ''
    if not key or Path(key).is_absolute() or '..' in Path(key).parts:
        return ''
    return key


def _parse_stamp(value):
    """Epoch seconds of an ISO 8601 stamp text; None when the value is missing or unparsable."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + '+00:00' if value.endswith('Z') else value).timestamp()
    except ValueError:
        return None


def catalog_stamp(catalogs_dir, index):
    """When the catalog's own vectors were computed: (epoch seconds, source) or (None, 'no stamp')."""
    sidecar = None
    try:
        sidecar = json.loads((catalogs_dir / 'embedded-at.json').read_text())
    except (OSError, ValueError):
        pass
    run_start = sidecar.get('runStart') if isinstance(sidecar, dict) else None
    for value, source in ((run_start, 'embedded-at.json'), (index.get('generatedAt'), 'index.generatedAt')):
        parsed = _parse_stamp(value)
        if parsed is not None:
            return parsed, source
    return None, 'no stamp'


def comparable_rows(rows, vectors, noimage, audit, image_key, mtime_of, stamp=None):
    """Rows whose stored vector and picture can be compared, and among them those whose picture is newer."""
    comparable, changed = [], []
    for i, row in enumerate(rows):
        if row['id'] in noimage or not np.any(vectors[i]):
            continue
        key = image_key(row.get('image'))
        if not key or key in audit:
            continue
        mtime = mtime_of(key)
        if mtime is None:
            continue
        comparable.append(i)
        if stamp is not None and mtime > stamp:
            changed.append(i)
    return comparable, changed


def refresh_indices(rows, vectors, noimage, audit, image_key, mtime_of, stamp):
    """Row indices whose picture is newer than the catalog's stamp, so its vector describes a retired file."""
    return comparable_rows(rows, vectors, noimage, audit, image_key, mtime_of, stamp)[1]


def parity_check(rows, vectors, noimage, audit, image_key, mtime_of, stamp, embed_rows, normalize,
                 verify=30, seed=29, threshold=0.995, max_skipped_fraction=0.20, stamp_text='none'):
    """Compare `verify` sampled rows whose picture has not changed with a fresh embedding of the same file.

    Returns (code, lines, pick, skipped, min cosine, worst rows); `lines` are (stream, text) pairs for the
    caller to print, and the last two are what the report names for the catalog.
    """
    comparable_all, skipped = comparable_rows(rows, vectors, noimage, audit, image_key, mtime_of, stamp)
    if len(comparable_all) < verify:
        return 2, [('stderr', 'not enough parity rows')], [], skipped, None, []
    changed = set(skipped)
    eligible = [i for i in comparable_all if i not in changed]
    if len(eligible) < verify or len(skipped) > max_skipped_fraction * len(rows):
        refusal = f'parity: not enough unchanged rows: {len(eligible)} eligible, {len(skipped)} skipped'
        return 3, [('stderr', refusal)], [], skipped, None, []
    # Draw exactly as today, then take only the changed rows out and top the count back up with unchanged ones.
    # Redrawing all 30 from the shortened population would drop unchanged rows that failed before the stamp rule.
    rng = random.Random(seed)
    first = rng.sample(comparable_all, verify)
    pick = [i for i in first if i not in changed]
    need = verify - len(pick)
    if need:
        chosen = set(first)
        rest = [i for i in eligible if i not in chosen]
        pick = pick + rng.sample(rest, need)
    fresh = embed_rows(pick)
    cosine = np.sum(fresh * normalize(vectors[pick].astype(np.float32)), axis=1)
    minimum = float(cosine.min())
    ranked = worst_rows(cosine, [rows[i]['id'] for i in pick], [image_key(rows[i]['image']) for i in pick])
    lines = [('stdout', f'parity n={len(pick)} min={minimum:.6f}'),
             ('stdout', f'parity below 0.995: {sum(1 for v in cosine if float(v) < 0.995)} of {len(pick)}')]
    for c, row_id, key in ranked:
        lines.append(('stdout', f'parity row id={row_id} cos={c:.6f} image={key}'))
    skipped_line = f'parity skipped {len(skipped)} changed rows'
    if skipped:
        skipped_line += ': ' + ' '.join(str(rows[i]['id']) for i in skipped[:10])
    lines.append(('stdout', skipped_line))
    rule = ('a row is skipped only when its image file is newer than the stamp, an image replaced with its old '
            'modification time kept is still compared and may still fail')
    lines.append(('stdout', f'parity stamp {stamp_text}; {rule}'))
    return (2 if not np.isfinite(minimum) or minimum < threshold else 0), lines, pick, skipped, minimum, ranked


def parity_step(*args, **kwargs):
    """parity_check without the report detail: the (code, lines, pick, skipped) the check returned before."""
    return parity_check(*args, **kwargs)[:4]


def parity_verdict(code, pick):
    """One catalog's parity verdict: pass, insufficient, refused or fail.

    Code 3 is the refusal, whose rows were never drawn: a run reaches it only when fewer than --verify of a
    catalog's comparable rows are unchanged, since a bulk change on its own is proved by the rows it leaves.
    Code 2 is both a catalog too small to check and a check that found a row under the threshold, so an
    empty pick tells the two apart.
    """
    if code == 0:
        return 'pass'
    if code == 3:
        return 'refused'
    return 'insufficient' if not pick else 'fail'


def parse_targets(value):
    """--targets as (what was asked for, whether it came from the default): absent names today's three ids.

    An empty selection, from '' or ',', names no catalog and is an error.
    """
    if value is None:
        return list(TARGETS), True
    if value.strip() == 'all':
        return 'all', False
    ids = [cid.strip() for cid in value.split(',') if cid.strip()]
    if not ids:
        raise ValueError('--targets names no catalog')
    return ids, False


def wanted_ids(listed, requested, default=False):
    """(the requested ids in revision order, the ones the revision does not list) for 'all' or a list of ids.

    An id a revision does not list is an error naming it, except for the default ids of an absent --targets:
    the run before the flag existed simply never saw one, so it is skipped rather than refused.
    """
    if requested == 'all':
        absent, chosen = [], set(listed)
    else:
        absent = [cid for cid in requested if cid not in listed]
        if absent and not default:
            raise ValueError(f'no such catalog in index.json: {absent[0]}')
        chosen = set(requested)
    return [cid for cid in listed if cid in chosen], absent


def select_targets(index, requested, pinned=(), default=False):
    """The run's catalogs as (id, pinned) pairs in index.json order.

    `requested` is 'all' for every catalog the revision lists, or the catalog ids of --targets; an id the
    revision does not list is an error naming it. A catalog a pack manifest pins is reported, never embedded.
    """
    listed = {cat['id']: cat for cat in index['catalogs']}
    chosen = wanted_ids(listed, requested, default)[0]
    return [(cid, listed[cid]['cards']['sha256'] in pinned) for cid in chosen]


def catalog_output(verdict, no_image, pending):
    """What one catalog sends to the output jsonl: nothing when parity failed or was refused, else both lists."""
    return ([], []) if verdict in ('fail', 'refused', 'error') else (no_image, pending)


def report_entry(verdict, minimum, ranked, skipped, counts, error=None, bulk_change=None):
    """One catalog of the --report document, `ranked` being worst_rows' (cosine, row id, image key) ranking.

    `bulk_change` is named by a run for every catalog it checked, and a catalog it never checked reports no
    such key at all.
    """
    entry = {'verdict': verdict, 'min_cosine': finite(minimum),
             'worst': [[row_id, key, finite(cos)] for cos, row_id, key in ranked],
             'skipped': skipped, 'counts': counts}
    if bulk_change is not None:
        entry['bulk_change'] = bulk_change
    if error is not None:
        entry['error'] = f'{type(error).__name__}: {error}'
    return entry


def report_document(entries):
    """The --report JSON document: every target catalog's entry, keyed by id in catalog order."""
    return {'catalogs': {cid: entry for cid, entry in entries}}


def check_report_path(path):
    """The --report file needs a directory that is already there and writable, checked before any of the work."""
    parent = path.parent if str(path.parent) else Path('.')
    if not parent.is_dir():
        raise ValueError(f'--report directory is missing: {parent}')
    if not os.access(parent, os.W_OK):
        raise ValueError(f'--report directory is not writable: {parent}')


def write_report(path, entries):
    """The report onto its path, complete or not at all: a temp file in its own directory, then renamed."""
    temporary = path.parent / f'.{path.name}.tmp'
    try:
        temporary.write_text(json.dumps(report_document(entries), allow_nan=False) + '\n')
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def catalog_pending(cid, cat, rows, vectors, faces, meta, audit, objects, stamp, image_key, mtime_of):
    """(faceless records, (record, file) pairs to embed, today's counts) for one catalog, nothing written."""
    noimage = set(cat.get('noImagePublicIDs', []))
    existing = {row['id'] for row in rows}
    no_image, pending = [], []
    replaced = appended = missing = refreshed = 0
    for i, row in enumerate(rows):
        if row['id'] not in noimage and np.any(vectors[i]):
            continue
        k = image_key(row.get('image'))
        # Rows appended without a face have an empty image until a later daily export.
        if not k and row['id'].isdigit() and int(row['id']) % 2 == 0:
            k = next(iter(faces.get(int(row['id']) // 2, [])), '')
        if k and k not in audit and (objects / k).is_file():
            pending.append(({'catalog': cid, 'id': row['id'], 'image': PREFIX + k}, objects / k))
            replaced += 1
    # Pictures replaced since the catalog's own stamp: its vector no longer describes the file the app
    # serves, so re-embed them into this revision. Parity skips exactly these rows for the same reason.
    queued = {record['id'] for record, _ in pending}
    for i in refresh_indices(rows, vectors, noimage, audit, image_key, mtime_of, stamp):
        if rows[i]['id'] in queued:
            continue
        k = image_key(rows[i].get('image'))
        pending.append(({'catalog': cid, 'id': rows[i]['id'], 'image': PREFIX + k}, objects / k))
        queued.add(rows[i]['id'])
        refreshed += 1
    # Only cards CardTrader added after the catalog's newest card are appended (blueprint ids grow over
    # time). Older cards missing from a legacy catalog were left out by its membership rules (World
    # Championship Decks, starter decks, ...); adding them is a membership change, not a nightly one.
    newest = max((int(i) // 2 for i in existing if i.isdigit()), default=0)
    for card in meta:
        public = str(2 * int(card['ct_id']))
        if cid not in card.get('catalogs', []) or public in existing or int(card['ct_id']) <= newest:
            continue
        existing.add(public)
        candidates = faces.get(int(card['ct_id']), [])
        preferred = card.get('image') or ''
        preferred = image_key(preferred) if preferred.startswith(PREFIX) else preferred
        k = preferred if preferred in candidates else next(iter(candidates), '')
        available = bool(k and k not in audit)
        record = {'catalog': cid, 'id': public,
                  'append': {'id': public, 'name': card.get('name'), 'number': card.get('n'),
                             'set': card.get('set'), 'image': PREFIX + k if available else ''}}
        appended += 1
        if available:
            pending.append((record, objects / k))
        else:
            record['vector'] = None
            no_image.append(record)
            missing += 1
    return no_image, pending, {'replaced': replaced, 'appended': appended, 'no_image_appended': missing,
                               'refreshed': refreshed}


def object_mtime(objects, key):
    """The modification time of an objects-relative file, or None when it is not there."""
    path = objects / key
    return path.stat().st_mtime if path.is_file() else None


def l2_normalize(vectors):
    """Rows scaled to unit length, the numpy form of the card_cnn one main hands run when it has loaded it."""
    return vectors / np.maximum(np.linalg.norm(vectors, axis=-1, keepdims=True), 1e-12)


def catalog_records(cid, cat, rows, vectors, faces, meta, audit, objects, stamp, verdict, embed):
    """The jsonl text one catalog contributes, built whole so a catalog never appears in it only halfway."""
    no_image, pending, counts = catalog_pending(cid, cat, rows, vectors, faces, meta, audit, objects, stamp,
                                                image_key, lambda key: object_mtime(objects, key))
    to_write, to_embed = catalog_output(verdict, no_image, pending)
    lines = [json.dumps(record) + '\n' for record in to_write]
    for start in range(0, len(to_embed), 8):
        batch = to_embed[start:start + 8]
        for (record, _), vector in zip(batch, embed([path for _, path in batch])):
            record['vector'] = vector.tolist()
            lines.append(json.dumps(record) + '\n')
    return lines, counts


def run(args, embed, normalize=l2_normalize):
    """Every target catalog in turn, one of them in memory: parity, records, verdicts and the report.

    `embed` turns a list of picture files into (n, 128) float32 vectors, so a whole run is testable without
    a model. A catalog that cannot be read or embedded is reported as an error and the run moves on, and its
    lines are written only once it is through, so the jsonl never holds a partial catalog. Returns 0 when no
    catalog failed, 4 when any verdict is fail, refused or error.
    """
    requested, from_default = parse_targets(args.targets)
    index = json.loads((args.catalogs / 'index.json').read_text())
    audit = {json.loads(line)['key'] for line in args.audit.read_text().splitlines() if line.strip()}
    pinned = set()
    for manifest in (args.catalogs / 'packs').rglob('*manifest*.json'):
        pinned.update(pins(json.loads(manifest.read_text())))
    by_id = {cat['id']: cat for cat in index['catalogs']}
    chosen, absent = wanted_ids(by_id, requested, from_default)
    stamp, stamp_source = catalog_stamp(args.catalogs, index)
    stamp_text = ('no stamp' if stamp is None else
                  f'{datetime.fromtimestamp(stamp, timezone.utc):%Y-%m-%dT%H:%M:%SZ} from {stamp_source}')
    meta = [json.loads(line) for line in args.cardmeta.read_text().splitlines() if line.strip()]
    faces = build_faces(args.objects)
    for cid in absent:
        print(f'catalog {cid} absent', flush=True)
    counts, entries, failed = {}, [], 0
    with args.out.open('x') as out:
        for cid in chosen:
            cat = by_id[cid]
            print(f'catalog {cid}', flush=True)
            if cat['cards']['sha256'] in pinned:
                counts[cid] = {'pinned': True}
                entries.append((cid, report_entry('pinned', None, [], 0, counts[cid])))
                print(f'catalog {cid} verdict=pinned', flush=True)
                continue
            rows = vectors = None
            error = None
            minimum, ranked, skipped, cat_counts = None, [], [], {}
            row_count, bulk_change = 0, None
            try:
                # One catalog's rows and vectors at a time, so the peak is the largest catalog and never their sum.
                cards = json.loads((args.catalogs / cat['cards']['path']).read_text())
                rows = [dict(zip(cards['fields'], row)) for row in cards['rows']]
                # No row is not a catalog too small to check: nothing was ever vectorised, so nothing can be proved.
                if not rows:
                    raise ValueError('the live revision holds no rows for this catalog')
                vectors = np.fromfile(args.catalogs / cat['embeddings']['path'], dtype='<f2').reshape(len(rows), 128)
                del cards
                row_count = len(rows)
                code, lines, pick, skipped, minimum, ranked = parity_check(
                    rows, vectors, set(cat.get('noImagePublicIDs', [])), audit, image_key,
                    lambda key: object_mtime(args.objects, key), stamp,
                    lambda indices: embed([args.objects / image_key(rows[i]['image']) for i in indices]),
                    normalize, args.verify, max_skipped_fraction=RUN_MAX_SKIPPED_FRACTION,
                    stamp_text=stamp_text)
                for stream, text in lines:
                    print(text, file=sys.stderr if stream == 'stderr' else sys.stdout, flush=True)
                verdict = parity_verdict(code, pick)
                buffered, cat_counts = catalog_records(cid, cat, rows, vectors, faces, meta, audit,
                                                       args.objects, stamp, verdict, embed)
                # A bulk change is proved by the unchanged rows it leaves, so only a passing parity names it.
                bulk_change = verdict == 'pass' and len(skipped) > BULK_CHANGE_FRACTION * row_count
            except Exception as err:
                error, verdict = err, 'error'
                minimum, ranked, skipped, cat_counts = None, [], [], {}
                bulk_change = None
            finally:
                del rows, vectors
            if error is None:
                out.write(''.join(buffered))
            if verdict in ('fail', 'refused', 'error'):
                failed += 1
            counts[cid] = cat_counts
            if bulk_change:
                print(f'catalog {cid} bulk change: {len(skipped)} of {row_count} rows', flush=True)
            entry = report_entry(verdict, minimum, ranked, len(skipped), cat_counts, error,
                                 bulk_change=bulk_change)
            entries.append((cid, entry))
            print(f'catalog {cid} verdict={verdict}', flush=True)
    print(json.dumps(counts), flush=True)
    if args.report is not None:
        write_report(args.report, entries)
    # The output jsonl and the report are complete before a failing catalog is reported as the run's failure.
    return 4 if failed else 0


def argument_parser():
    """The run's flags: its paths, the catalogs to update, the optional report and the parity sample size."""
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('catalogs', 'objects', 'audit', 'cardmeta', 'out'):
        parser.add_argument('--' + flag, type=Path, required=True)
    parser.add_argument('--targets', default=None,
                        help='catalog ids to update, or all for every catalog the revision lists '
                             f'(default {",".join(TARGETS)}; one it does not list is skipped, another is an error)')
    parser.add_argument('--report', type=Path, help='write one JSON document of the per-catalog verdicts here')
    parser.add_argument('--verify', type=int, default=30)
    return parser


def main(argv=None):
    parser = argument_parser()
    args = parser.parse_args(argv)
    if args.verify < 1:
        parser.error('--verify must be positive')
    try:
        requested, from_default = parse_targets(args.targets)
        if args.report is not None:
            check_report_path(args.report)
    except ValueError as err:
        parser.error(str(err))
    index = json.loads((args.catalogs / 'index.json').read_text())
    try:
        # Checked against the revision here, so a named id the run cannot know costs the model nothing.
        select_targets(index, requested, default=from_default)
    except ValueError as err:
        parser.error(str(err))
    model = SCANNER / 'runtime/fast-models-cnn/milo.onnx'
    if (hashlib.sha256(model.read_bytes()).hexdigest() != index['model']['onnxSha256']
            or index['model']['size'] != 448 or index['model']['dim'] != 128):
        raise SystemExit('catalog model mismatch')
    # The model tools load only for a run that really embeds, so importing this module needs neither.
    import onnxruntime as ort
    sys.path.insert(0, str(SCANNER / 'training/cardapp'))
    import card_cnn
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(model), options, providers=['CPUExecutionProvider'])
    input_name = session.get_inputs()[0].name

    def embed(paths):
        vectors = []
        for start in range(0, len(paths), 8):
            tensors = []
            for path in paths[start:start + 8]:
                with Image.open(path) as image:
                    tensors.append(card_cnn.preprocess_pil(image))
            vectors.extend(card_cnn.l2_normalize(np.asarray(
                session.run(None, {input_name: np.stack(tensors)})[0], dtype=np.float32)))
        return np.asarray(vectors, dtype=np.float32)

    return run(args, embed, card_cnn.l2_normalize)


if __name__ == '__main__':
    sys.exit(main())
