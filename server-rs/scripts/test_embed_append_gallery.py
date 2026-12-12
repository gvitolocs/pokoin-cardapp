"""Gallery synchronization, and app_embed's pure functions and whole runs: no embedder, model or session."""
import builtins
import contextlib
import importlib
import io
import json
import os
import random
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import numpy as np

import app_embed
from app_embed import (PREFIX, TARGETS, argument_parser, build_faces, catalog_output, catalog_pending,
                       check_report_path, image_key, parse_targets, parity_check, parity_verdict,
                       report_document, report_entry, run, select_targets, wanted_ids, worst_rows,
                       write_report)
from embed_append import gallery_filename, update_gallery

CDN = "https://cdn.pokoin.com/"


def face(index):
    """The objects file name row `index` points at, unique per row."""
    return f"{2 * index}_card.jpg"


def app_rows(count):
    """Catalog rows in the shape app_embed reads: a public id and a cdn image URL."""
    return [{"id": str(2 * i), "image": CDN + face(i)} for i in range(count)]


def stored_vectors(count):
    """(count, 128) float16 rows of the unit vector e0, as a catalog embeddings file holds them."""
    return np.tile(np.eye(128, dtype=np.float16)[0], (count, 1))


def matching_fresh(indices):
    """Fake embedder returning e0 per row: a fresh embedding that agrees with the stored vector."""
    return np.tile(np.eye(128, dtype=np.float32)[0], (len(indices), 1))


def perturbed_fresh(indices):
    """Fake embedder returning e1 per row: cosine 0 against every stored vector."""
    return np.tile(np.eye(128, dtype=np.float32)[1], (len(indices), 1))


def fresh_with_one_failure(failing):
    """Fake embedder agreeing with the stored vector for all rows but `failing`, which comes back unrelated."""
    def embed_rows(indices):
        fresh = matching_fresh(indices)
        for at, index in enumerate(indices):
            if index == failing:
                fresh[at] = np.eye(128, dtype=np.float32)[1]
        return fresh
    return embed_rows


def already_unit(vectors):
    """normalize() stand-in for vectors that are already unit length."""
    return vectors


class GalleryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.galleries = [self.root / "cdn_images", self.root / "cdn_images_delta"]
        for gallery in self.galleries: gallery.mkdir()
        self.face = self.root / "recovered.jpg"
        self.face.write_bytes(b"recovered face")

    def test_replace_with_backup(self):
        filename = "original-row-name.jpg"
        for i, gallery in enumerate(self.galleries):
            (gallery / filename).write_bytes(f"placeholder {i}".encode())
        self.assertEqual(update_gallery(self.galleries, [(filename, self.face)], "test-stamp"), (2, 0))
        for i, gallery in enumerate(self.galleries):
            self.assertEqual((gallery / filename).read_bytes(), b"recovered face")
            backup = self.root / "backup-gallery-test-stamp" / gallery.name / filename
            self.assertEqual(backup.read_bytes(), f"placeholder {i}".encode())
            self.assertEqual(list(gallery.iterdir()), [gallery / filename])

    def test_add_to_last_dir(self):
        self.galleries[-1].rmdir()
        self.assertEqual(update_gallery(self.galleries, [("missing.jpg", self.face)], "test"), (0, 1))
        self.assertFalse((self.galleries[0] / "missing.jpg").exists())
        self.assertEqual((self.galleries[-1] / "missing.jpg").read_bytes(), b"recovered face")
        self.assertFalse((self.root / "backup-gallery-test").exists())

    def test_skip_existing_for_append(self):
        for i, gallery in enumerate(self.galleries):
            (gallery / f"existing-{i}.jpg").write_bytes(b"existing face")
        items = [(f"existing-{i}.jpg", self.face) for i in range(2)]
        items += [("new.jpg", self.face), ("new.jpg", self.face)]
        self.assertEqual(update_gallery(self.galleries, [], "test", items), (0, 1))
        for i, gallery in enumerate(self.galleries):
            self.assertEqual((gallery / f"existing-{i}.jpg").read_bytes(), b"existing face")
            self.assertFalse((self.galleries[1-i] / f"existing-{i}.jpg").exists())
        self.assertEqual((self.galleries[-1] / "new.jpg").read_bytes(), b"recovered face")
        self.assertFalse((self.galleries[0] / "new.jpg").exists())
        self.assertFalse((self.root / "backup-gallery-test").exists())

    def test_failed_atomic_replace_preserves_original_and_cleans_temp(self):
        target = self.galleries[0] / "old.jpg"
        target.write_bytes(b"old face")
        with patch("embed_append.os.replace", side_effect=OSError("replace failed")) as replace:
            with self.assertRaisesRegex(OSError, "replace failed"):
                update_gallery(self.galleries, [(target.name, self.face)], "test")
        tmp, dst = replace.call_args.args
        self.assertEqual(Path(tmp).parent, target.parent)
        self.assertTrue(Path(tmp).name.startswith(".old.jpg."))
        self.assertEqual(dst, target)
        self.assertEqual(list(target.parent.iterdir()), [target])
        self.assertEqual(target.read_bytes(), b"old face")
        self.assertEqual((self.root / "backup-gallery-test" / target.parent.name / target.name).read_bytes(), b"old face")

    def test_empty_filename_falls_back_to_face_name(self):
        face = self.root / "123_some-card.jpg"
        face.write_bytes(b"named face")
        for empty in ("", None, "  "):
            self.assertEqual(gallery_filename(empty, face), "123_some-card.jpg")
        self.assertEqual(gallery_filename("kept.jpg", face), "kept.jpg")
        filename = gallery_filename("", face)
        self.assertEqual(update_gallery(self.galleries, [(filename, face)], "test"), (0, 1))
        self.assertEqual((self.galleries[-1] / "123_some-card.jpg").read_bytes(), b"named face")
        self.assertEqual(update_gallery(self.galleries, [(filename, face)], "test2"), (1, 0))
        self.assertEqual(sorted(p.name for p in self.galleries[-1].iterdir()), ["123_some-card.jpg"])

    def test_invalid_filenames_raise_before_any_write(self):
        (self.galleries[0] / "dir.jpg").mkdir()
        for bad in ("", "a/b.jpg", "../x.jpg", "..", "dir.jpg"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "gallery item"):
                    update_gallery(self.galleries, [("good.jpg", self.face), (bad, self.face)], "test")
                with self.assertRaisesRegex(ValueError, "gallery item"):
                    update_gallery(self.galleries, [], "test", [("good.jpg", self.face), (bad, self.face)])
                self.assertFalse((self.galleries[-1] / "good.jpg").exists())
                self.assertEqual(list(self.galleries[-1].iterdir()), [])
                self.assertEqual(list(self.root.glob("backup-gallery-*")), [])
        self.assertEqual(sorted(p.name for p in self.root.iterdir() if p.parent == self.root and p.name.startswith(".")), [])
        self.assertFalse((self.root / "x.jpg").exists())


