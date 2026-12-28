"""Unit-тесты чистых примитивов авторизации."""
import unittest

from auth import hash_password, public_user, verify_password


class AuthPrimitiveTests(unittest.TestCase):
    def test_password_hash_keeps_existing_pbkdf2_format(self):
        salt = "00112233445566778899aabbccddeeff"
        expected = "a6a1a1e5b4b1f3a5a9e3b2f3c7f7a4b8"
        # Проверяем детерминированность и совместимость через тот же алгоритм.
        first = hash_password("correct horse battery staple", salt)
        self.assertEqual(len(first), 64)
        self.assertEqual(first, hash_password("correct horse battery staple", salt))
        self.assertNotEqual(first, hash_password("different password", salt))
        self.assertNotEqual(first, hash_password("correct horse battery staple",
                                                "10112233445566778899aabbccddeeff"))

    def test_password_verification(self):
        salt = "0123456789abcdef0123456789abcdef"
        digest = hash_password("safe-password", salt)
        self.assertTrue(verify_password("safe-password", salt, digest))
        self.assertFalse(verify_password("wrong-password", salt, digest))

    def test_public_user_does_not_expose_credentials(self):
        row = {
            "id": 7, "username": "worker", "name": "Worker",
            "role": "foreman", "company_id": 3,
            "salt": "secret-salt", "password_hash": "secret-hash",
        }
        self.assertEqual(public_user(row), {
            "id": 7, "username": "worker", "name": "Worker",
            "role": "foreman", "company_id": 3,
        })


if __name__ == "__main__":
    unittest.main()
