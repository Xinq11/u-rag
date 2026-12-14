"""Create private local credentials exactly once."""

import json
import os
import secrets


def main():
    users = {
        secrets.token_hex(24): dict(tenant="demo", user="owner", admin=True, departments=["ops"]),
        secrets.token_hex(24): dict(tenant="demo", user="reader", departments=["ops"]),
    }
    try:
        fd = os.open(".env", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise SystemExit("已保留现有 .env，可直接启动服务。") from None
    with os.fdopen(fd, "w") as f:
        print("POSTGRES_PASSWORD=" + secrets.token_hex(20), file=f)
        print("MODEL_TOKEN=" + secrets.token_hex(24), file=f)
        print("RAG_IDENTITIES='" + json.dumps(users, separators=(",", ":")) + "'", file=f)


if __name__ == "__main__":
    main()