class AppEmbedWorstRowsTests(unittest.TestCase):
    def test_three_lowest_of_five_returned_ascending(self):
        from app_embed import worst_rows
        cosines = [0.9900, 0.9455, 0.9999, 0.9300, 0.9800]
        ids = ["10", "20", "30", "40", "50"]
        images = ["a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"]
        self.assertEqual(worst_rows(cosines, ids, images),
                         [(0.93, "40", "d.jpg"), (0.9455, "20", "b.jpg"), (0.98, "50", "e.jpg")])

    def test_fewer_rows_than_count_returns_all(self):
        from app_embed import worst_rows
        self.assertEqual(worst_rows([0.9, 0.5], ["2", "1"], ["b.jpg", "a.jpg"], count=3),
                         [(0.5, "1", "a.jpg"), (0.9, "2", "b.jpg")])

    def test_ties_on_cosine_ordered_by_row_id(self):
        from app_embed import worst_rows
        result = worst_rows([0.9, 0.9, 0.9], ["1002", "1001", "1003"],
                            ["x.jpg", "y.jpg", "z.jpg"], count=3)
        self.assertEqual(result, [(0.9, "1001", "y.jpg"), (0.9, "1002", "x.jpg"), (0.9, "1003", "z.jpg")])

    def test_input_order_does_not_change_result(self):
        from app_embed import worst_rows
        cosines = [0.97, 0.92, 0.99, 0.93]
        ids = ["4", "1", "3", "2"]
        images = ["d.jpg", "a.jpg", "c.jpg", "b.jpg"]
        forward = worst_rows(cosines, ids, images, count=2)
        backward = worst_rows(cosines[::-1], ids[::-1], images[::-1], count=2)
        self.assertEqual(forward, backward)


