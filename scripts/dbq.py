#!/usr/bin/env python3
"""selfcheck 用的小查询工具（在容器里跑）。避免在 shell 里嵌套 heredoc。

    python scripts/dbq.py tables
    python scripts/dbq.py user-blocks <conversation_uuid>
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys

WANT_TABLES = {
    "conversation",
    "message",
    "attachment",
    "tool",
    "computer_skill",
    "computer_skill_run",
    "alembic_version",
}


def connect() -> sqlite3.Connection:
    url = os.environ.get("DATABASE_URL", "sqlite:////data/agentos.db")
    return sqlite3.connect(re.sub(r"^sqlite:/+", "/", url))


def main() -> int:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    con = connect()

    if cmd == "tables":
        have = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
        print(",".join(sorted(WANT_TABLES - have)))
    elif cmd == "user-blocks":
        row = con.execute(
            "select m.blocks from message m join conversation c on c.id = m.conversation_id "
            "where c.uuid = ? and m.role = 'user' order by m.id desc limit 1",
            (sys.argv[2],),
        ).fetchone()
        print(json.dumps(json.loads(row[0])) if row and row[0] else "")
    elif cmd == "count":
        table = sys.argv[2]
        if table not in WANT_TABLES:
            print("0")
            return 1
        print(con.execute(f"select count(*) from {table}").fetchone()[0])
    else:
        print(f"unknown command: {cmd}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
