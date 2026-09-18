"""Create local Docker secrets without printing them or overwriting an existing .env."""

import secrets
from pathlib import Path


def main():
    root = Path(__file__).resolve().parent.parent
    target = root / ".env"
    values = {
        "DJANGO_SECRET_KEY": secrets.token_urlsafe(48),
        "POSTGRES_PASSWORD": secrets.token_urlsafe(32),
    }
    lines = []
    for line in (root / ".env.example").read_text(encoding="utf-8").splitlines():
        key = line.partition("=")[0]
        lines.append(f"{key}={values[key]}" if key in values else line)
    try:
        with target.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write("\n".join(lines) + "\n")
        target.chmod(0o600)
    except FileExistsError:
        raise SystemExit(".env already exists; preserve it or edit it explicitly.") from None
    print("Created .env with generated local secrets. Do not commit this file.")


if __name__ == "__main__":
    main()