class CatalogStampTests(unittest.TestCase):
    """When the catalog's own vectors were computed, read from its stamp sources and never from a file mtime."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def sidecar(self, text):
        (self.root / "embedded-at.json").write_text(text)

    def test_run_start_sidecar_wins(self):
        from app_embed import catalog_stamp
        self.sidecar('{"runStart": "2026-11-19T23:43:58Z"}')
        stamp, source = catalog_stamp(self.root, {"generatedAt": "2026-01-01T00:00:00Z"})
        self.assertEqual(source, "embedded-at.json")
        self.assertEqual(stamp, datetime(2026, 11, 19, 23, 43, 58, tzinfo=timezone.utc).timestamp())

    def test_generated_at_alone_with_an_offset(self):
        from app_embed import catalog_stamp
        stamp, source = catalog_stamp(self.root, {"generatedAt": "2026-11-19T12:00:00+02:00"})
        self.assertEqual((source, stamp),
                         ("index.generatedAt", datetime(2026, 11, 19, 10, 0, 0, tzinfo=timezone.utc).timestamp()))

    def test_unusable_sidecar_falls_back_to_generated_at(self):
        from app_embed import catalog_stamp
        index = {"generatedAt": "2026-11-19T10:00:00Z"}
        expected = (datetime(2026, 11, 19, 10, 0, 0, tzinfo=timezone.utc).timestamp(), "index.generatedAt")
        for text in ("", "not json", "[]", "{}", '{"runStart": 1763581438}', '{"runStart": "yesterday"}'):
            with self.subTest(sidecar=text):
                self.sidecar(text)
                self.assertEqual(catalog_stamp(self.root, index), expected)

    def test_no_usable_source_gives_no_stamp(self):
        from app_embed import catalog_stamp
        self.assertEqual(catalog_stamp(self.root, {}), (None, "no stamp"))
        self.sidecar('{"runStart": "yesterday"}')
        self.assertEqual(catalog_stamp(self.root, {"generatedAt": "long ago"}), (None, "no stamp"))


class ReplacedRowsLeaveTheSampleTests(unittest.TestCase):
    """A picture newer than the catalog stamp leaves the parity sample and is re-embedded instead."""

    STAMP = 1000000.0
    OLD = 999000.0
    NEW = 1000001.0

    def setUp(self):
        from app_embed import image_key
        self.image_key = image_key
        self.rows = app_rows(40)
        self.vectors = stored_vectors(40)
        self.mtimes = {face(i): self.OLD for i in range(40)}

    def parity(self, embed_rows=matching_fresh):
        from app_embed import parity_step
        return parity_step(self.rows, self.vectors, set(), set(), self.image_key, self.mtimes.get, self.STAMP,
                           embed_rows, already_unit)

    def refresh(self):
        from app_embed import refresh_indices
        return refresh_indices(self.rows, self.vectors, set(), set(), self.image_key, self.mtimes.get, self.STAMP)

    def test_replaced_picture_is_skipped_and_refreshed(self):
        self.mtimes[face(7)] = self.NEW
        code, lines, pick, skipped = self.parity()
        self.assertEqual((code, skipped), (0, [7]))
        self.assertEqual(self.refresh(), [7])
        self.assertNotIn(7, pick)

    def test_the_sample_keeps_todays_unchanged_rows_and_tops_up_from_the_rest(self):
        changed = [7, 13, 21]
        for i in changed:
            self.mtimes[face(i)] = self.NEW
        today = random.Random(29).sample(list(range(40)), 30)
        kept = [i for i in today if i not in changed]
        code, _, pick, skipped = self.parity()
        self.assertEqual((code, skipped), (0, changed))
        self.assertEqual(len(pick), 30)
        self.assertEqual(set(pick) & set(changed), set())
        self.assertEqual([i for i in pick if i in set(kept)], kept)
        top_up = [i for i in pick if i not in set(today)]
        self.assertEqual(len(top_up), 30 - len(kept))
        self.assertTrue(set(top_up) <= set(range(40)) - set(today) - set(changed))

    def test_an_unchanged_failure_of_todays_draw_is_still_compared_and_fails(self):
        today = random.Random(29).sample(list(range(40)), 30)
        replaced, failing = today[0], today[1]
        self.mtimes[face(replaced)] = self.NEW
        code, lines, pick, skipped = self.parity(embed_rows=fresh_with_one_failure(failing))
        out = [text for stream, text in lines if stream == "stdout"]
        self.assertEqual((code, skipped, len(pick)), (2, [replaced], 30))
        self.assertIn(failing, pick)
        self.assertNotIn(replaced, pick)
        self.assertEqual(out[1], "parity below 0.995: 1 of 30")
        self.assertEqual(out[2], f"parity row id={self.rows[failing]['id']} cos=0.000000 image={face(failing)}")

    def test_no_stamp_or_a_stamp_after_every_picture_keeps_todays_draw(self):
        from app_embed import parity_step
        expected = random.Random(29).sample(list(range(40)), 30)
        for stamp in (None, self.NEW):
            with self.subTest(stamp=stamp):
                code, lines, pick, skipped = parity_step(self.rows, self.vectors, set(), set(), self.image_key,
                                                         self.mtimes.get, stamp, matching_fresh, already_unit)
                out = [text for stream, text in lines if stream == "stdout"]
                self.assertEqual((code, skipped, pick), (0, [], expected))
                self.assertIn("parity skipped 0 changed rows", out)

    def test_a_stamp_that_skips_rows_still_samples_thirty_and_is_repeatable(self):
        for i in range(6):
            self.mtimes[face(i)] = self.NEW
        code, _, pick, skipped = self.parity()
        self.assertEqual((code, skipped), (0, list(range(6))))
        self.assertEqual(len(pick), 30)
        self.assertEqual(len(set(pick)), 30)
        self.assertEqual(set(pick) & set(range(6)), set())
        self.assertEqual(self.parity()[2], pick)

    def test_picture_as_old_as_the_stamp_is_still_compared(self):
        self.mtimes[face(3)] = self.STAMP
        code, _, pick, skipped = self.parity()
        self.assertEqual((code, skipped), (0, []))
        self.assertEqual(pick, random.Random(29).sample(list(range(40)), 30))

    def test_healthy_run_names_no_skipped_row_and_states_the_rule(self):
        code, lines, pick, skipped = self.parity()
        out = [text for stream, text in lines if stream == "stdout"]
        self.assertEqual((code, skipped, len(pick)), (0, [], 30))
        self.assertIn("parity skipped 0 changed rows", out)
        stamp_line = ("parity stamp none; a row is skipped only when its image file is newer than the stamp,"
                      " an image replaced with its old modification time kept is still compared"
                      " and may still fail")
        self.assertEqual(out[-1], stamp_line)

    def test_at_most_ten_skipped_row_ids_are_named(self):
        from app_embed import parity_step
        rows, vectors = app_rows(60), stored_vectors(60)
        mtimes = {face(i): (self.NEW if i < 12 else self.OLD) for i in range(60)}
        code, lines, pick, skipped = parity_step(rows, vectors, set(), set(), self.image_key, mtimes.get, self.STAMP,
                                                 matching_fresh, already_unit)
        out = [text for stream, text in lines if stream == "stdout"]
        self.assertEqual((code, skipped, len(pick)), (0, list(range(12)), 30))
        self.assertIn("parity skipped 12 changed rows: 0 2 4 6 8 10 12 14 16 18", out)


class PerturbedEmbedderFailsTests(unittest.TestCase):
    """Rows whose picture has not changed are still compared, so a drifted embedder cannot pass unnoticed."""

    def test_fresh_vectors_that_do_not_match_still_return_code_two(self):
        from app_embed import image_key, parity_step
        rows, vectors = app_rows(40), stored_vectors(40)
        mtimes = {face(i): 1000.0 for i in range(40)}
        code, lines, pick, skipped = parity_step(rows, vectors, set(), set(), image_key, mtimes.get, 2000.0,
                                                 perturbed_fresh, already_unit)
        out = [text for stream, text in lines if stream == "stdout"]
        self.assertEqual((code, skipped, len(pick)), (2, [], 30))
        self.assertEqual(out[0], "parity n=30 min=0.000000")
        self.assertIn("parity below 0.995: 30 of 30", out)
        self.assertEqual(sum(1 for text in out if text.startswith("parity row id=")), 3)


class CannotGoQuietTests(unittest.TestCase):
    """Skipping stale rows may never leave the check comparing too little and passing silently."""

    STAMP = 1000000.0
    ROWS = 200

    def catalog(self, comparable, changed):
        """`comparable` rows hold a vector and a picture, `changed` of them newer than STAMP; the rest hold zeros."""
        rows, vectors = app_rows(self.ROWS), stored_vectors(self.ROWS)
        for i in range(comparable, self.ROWS):
            vectors[i] = 0
        mtimes = {face(i): self.STAMP + (1 if i < changed else -1) for i in range(comparable)}
        return rows, vectors, mtimes

    def assert_refused(self, comparable, changed, message):
        from app_embed import image_key, parity_step
        rows, vectors, mtimes = self.catalog(comparable, changed)
        code, lines, pick, skipped = parity_step(rows, vectors, set(), set(), image_key, mtimes.get, self.STAMP,
                                                 matching_fresh, already_unit)
        self.assertEqual((code, lines), (3, [("stderr", message)]))
        self.assertEqual((pick, len(skipped)), ([], changed))

    def test_too_few_unchanged_rows_left_after_skipping(self):
        # 15 skipped of 200 rows is under the 20 % limit, so only the 30-unchanged-rows floor can refuse here.
        self.assert_refused(40, 15, "parity: not enough unchanged rows: 25 eligible, 15 skipped")

    def test_too_many_rows_skipped_while_thirty_unchanged_remain(self):
        # 45 skipped is over 20 % of 200 rows, and 55 unchanged rows remain, so only the fraction can refuse here.
        self.assert_refused(100, 45, "parity: not enough unchanged rows: 55 eligible, 45 skipped")

    def test_too_few_comparable_rows_keeps_todays_refusal(self):
        from app_embed import image_key, parity_step
        rows, vectors, mtimes = self.catalog(20, 0)
        code, lines, pick, skipped = parity_step(rows, vectors, set(), set(), image_key, mtimes.get, self.STAMP,
                                                 matching_fresh, already_unit)
        self.assertEqual((code, lines), (2, [("stderr", "not enough parity rows")]))
        self.assertEqual((pick, skipped), ([], []))


class NothingChangedMeansNothingDifferentTests(unittest.TestCase):
    """With no picture newer than the stamp the draw must be exactly the one today's rule made."""

    def test_the_sample_matches_the_draw_of_the_list_before_the_stamp_rule(self):
        from app_embed import image_key, parity_step
        count = 210
        rows, vectors = app_rows(count), stored_vectors(count)
        for i in range(5, 60, 7):
            vectors[i] = 0
        noimage = {rows[i]["id"] for i in range(3, count, 11)}
        audit = {face(i) for i in range(7, count, 13)}
        missing = {face(i) for i in range(9, count, 17)}
        mtimes = {face(i): 500.0 for i in range(count) if face(i) not in missing}
        # the list drawn before the stamp rule
        old_eligible = [i for i, row in enumerate(rows)
                        if row["id"] not in noimage and np.any(vectors[i])
                        and image_key(row.get("image")) not in audit and image_key(row.get("image"))
                        and mtimes.get(image_key(row.get("image"))) is not None]
        code, lines, pick, skipped = parity_step(rows, vectors, noimage, audit, image_key, mtimes.get, 1000.0,
                                                 matching_fresh, already_unit)
        self.assertGreaterEqual(len(old_eligible), 30)
        self.assertEqual((code, skipped), (0, []))
        self.assertEqual(pick, random.Random(29).sample(old_eligible, 30))


REVISION = {
    "catalogs": [{"id": cid, "cards": {"path": f"{cid}/cards.json", "sha256": f"sha-{cid}"},
                  "embeddings": {"path": f"{cid}/vectors.f16"}}
                 for cid in ("pokemon_western", "pokemon_japanese", "pokemon_chinese", "magic_all",
                             "onepiece_all")]}


