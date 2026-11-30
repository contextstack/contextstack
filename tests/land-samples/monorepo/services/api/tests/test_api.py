import unittest

import six


class ApiTest(unittest.TestCase):
    def test_the_dependency_is_installed(self):
        self.assertEqual(six.ensure_text(b"api"), "api")


if __name__ == "__main__":
    unittest.main()
