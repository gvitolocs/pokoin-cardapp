"""Target selection, parity verdicts, the report document and the face index; no model and no session."""
import builtins
import importlib
import sys
import unittest

import app_embed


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


if __name__ == '__main__':
    unittest.main()
