"""Create deployment secrets without replacing an existing deployment."""
import base64
import hashlib
import secrets
from pathlib import Path

if __name__ == "__main__":
    salt = secrets.token_bytes(32)
    keys = "PG_PASSWORD READER_PASSWORD WRITER_PASSWORD FEED_DB_PASSWORD FEED_PASSWORD GRAFANA_PASSWORD CHANGE_PASSWORD WERSS_PASSWORD XHS_TOKEN".split()
    values = {key: secrets.token_hex(24) for key in keys}
    digest = hashlib.pbkdf2_hmac("sha256", values["CHANGE_PASSWORD"].encode(), salt, 100000)
    values["CHANGE_SALTED_PASS"] = base64.b64encode(salt + digest).decode()
    values["CHANGE_API_KEY"] = ""
    with Path(".env").open("x", encoding="utf-8") as output:
        for name, value in values.items():
            print(f"{name}={value}", file=output)
    print("Created .env. Keep it with your private deployment backups.")