class TargetSelectionTests(unittest.TestCase):
    """Which catalogs a run updates: --targets, or the three ids it started with."""

    def test_no_new_flag_still_selects_todays_three_catalogs(self):
        self.assertEqual(TARGETS, ("pokemon_western", "pokemon_japanese", "pokemon_chinese"))
        self.assertEqual(select_targets(REVISION, list(TARGETS), set()),
                         [("pokemon_western", False), ("pokemon_japanese", False), ("pokemon_chinese", False)])

    def test_all_selects_every_catalog_the_revision_lists(self):
        self.assertEqual([cid for cid, _ in select_targets(REVISION, "all", set())],
                         ["pokemon_western", "pokemon_japanese", "pokemon_chinese", "magic_all", "onepiece_all"])

    def test_an_explicit_list_keeps_the_order_of_the_revision(self):
        self.assertEqual(select_targets(REVISION, ["onepiece_all", "pokemon_western"], set()),
                         [("pokemon_western", False), ("onepiece_all", False)])

    def test_an_id_the_revision_does_not_list_names_that_id(self):
        with self.assertRaisesRegex(ValueError, "pokemon_korean") as raised:
            select_targets(REVISION, ["magic_all", "pokemon_korean"], set())
        self.assertIn("pokemon_korean", str(raised.exception))

    def test_a_pinned_catalog_is_reported_pinned_and_not_selected(self):
        targets = select_targets(REVISION, "all", {"sha-magic_all"})
        self.assertEqual([cid for cid, pinned in targets if pinned], ["magic_all"])
        self.assertEqual([cid for cid, pinned in targets if not pinned],
                         ["pokemon_western", "pokemon_japanese", "pokemon_chinese", "onepiece_all"])


class ParityVerdictTests(unittest.TestCase):
    """One verdict per catalog, from the codes the check already returned."""

    def test_a_row_that_matches_is_a_pass(self):
        self.assertEqual(parity_verdict(0, [7, 13]), "pass")

    def test_a_catalog_too_small_for_the_sample_is_insufficient(self):
        self.assertEqual(parity_verdict(2, []), "insufficient")

    def test_a_bulk_change_too_large_to_sample_is_refused(self):
        self.assertEqual(parity_verdict(3, []), "refused")

    def test_a_drawn_sample_under_the_threshold_is_a_fail(self):
        self.assertEqual(parity_verdict(2, list(range(30))), "fail")

    def check(self, count, embed_rows, stamp=1000.0):
        """A parity check of a catalog of `count` rows whose pictures are all older than the stamp."""
        rows, vectors = app_rows(count), stored_vectors(count)
        mtimes = {face(i): 900.0 for i in range(count)}
        return parity_check(rows, vectors, set(), set(), image_key, mtimes.get, stamp, embed_rows, already_unit)

    def test_a_clean_catalog_checks_passes_and_reports_its_worst_rows(self):
        code, lines, pick, skipped, minimum, ranked = self.check(40, matching_fresh)
        self.assertEqual(parity_verdict(code, pick), "pass")
        self.assertEqual((skipped, minimum), ([], 1.0))
        self.assertEqual([cos for cos, _, _ in ranked], [1.0, 1.0, 1.0])

    def test_a_drifted_embedding_fails_the_catalog(self):
        code, lines, pick, skipped, minimum, ranked = self.check(40, perturbed_fresh)
        self.assertEqual((code, parity_verdict(code, pick), minimum), (2, "fail", 0.0))
        self.assertEqual(len(pick), 30)

    def test_a_catalog_too_small_to_check_is_insufficient_and_names_no_rows(self):
        code, lines, pick, skipped, minimum, ranked = self.check(10, matching_fresh)
        self.assertEqual((code, parity_verdict(code, pick)), (2, "insufficient"))
        self.assertEqual((pick, minimum, ranked), ([], None, []))


class FailingCatalogsWriteNothingTests(unittest.TestCase):
    """A catalog whose parity failed contributes no vector to the run; the others keep theirs."""

    def setUp(self):
        self.faceless = {"catalog": "magic_all", "id": "12", "append": {"id": "12", "image": ""}, "vector": None}
        self.replaced = {"catalog": "magic_all", "id": "10", "image": PREFIX + "magic/10_numel.jpg"}
        self.record = self.replaced, Path("magic/10_numel.jpg")

    def test_a_passing_and_an_insufficient_catalog_write_both_lists(self):
        for verdict in ("pass", "insufficient"):
            with self.subTest(verdict=verdict):
                self.assertEqual(catalog_output(verdict, [self.faceless], [self.record]),
                                 ([self.faceless], [self.record]))

    def test_a_failing_catalog_writes_nothing(self):
        self.assertEqual(catalog_output("fail", [self.faceless], [self.record]), ([], []))

    def test_a_refused_or_errored_catalog_writes_nothing_either(self):
        for verdict in ("refused", "error"):
            with self.subTest(verdict=verdict):
                self.assertEqual(catalog_output(verdict, [self.faceless], [self.record]), ([], []))

    def test_the_other_catalogs_keep_their_rows(self):
        failing = {"catalog": "magic_all", "id": "20"}, Path("magic/20_numel.jpg")
        healthy = {"catalog": "onepiece_all", "id": "22"}, Path("onepiece/22_luffy.jpg")
        embedded = [record for records in (catalog_output("fail", [], [failing])[1],
                                           catalog_output("pass", [], [healthy])[1]) for record, _ in records]
        self.assertEqual(embedded, [healthy[0]])


class ModelToolsStayLazyTests(unittest.TestCase):
    """The checked logic is testable because the embedding tools load inside main, not at import."""

    def test_import_needs_neither_onnxruntime_nor_card_cnn(self):
        blocked = ("onnxruntime", "card_cnn")
        real_import = builtins.__import__

        def guard(name, *args, **kwargs):
            if name.split(".")[0] in blocked:
                raise ImportError(f"{name} is not installed")
            return real_import(name, *args, **kwargs)

        builtins.__import__ = guard
        try:
            importlib.reload(app_embed)
        finally:
            builtins.__import__ = real_import
        for name in blocked:
            self.assertNotIn(name, sys.modules)
        self.assertTrue(callable(app_embed.parity_step))


