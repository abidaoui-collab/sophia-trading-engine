"""Tiny DB adapter so the engine runs on SQLite (tests) or Postgres (pilot, isolated schema)."""
import re
import sqlite3


class Store:
    def __init__(self, target, schema="sophia_pilot"):
        self.pg = target.startswith(("postgres://", "postgresql://"))
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row
            if not re.fullmatch(r"[a-z_][a-z0-9_]{0,40}", schema):
                raise ValueError("bad schema name")
            self.db = psycopg.connect(target, autocommit=True, row_factory=dict_row, connect_timeout=10,
                                      options=f"-c search_path={schema}")
            self.db.execute(f'create schema if not exists "{schema}"')
        else:
            self.db = sqlite3.connect(target, isolation_level=None, check_same_thread=False)
            self.db.row_factory = sqlite3.Row
            self.db.execute("pragma journal_mode=wal")

    def x(self, sql, params=()):
        if self.pg:
            sql = sql.replace("?", "%s")
        return self.db.execute(sql, params)

    def one(self, sql, params=()):
        r = self.x(sql, params).fetchone()
        return dict(r) if r is not None else None

    def all(self, sql, params=()):
        return [dict(r) for r in self.x(sql, params).fetchall()]

    def begin(self):
        if self.pg:
            self.db.execute("begin")
            self.db.execute("select pg_advisory_xact_lock(974202)")  # single writer for the pilot
        else:
            self.db.execute("begin immediate")

    def commit(self):
        self.db.execute("commit")

    def rollback(self):
        try:
            self.db.execute("rollback")
        except Exception:
            pass

    def ddl(self, script):
        pk = "bigserial primary key" if self.pg else "integer primary key autoincrement"
        real = "double precision"
        for stmt in script.replace("{PK}", pk).replace("{REAL}", real).split(";"):
            if stmt.strip():
                self.db.execute(stmt)

    def close(self):
        self.db.close()
