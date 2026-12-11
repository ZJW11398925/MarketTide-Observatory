"""Pair the Compose worker with the current changedetection datastore."""
import subprocess
from pathlib import Path

def main():
    key = subprocess.check_output([
        "docker", "compose", "exec", "-T", "changedetection", "python", "-c",
        "import json; print(json.load(open('/datastore/changedetection.json'))['settings']['application']['api_access_token'])"
    ], text=True).strip()
    if not key.isalnum():
        raise ValueError("Unexpected changedetection token format")
    path = Path(".env")
    lines = path.read_text(encoding="utf-8").splitlines()
    if not any(line.startswith("CHANGE_API_KEY=") for line in lines):
        raise ValueError("Missing CHANGE_API_KEY setting in .env")
    path.write_text("\n".join("CHANGE_API_KEY=" + key if line.startswith("CHANGE_API_KEY=") else line
                              for line in lines) + "\n", encoding="utf-8")
    subprocess.run(["docker", "compose", "up", "-d", "--no-deps", "sync"], check=True)

if __name__ == "__main__":
    main()
