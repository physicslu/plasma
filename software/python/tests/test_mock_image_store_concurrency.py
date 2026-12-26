from __future__ import annotations

import tempfile
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from plasma_core.mock_image_store import SharedImageStore


class SharedImageStoreConcurrencyTests(unittest.TestCase):
    def test_concurrent_same_content_creation_leaves_one_valid_blob(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = SharedImageStore(directory)
            data = bytes(range(256)) * 4096
            with ThreadPoolExecutor(max_workers=8) as executor:
                refs = list(executor.map(lambda _: store.put(data), range(16)))
            self.assertEqual(len({ref.sha256 for ref in refs}), 1)
            self.assertEqual(len({ref.path for ref in refs}), 1)
            self.assertEqual(len(list(Path(directory).glob("*.bin"))), 1)
            resolved = store.resolve(refs[0].sha256, expected_size=len(data))
            self.assertEqual(resolved.size_bytes, len(data))

    def test_sites_that_first_store_the_same_image_together_all_succeed(self) -> None:
        # #1924: after a Mock restart the store is empty and 8 Sites of one
        # Runtime store the image at once. On Windows a blob cannot be replaced
        # while another Site replaces or opens it; POSIX allows it, so only
        # Windows can fail here.
        data = bytes(range(256)) * 256
        failures: Counter[str] = Counter()
        with ThreadPoolExecutor(max_workers=8) as executor:
            for _ in range(200):
                with tempfile.TemporaryDirectory() as directory:
                    store = SharedImageStore(directory)
                    together = Barrier(8)

                    def put(_: int) -> str | None:
                        together.wait()
                        try:
                            store.put(data)
                        except OSError as exc:
                            step = "replace" if exc.filename2 else "open"
                            return f"{step}: {type(exc).__name__} {exc.strerror}"
                        return None

                    failures.update(error for error in executor.map(put, range(8)) if error)
                    self.assertEqual([path.suffix for path in Path(directory).iterdir()], [".bin"])
        self.assertEqual(dict(failures), {}, "of 1600 writes")


if __name__ == "__main__":
    unittest.main()
