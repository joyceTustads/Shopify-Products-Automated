"""Encryption of saved secrets (store tokens, the Google Vision key) with Fernet.

APP_ENCRYPTION_KEY holds one key, or several separated by commas to rotate keys: the first key
encrypts, every key can decrypt. Generate a key with:

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Every value that is encrypted or decrypted is registered with tokens.mask(), so it can never
appear in a log line or error message.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from .. import tokens


class CryptoError(RuntimeError):
    pass


class Crypto:
    def __init__(self, keys: str):
        parts = [k.strip() for k in (keys or "").split(",") if k.strip()]
        if not parts:
            raise CryptoError("APP_ENCRYPTION_KEY is empty")
        try:
            fernets = [Fernet(k.encode()) for k in parts]
        except (ValueError, TypeError):
            # never include the key in the message
            raise CryptoError("APP_ENCRYPTION_KEY is not a valid Fernet key (see README for how to generate one)") from None
        self._f = MultiFernet(fernets)

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            raise ValueError("nothing to encrypt")
        tokens.remember(plaintext)
        return self._f.encrypt(plaintext.encode()).decode()

    def decrypt(self, ciphertext: str) -> str:
        try:
            value = self._f.decrypt(ciphertext.encode()).decode()
        except (InvalidToken, ValueError, TypeError):
            raise CryptoError("a saved secret could not be decrypted; was APP_ENCRYPTION_KEY changed?") from None
        tokens.remember(value)
        return value

    def rotate(self, ciphertext: str) -> str:
        """Re-encrypt with the first (newest) key."""
        try:
            return self._f.rotate(ciphertext.encode()).decode()
        except InvalidToken:
            raise CryptoError("a saved secret could not be decrypted; was APP_ENCRYPTION_KEY changed?") from None


def last4(secret: str) -> str:
    """The last 4 characters, shown as 'saved, ends in abcd'. Short secrets show nothing."""
    return secret[-4:] if len(secret) >= 12 else ""