class FaceIndexTests(unittest.TestCase):
    """Other games keep their faces under <objects>/<game>/..., and a key must lead back to that file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = Path(self.tmp.name)

    def face(self, *parts):
        """A face file at these --objects-relative parts, returned as the key the index should hold."""
        path = self.objects.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"face")
        return "/".join(parts)

    def test_a_face_of_a_game_folder_is_keyed_by_its_ct_id(self):
        key = self.face("magic", "6123_shock.jpg")
        self.assertEqual(build_faces(self.objects), {6123: [key]})

    def test_derivative_paths_are_never_faces(self):
        kept = self.face("onepiece", "77_luffy.jpg")
        for parts in (("previews", "88_preview.jpg"),
                      ("magic", "previews", "89_nested.png"),
                      ("tcgdex", "90_scan.png"),
                      ("figure-masks", "91_mask.png"),
                      ("figure-masks-clean", "92_mask.png"),
                      ("expansions", "93_set.png"),
                      ("artist-profiles", "94_portrait.png"),
                      ("poko-video", "95_clip.jpg"),
                      ("pokemon", "96_card_homepage.jpg"),
                      ("97_homepage.png"),
                      ("magic", "card.jpg"),
                      ("magic", "98_card.gif"),
                      ("magic", "99_card")):
            self.face(*parts)
        self.assertEqual(build_faces(self.objects), {77: [kept]})

    def test_the_format_preference_of_the_list_before_is_kept(self):
        for name in ("300_webp.webp", "300_png.png", "300_jpg.jpg", "300_jpeg.jpeg", "300_other.jpg"):
            self.face("magic", name)
        self.assertEqual(build_faces(self.objects),
                         {300: ["magic/300_jpg.jpg", "magic/300_other.jpg", "magic/300_jpeg.jpeg",
                                "magic/300_png.png", "magic/300_webp.webp"]})

    def test_the_top_level_face_wins_over_the_game_folder_one(self):
        top = self.face("456_dugtrio.jpg")
        nested = self.face("magic", "456_dugtrio.jpg")
        self.assertEqual(build_faces(self.objects)[456], [top, nested])

    def test_a_top_level_face_wins_over_a_deeper_file_of_a_better_format(self):
        # Only top-level files were read before, so a game folder's copy may not outrank the one it saw.
        top = self.face("457_porygon.png")
        nested = self.face("magic", "457_porygon.jpg")
        self.assertEqual(build_faces(self.objects)[457], [top, nested])

    def test_a_nested_key_resolves_back_to_its_file_and_its_url(self):
        key = self.face("yugioh", "second-set", "789_card.png")
        self.assertEqual(build_faces(self.objects)[789], [key])
        self.assertTrue((self.objects / key).is_file())
        self.assertEqual(image_key(PREFIX + key), key)


class ReportDocumentTests(unittest.TestCase):
    """--report: one entry per target catalog, in the order the revision lists them."""

    def entries(self):
        """A run of two catalogs: one checked and embedded, one held back by a pack manifest."""
        counts = {"replaced": 3, "appended": 1, "no_image_appended": 0, "refreshed": 1}
        return [("magic_all", report_entry("pass", 0.999812, [(0.999812, "10", "magic/10_numel.jpg")], 2, counts)),
                ("onepiece_all", report_entry("pinned", None, [], 0, {"pinned": True}))]

    def test_the_document_of_a_two_catalog_run(self):
        self.assertEqual(report_document(self.entries()), {"catalogs": {
            "magic_all": {"verdict": "pass", "min_cosine": 0.999812, "skipped": 2,
                          "worst": [["10", "magic/10_numel.jpg", 0.999812]],
                          "counts": {"replaced": 3, "appended": 1, "no_image_appended": 0, "refreshed": 1}},
            "onepiece_all": {"verdict": "pinned", "min_cosine": None, "skipped": 0, "worst": [],
                             "counts": {"pinned": True}}}})

    def test_the_catalogs_keep_the_order_of_the_revision(self):
        self.assertEqual(list(report_document(self.entries())["catalogs"]), ["magic_all", "onepiece_all"])

    def test_a_catalog_the_check_never_drew_names_no_rows_and_no_cosine(self):
        entry = report_entry("insufficient", None, [], 41, {"replaced": 0})
        self.assertEqual(list(entry), ["verdict", "min_cosine", "worst", "skipped", "counts"])
        self.assertEqual((entry["min_cosine"], entry["worst"], entry["skipped"]), (None, [], 41))

    def test_the_document_is_json_as_it_is_written(self):
        written = json.loads(json.dumps(report_document(self.entries())))
        self.assertEqual(written["catalogs"]["magic_all"]["verdict"], "pass")


class CatalogPendingTests(unittest.TestCase):
    """The records the run writes: a row whose face was found, a picture replaced, a card added."""

    STAMP = 1000000.0

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = Path(self.tmp.name)
        self.audit = {"magic/20_audited.jpg"}
        self.face("magic/5_a.jpg", self.STAMP - 1)
        self.face("magic/4_numel.jpg", self.STAMP - 1)
        self.face("magic/15_new.jpg", self.STAMP + 1)
        self.face("magic/20_audited.jpg", self.STAMP - 1)
        self.face("magic/21_lil.jpg", self.STAMP - 1)
        self.cat = {"id": "magic_all", "noImagePublicIDs": ["40"]}
        self.rows = [{"id": "10", "image": PREFIX + "magic/5_a.jpg"},
                     {"id": "8", "image": ""},
                     {"id": "30", "image": PREFIX + "magic/15_new.jpg"},
                     {"id": "40", "image": ""}]
        self.vectors = stored_vectors(4)
        self.vectors[[1, 3]] = 0
        self.faces = build_faces(self.objects)
        self.meta = [{"ct_id": 21, "catalogs": ["magic_all"], "name": "Lil", "n": "1", "set": "Alpha"},
                     {"ct_id": 22, "catalogs": ["magic_all"], "name": "Gustaph"}]

    def face(self, key, mtime):
        path = self.objects / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"face")
        os.utime(path, (mtime, mtime))

    def mtime_of(self, key):
        path = self.objects / key
        return path.stat().st_mtime if path.is_file() else None

    def records(self, verdict="pass"):
        no_image, pending, counts = catalog_pending("magic_all", self.cat, self.rows, self.vectors, self.faces,
                                                    self.meta, self.audit, self.objects, self.STAMP, image_key,
                                                    self.mtime_of)
        return catalog_output(verdict, no_image, pending), counts

    def test_a_zeroed_row_finds_its_face_in_its_game_folder(self):
        (_, to_embed), counts = self.records()
        self.assertEqual(to_embed[0], ({"catalog": "magic_all", "id": "8", "image": PREFIX + "magic/4_numel.jpg"},
                                       self.objects / "magic/4_numel.jpg"))
        self.assertEqual(counts["replaced"], 1)

    def test_a_picture_newer_than_the_stamp_is_queued_again(self):
        (_, to_embed), counts = self.records()
        self.assertIn("magic/15_new.jpg", [str(path.relative_to(self.objects)) for _, path in to_embed])
        self.assertEqual(counts["refreshed"], 1)

    def test_an_audited_face_is_not_queued(self):
        (_, to_embed), _ = self.records()
        self.assertNotIn("40", [record["id"] for record, _ in to_embed])

    def test_a_new_card_without_a_face_is_written_without_a_vector(self):
        (to_write, _), counts = self.records()
        self.assertEqual(to_write, [{"catalog": "magic_all", "id": "44",
                                     "append": {"id": "44", "name": "Gustaph", "number": None, "set": None,
                                                "image": ""}, "vector": None}])
        self.assertEqual(counts, {"replaced": 1, "appended": 2, "no_image_appended": 1, "refreshed": 1})

    def test_a_failing_catalog_holds_back_every_record_it_built(self):
        (to_write, to_embed), counts = self.records("fail")
        self.assertEqual((to_write, to_embed), ([], []))
        self.assertEqual(counts["appended"], 2)


class StrictReportNumbersTests(unittest.TestCase):
    """A cosine the model did not mean has to leave the report as null, never as a NaN literal."""

    def test_non_finite_cosines_are_ranked_first_then_ascending_by_id(self):
        cosines = [0.9, float("nan"), 0.4, float("inf"), 0.4]
        ranked = worst_rows(cosines, ["5", "7", "3", "9", "1"],
                            ["e.jpg", "g.jpg", "c.jpg", "i.jpg", "a.jpg"], count=5)
        self.assertEqual([(bool(np.isfinite(cos)), row_id) for cos, row_id, _ in ranked],
                         [(False, "7"), (False, "9"), (True, "1"), (True, "3"), (True, "5")])
        self.assertEqual([cos for cos, _, _ in ranked if np.isfinite(cos)], [0.4, 0.4, 0.9])

    def test_an_entry_holds_null_where_a_cosine_was_not_a_number(self):
        entry = report_entry("fail", float("nan"),
                             [(float("nan"), "7", "magic/7.jpg"), (0.9, "5", "magic/5.jpg")], 3, {})
        self.assertIsNone(entry["min_cosine"])
        self.assertEqual(entry["worst"], [["7", "magic/7.jpg", None], ["5", "magic/5.jpg", 0.9]])

    def test_the_written_document_needs_no_nan_extension_to_parse(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "report.json"
        write_report(path, [("magic_all", report_entry("fail", float("inf"), [], 0, {})),
                            ("onepiece_all", report_entry("pass", 0.999812, [], 0, {}))])
        parsed = json.loads(path.read_text(), parse_constant=lambda name: self.fail(f"names {name}"))
        self.assertIsNone(parsed["catalogs"]["magic_all"]["min_cosine"])
        self.assertEqual(parsed["catalogs"]["onepiece_all"]["min_cosine"], 0.999812)

    def test_the_report_is_renamed_onto_its_path_and_leaves_no_temporary(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "report.json"
        write_report(path, [("magic_all", report_entry("pass", 1.0, [], 0, {}))])
        write_report(path, [("magic_all", report_entry("fail", 0.5, [], 0, {}))])
        self.assertEqual(json.loads(path.read_text())["catalogs"]["magic_all"]["verdict"], "fail")
        self.assertEqual([file.name for file in path.parent.iterdir()], ["report.json"])
class ReportPathTests(unittest.TestCase):
    """--report is checked where a mistake still costs the run nothing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_a_missing_directory_is_named(self):
        with self.assertRaisesRegex(ValueError, "no-such-dir"):
            check_report_path(self.root / "no-such-dir" / "report.json")

    def test_a_directory_that_is_not_writable_is_named(self):
        with patch("app_embed.os.access", return_value=False):
            with self.assertRaisesRegex(ValueError, "not writable"):
                check_report_path(self.root / "report.json")

    def test_a_writable_directory_passes(self):
        self.assertIsNone(check_report_path(self.root / "report.json"))
