import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import py_tool


class LabelTest(unittest.TestCase):
    def test_label_uses_the_dependency(self):
        self.assertEqual(py_tool.label(b"land"), "LAND")


if __name__ == "__main__":
    unittest.main()
