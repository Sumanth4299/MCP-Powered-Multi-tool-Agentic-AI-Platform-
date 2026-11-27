"""Print fresh secrets for .env:  python scripts/generate_keys.py"""
import secrets

from cryptography.fernet import Fernet

print(f"SECRET_KEY={secrets.token_urlsafe(48)}")
print(f"ENCRYPTION_KEY={Fernet.generate_key().decode()}")
print(f"POSTGRES_PASSWORD={secrets.token_hex(24)}")
