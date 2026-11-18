"""Personal hives, pairing keys and local state must never enter the repository or CI."""
import os
import re
import unittest

from tests.support import ROOT

SKIP_DIRS = {".git", "__pycache__"}
FORBIDDEN_NAMES = re.compile(r"^(SYSTEM(\..*|-.*)?|state\.json(\.new)?|.*\.reg|.*\.btsync-new)$")


def repo_files():
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for n in files:
            yield os.path.join(base, n)


class RepositoryHygiene(unittest.TestCase):
    def test_no_registry_hive_or_local_state_file_is_in_the_tree(self):
        for path in repo_files():
            with self.subTest(path=path):
                self.assertIsNone(FORBIDDEN_NAMES.match(os.path.basename(path)))
                with open(path, "rb") as f:
                    self.assertNotEqual(b"regf", f.read(4), "binary registry hive found")


if __name__ == "__main__":
    unittest.main()
