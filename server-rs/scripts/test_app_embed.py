"""Target selection, parity verdicts, the report document and the face index; no model and no session."""
import builtins
import importlib
import sys
import tempfile
import unittest
from pathlib import Path

import app_embed
from app_embed import PREFIX, build_faces, image_key


class ModelToolsStayLazyTests(unittest.TestCase):
    """The checked logic is testable because the embedding tools load inside main, not at import."""

    def test_import_needs_neither_onnxruntime_nor_card_cnn(self):
        blocked = ('onnxruntime', 'card_cnn')
        real_import = builtins.__import__

        def guard(name, *args, **kwargs):
            if name.split('.')[0] in blocked:
                raise ImportError(f'{name} is not installed')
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
        path.write_bytes(b'face')
        return '/'.join(parts)

    def test_a_face_of_a_game_folder_is_keyed_by_its_ct_id(self):
        key = self.face('magic', '6123_shock.jpg')
        self.assertEqual(build_faces(self.objects), {6123: [key]})

    def test_derivative_paths_are_never_faces(self):
        kept = self.face('onepiece', '77_luffy.jpg')
        for parts in (('previews', '88_preview.jpg'),
                      ('magic', 'previews', '89_nested.png'),
                      ('tcgdex', '90_scan.png'),
                      ('figure-masks', '91_mask.png'),
                      ('figure-masks-clean', '92_mask.png'),
                      ('expansions', '93_set.png'),
                      ('artist-profiles', '94_portrait.png'),
                      ('poko-video', '95_clip.jpg'),
                      ('pokemon', '96_card_homepage.jpg'),
                      ('97_homepage.png'),
                      ('magic', 'card.jpg'),
                      ('magic', '98_card.gif'),
                      ('magic', '99_card')):
            self.face(*parts)
        self.assertEqual(build_faces(self.objects), {77: [kept]})

    def test_the_format_preference_of_the_list_before_is_kept(self):
        for name in ('300_webp.webp', '300_png.png', '300_jpg.jpg', '300_jpeg.jpeg', '300_other.jpg'):
            self.face('magic', name)
        self.assertEqual(build_faces(self.objects),
                         {300: ['magic/300_jpg.jpg', 'magic/300_other.jpg', 'magic/300_jpeg.jpeg',
                                'magic/300_png.png', 'magic/300_webp.webp']})

    def test_the_top_level_face_wins_over_the_game_folder_one(self):
        top = self.face('456_dugtrio.jpg')
        nested = self.face('magic', '456_dugtrio.jpg')
        self.assertEqual(build_faces(self.objects)[456], [top, nested])

    def test_a_top_level_face_wins_over_a_deeper_file_of_a_better_format(self):
        # Only top-level files were read before, so a game folder's copy may not outrank the one it saw.
        top = self.face('457_porygon.png')
        nested = self.face('magic', '457_porygon.jpg')
        self.assertEqual(build_faces(self.objects)[457], [top, nested])

    def test_a_nested_key_resolves_back_to_its_file_and_its_url(self):
        key = self.face('yugioh', 'second-set', '789_card.png')
        self.assertEqual(build_faces(self.objects)[789], [key])
        self.assertTrue((self.objects / key).is_file())
        self.assertEqual(image_key(PREFIX + key), key)


if __name__ == '__main__':
    unittest.main()