class FaceNameTests(unittest.TestCase):
    """Only a stem ending in _homepage names a homepage, and only ASCII digits name a ct_id."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.objects = Path(self.tmp.name) / "objects"
        self.objects.mkdir()

    def indexed(self, *names):
        """The objects-relative keys of face files named these, so a name the index refuses shows as absent."""
        magic = self.objects / "magic"
        magic.mkdir(parents=True, exist_ok=True)
        for name in names:
            (magic / name).write_bytes(b"face")
        return sorted(key for keys in build_faces(self.objects).values() for key in keys)

    def test_homepage_as_a_substring_is_still_a_face(self):
        self.assertEqual(self.indexed("500_homepage_card.jpg"), ["magic/500_homepage_card.jpg"])

    def test_a_name_that_ends_in_homepage_is_not(self):
        self.assertEqual(self.indexed("501_homepage.jpg", "502_homepage.png"), [])

    def test_a_name_of_non_ascii_digits_is_ignored_rather_than_raising(self):
        self.assertEqual(self.indexed("٣_three.jpg", "⁴_four.jpg", "5_card.jpg"), ["magic/5_card.jpg"])
class TargetArgumentTests(unittest.TestCase):
    """--targets as the parser hands it to the run, before the model is worth a byte."""

    def test_no_flag_selects_todays_three_ids_as_the_default(self):
        args = argument_parser().parse_args(["--catalogs", "c", "--objects", "o", "--audit", "a",
                                            "--cardmeta", "m", "--out", "out"])
        self.assertIsNone(args.targets)
        self.assertEqual(parse_targets(args.targets), (list(TARGETS), True))

    def test_all_and_a_list_of_ids_are_named_explicitly(self):
        self.assertEqual(parse_targets(" all "), ("all", False))
        self.assertEqual(parse_targets("magic_all, onepiece_all ,"), (["magic_all", "onepiece_all"], False))

    def test_a_selection_naming_no_catalog_is_an_error(self):
        for text in ("", ",", " , "):
            with self.subTest(targets=text):
                with self.assertRaisesRegex(ValueError, "no catalog"):
                    parse_targets(text)

    def test_a_default_id_the_revision_lacks_is_absent_while_a_named_one_is_an_error(self):
        listed = {cat["id"]: cat for cat in REVISION["catalogs"]}
        self.assertEqual(wanted_ids(listed, ["magic_all", "pokemon_korean"], default=True),
                         (["magic_all"], ["pokemon_korean"]))
        with self.assertRaisesRegex(ValueError, "pokemon_korean"):
            wanted_ids(listed, ["magic_all", "pokemon_korean"])

    def test_all_of_a_revision_absents_nothing(self):
        listed = {cat["id"]: cat for cat in REVISION["catalogs"]}
        self.assertEqual(wanted_ids(listed, "all"), ([cat["id"] for cat in REVISION["catalogs"]], []))
class RunTests(unittest.TestCase):
    """Whole runs over a temp revision with a fake embedder: one catalog's failure never reaches the others."""

    ROWS = 60
    STAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalogs, self.objects = self.root / "catalogs", self.root / "objects"
        (self.catalogs / "packs").mkdir(parents=True)
        self.audit, self.cardmeta = self.root / "audit.jsonl", self.root / "cardmeta.jsonl"
        self.audit.write_text("")
        self.cardmeta.write_text("")
        self.out = self.root / "out.jsonl"
        self.report = self.root / "report.json"
        self.index = {"catalogs": [], "generatedAt": f"{self.STAMP:%Y-%m-%dT%H:%M:%SZ}"}

    def catalog(self, cid, changed=0, wrong_vectors=False):
        """A catalog of ROWS rows in the revision, `changed` pictures newer than its stamp.

        The two rows a third into the catalog hold no vector but do hold a picture, so the run has records of
        its own to write; they stay past the newest picture a test marks as replaced.
        """
        folder = self.objects / cid
        folder.mkdir(parents=True)
        faceless = [self.ROWS // 3, self.ROWS // 3 + 2]
        vectors = stored_vectors(self.ROWS)
        vectors[faceless] = 0
        rows = []
        for i in range(self.ROWS):
            path = folder / f"{2 * i}_card.jpg"
            path.write_bytes(b"face")
            when = self.STAMP.timestamp() - 60
            if i < changed:
                when = (self.STAMP + timedelta(hours=1)).timestamp()
            os.utime(path, (when, when))
            rows.append({"id": str(2 * i), "image": PREFIX + f"{cid}/{2 * i}_card.jpg"})
        (self.catalogs / cid).mkdir()
        (self.catalogs / cid / "cards.json").write_text(json.dumps(
            {"fields": ["id", "image"], "rows": [[row["id"], row["image"]] for row in rows]}))
        blob = vectors[:-1] if wrong_vectors else vectors
        (self.catalogs / cid / "vectors.f16").write_bytes(np.asarray(blob, dtype="<f2").tobytes())
        self.index["catalogs"].append({"id": cid, "cards": {"path": f"{cid}/cards.json", "sha256": f"sha-{cid}"},
                                       "embeddings": {"path": f"{cid}/vectors.f16"}})

    def new_card(self, cid, ct_id, image=None):
        """A CardTrader card newer than the catalog's newest, faceless unless it names its own picture."""
        card = {"ct_id": ct_id, "catalogs": [cid], "name": f"Card {ct_id}"}
        if image is not None:
            face = self.objects / image
            face.parent.mkdir(parents=True, exist_ok=True)
            face.write_bytes(b"face")
            card["image"] = PREFIX + image
        with self.cardmeta.open("a") as meta:
            meta.write(json.dumps(card) + "\n")

    def embed(self, drifting=(), raising=()):
        """e1 for the pictures of `drifting` catalogs, e0 for every other file, an error for `raising` ones."""
        def embedder(paths):
            for path in paths:
                if path.name in raising:
                    raise OSError(f"cannot read {path.name}")
            vectors = np.tile(np.eye(128, dtype=np.float32)[0], (len(paths), 1))
            for at, path in enumerate(paths):
                if path.parent.name in drifting:
                    vectors[at] = np.eye(128, dtype=np.float32)[1]
            return vectors
        return embedder

    def arguments(self, targets=None):
        """The run's flags over the revision built so far, its index.json written last."""
        (self.catalogs / "index.json").write_text(json.dumps(self.index))
        argv = ["--catalogs", str(self.catalogs), "--objects", str(self.objects), "--audit", str(self.audit),
                "--cardmeta", str(self.cardmeta), "--out", str(self.out), "--report", str(self.report)]
        return argument_parser().parse_args(argv if targets is None else argv + ["--targets", targets])

    def drive(self, args, embed):
        """run() with all of its output captured, so a test reads the verdicts and the lines in their order."""
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            status = run(args, embed)
        return status, printed.getvalue().splitlines(), json.loads(self.report.read_text())["catalogs"]

    def written(self):
        return [json.loads(line) for line in self.out.read_text().splitlines()]

    def test_a_healthy_run_writes_every_catalog_and_exits_zero(self):
        self.catalog("magic_all")
        self.catalog("onepiece_all")
        self.new_card("magic_all", 71)
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"), self.embed())
        self.assertEqual([entry["verdict"] for entry in report.values()], ["pass", "pass"])
        self.assertEqual(status, 0)
        self.assertEqual({record["catalog"] for record in self.written()}, {"magic_all", "onepiece_all"})
        faceless = [record for record in self.written() if record["id"] == "142"]
        self.assertEqual([(record["catalog"], record["vector"]) for record in faceless], [("magic_all", None)])
        self.assertTrue(all(len(record["vector"]) == 128 for record in self.written() if record["vector"]))
        self.assertEqual(lines[-1], json.dumps({cid: report[cid]["counts"] for cid in report}))

    def test_the_first_catalog_failing_parity_leaves_the_second_whole(self):
        self.catalog("magic_all")
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"),
                                           self.embed(drifting=("magic_all",)))
        self.assertEqual(status, 4)
        self.assertEqual([(report[cid]["verdict"], report[cid]["min_cosine"]) for cid in report],
                         [("fail", 0.0), ("pass", 1.0)])
        self.assertEqual([record["catalog"] for record in self.written()], ["onepiece_all"] * 2)
        self.assertEqual(len(report["magic_all"]["worst"]), 3)

    def test_a_catalog_of_too_few_rows_is_insufficient_and_still_written(self):
        self.ROWS = 10
        self.catalog("magic_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all"), self.embed())
        self.assertEqual((status, report["magic_all"]["verdict"]), (0, "insufficient"))
        self.assertEqual(report["magic_all"]["min_cosine"], None)
        self.assertEqual([record["catalog"] for record in self.written()], ["magic_all"] * 2)

    def test_a_catalog_with_no_rows_is_an_error_and_writes_nothing(self):
        # A revision that holds no row for a catalog was never vectorised, so it is an error, not a small catalog.
        self.catalog("magic_all")
        (self.catalogs / "empty_all").mkdir()
        (self.catalogs / "empty_all" / "cards.json").write_text(
            json.dumps({"fields": ["id", "image"], "rows": []}))
        self.index["catalogs"].append({"id": "empty_all",
                                       "cards": {"path": "empty_all/cards.json", "sha256": "sha-empty_all"},
                                       "embeddings": {"path": "empty_all/vectors.f16"}})
        status, lines, report = self.drive(self.arguments(targets="magic_all,empty_all"), self.embed())
        self.assertEqual((status, report["empty_all"]["verdict"]), (4, "error"))
        self.assertIn("no rows", report["empty_all"]["error"])
        self.assertEqual(report["empty_all"]["counts"], {})
        self.assertEqual(report["magic_all"]["verdict"], "pass")
        self.assertEqual([record["catalog"] for record in self.written()], ["magic_all"] * 2)
        self.assertIn("catalog empty_all verdict=error", lines)

    def test_a_bulk_change_of_two_fifths_of_the_rows_is_named_and_written(self):
        # 24 of 60 rows are newer than the stamp and the two rows holding no vector are among them, so 22 are
        # skipped and 36 unchanged ones are left for the sample: parity passes and the changed rows are written.
        self.catalog("magic_all", changed=24)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"), self.embed())
        entry = report["magic_all"]
        self.assertEqual((status, entry["verdict"], entry["skipped"]), (0, "pass", 22))
        self.assertIs(entry["bulk_change"], True)
        self.assertIs(report["onepiece_all"]["bulk_change"], False)
        named = lines.index("catalog magic_all bulk change: 22 of 60 rows")
        self.assertLess(named, lines.index("catalog magic_all verdict=pass"))
        written = {record["id"] for record in self.written() if record["catalog"] == "magic_all"}
        self.assertEqual(written, {str(2 * i) for i in range(24)})

    def test_a_bulk_change_whose_parity_fails_is_a_fail_and_writes_nothing(self):
        self.catalog("magic_all", changed=24)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"),
                                          self.embed(drifting=("magic_all",)))
        entry = report["magic_all"]
        self.assertEqual((status, entry["verdict"], entry["min_cosine"]), (4, "fail", 0.0))
        self.assertIs(entry["bulk_change"], False)
        self.assertEqual(report["onepiece_all"]["verdict"], "pass")
        self.assertEqual([record["catalog"] for record in self.written()], ["onepiece_all"] * 2)
        self.assertFalse([text for text in lines if "bulk change" in text])

    def test_a_bulk_change_of_every_row_is_refused_and_unwritten(self):
        # A stamp that leaves no unchanged row proves nothing, so the catalog is refused and writes nothing.
        self.catalog("magic_all", changed=self.ROWS)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"), self.embed())
        entry = report["magic_all"]
        self.assertEqual((status, entry["verdict"], entry["skipped"]), (4, "refused", 58))
        self.assertIs(entry["bulk_change"], False)
        self.assertEqual(report["onepiece_all"]["verdict"], "pass")
        self.assertEqual([record["catalog"] for record in self.written()], ["onepiece_all"] * 2)
        self.assertIn("catalog magic_all verdict=refused", lines)

    def test_a_change_of_a_few_rows_is_not_named_a_bulk_change(self):
        self.catalog("magic_all", changed=3)
        status, lines, report = self.drive(self.arguments(targets="magic_all"), self.embed())
        entry = report["magic_all"]
        self.assertEqual((status, entry["verdict"], entry["skipped"]), (0, "pass", 3))
        self.assertIs(entry["bulk_change"], False)
        self.assertFalse([text for text in lines if "bulk change" in text])

    def test_a_refused_catalog_is_refused_before_the_report_names_a_row(self):
        # 43 of 60 rows skipped leave 15 unchanged, under the 30 the sample needs, so the catalog is refused.
        self.catalog("magic_all", changed=45)
        status, lines, report = self.drive(self.arguments(targets="magic_all"), self.embed())
        self.assertEqual(report["magic_all"]["worst"], [])
        self.assertIn("catalog magic_all verdict=refused", lines)

    def test_a_vectors_file_of_the_wrong_size_is_an_error_and_the_other_catalog_is_written(self):
        self.catalog("magic_all", wrong_vectors=True)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"), self.embed())
        self.assertEqual((status, report["magic_all"]["verdict"]), (4, "error"))
        self.assertIn("ValueError: ", report["magic_all"]["error"])
        self.assertEqual(report["magic_all"], {"verdict": "error", "min_cosine": None, "worst": [], "skipped": 0,
                                              "counts": {}, "error": report["magic_all"]["error"]})
        self.assertEqual([record["catalog"] for record in self.written()], ["onepiece_all"] * 2)
        self.assertIn("catalog magic_all verdict=error", lines)

    def test_a_catalog_that_fails_while_embedding_writes_no_line_of_it(self):
        self.catalog("magic_all")
        self.new_card("magic_all", 70, image="magic_all/70_poison.jpg")
        self.new_card("magic_all", 71)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"),
                                          self.embed(raising=("70_poison.jpg",)))
        self.assertEqual((status, report["magic_all"]["verdict"]), (4, "error"))
        self.assertEqual(report["magic_all"]["error"], "OSError: cannot read 70_poison.jpg")
        self.assertEqual([record["catalog"] for record in self.written()], ["onepiece_all"] * 2)

    def test_a_non_finite_cosine_is_null_in_the_report_and_never_written_as_nan(self):
        self.catalog("magic_all")
        status, lines, _ = self.drive(self.arguments(targets="magic_all"),
                                      lambda paths: np.full((len(paths), 128), np.nan, dtype=np.float32))
        parsed = json.loads(self.report.read_text(), parse_constant=lambda name: self.fail(f"names {name}"))
        entry = parsed["catalogs"]["magic_all"]
        self.assertEqual((status, entry["verdict"]), (4, "fail"))
        self.assertIsNone(entry["min_cosine"])
        self.assertEqual([row[2] for row in entry["worst"]], [None, None, None])

    def test_a_pinned_catalog_is_reported_and_never_embedded(self):
        self.catalog("magic_all")
        self.catalog("onepiece_all")
        (self.catalogs / "packs" / "a-manifest.json").write_text(json.dumps({"catalog_sha256": "sha-magic_all"}))
        status, lines, report = self.drive(self.arguments(targets="all"), self.embed())
        self.assertEqual([(cid, entry["verdict"]) for cid, entry in report.items()],
                         [("magic_all", "pinned"), ("onepiece_all", "pass")])
        self.assertEqual((status, [record["catalog"] for record in self.written()]),
                         (0, ["onepiece_all"] * 2))
        self.assertIn("catalog magic_all verdict=pinned", lines)

    def test_the_default_targets_run_skips_an_id_the_revision_does_not_list(self):
        self.catalog("pokemon_japanese")
        self.catalog("pokemon_chinese")
        status, lines, report = self.drive(self.arguments(), self.embed())
        self.assertEqual((status, list(report)), (0, ["pokemon_japanese", "pokemon_chinese"]))
        self.assertEqual(lines[0], "catalog pokemon_western absent")
        self.assertNotIn("verdict", lines[0])

    def test_the_name_of_a_catalog_comes_before_the_lines_about_it(self):
        self.catalog("magic_all", changed=self.ROWS)
        self.catalog("onepiece_all")
        status, lines, report = self.drive(self.arguments(targets="magic_all,onepiece_all"), self.embed())
        named, verdict = lines.index("catalog magic_all"), lines.index("catalog magic_all verdict=refused")
        refusal = next(at for at, text in enumerate(lines) if text.startswith("parity: not enough unchanged rows"))
        self.assertLess(named, refusal)
        self.assertLess(refusal, verdict)
        self.assertLess(lines.index("catalog onepiece_all"), lines.index("catalog onepiece_all verdict=pass"))
        self.assertEqual([cid for cid in report], ["magic_all", "onepiece_all"])

    def test_a_run_without_a_report_path_writes_the_jsonl_and_nothing_else(self):
        self.catalog("magic_all")
        args = self.arguments(targets="magic_all")
        args.report = None
        printed = io.StringIO()
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            status = run(args, self.embed())
        self.assertEqual((status, len(self.written())), (0, 2))
        self.assertFalse(self.report.exists())
if __name__ == "__main__":
    unittest.main()
