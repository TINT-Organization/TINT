"""Dobles de psycopg: una conexión que responde por patrón de SQL y anota lo ejecutado."""

from __future__ import annotations


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn
        self._row: tuple | None = None

    def __enter__(self) -> FakeCursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: object = None) -> None:
        self.conn.executed.append(sql)
        for fragment, error in self.conn.errors.items():
            if fragment in sql:
                raise error
        self._row = None
        for fragment, row in self.conn.rows.items():
            if fragment in sql:
                self._row = row
                break

    def fetchone(self) -> tuple | None:
        return self._row


class FakeConnection:
    def __init__(self, rows: dict[str, tuple] | None = None, errors: dict | None = None) -> None:
        self.rows = rows or {}
        self.errors = errors or {}
        self.executed: list[str] = []
        self.closed = False

    def cursor(self) -> FakeCursor:
        return FakeCursor(self)

    def __enter__(self) -> FakeConnection:
        return self

    def __exit__(self, *exc: object) -> None:
        self.closed = True


class FakeConnector:
    """`connect(conninfo)` por nombre de nodo; un nodo sin conexión lanza OSError."""

    def __init__(self, conns: dict[str, FakeConnection]) -> None:
        self.conns = conns
        self.calls: list[dict] = []

    def __call__(self, **kwargs: object) -> FakeConnection:
        self.calls.append(kwargs)
        host = kwargs["host"]
        if host not in self.conns:
            raise OSError(f"could not translate host name {host!r}")
        return self.conns[host]
