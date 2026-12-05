from __future__ import annotations

from datetime import datetime

from sqlalchemy import inspect


def row(obj, exclude: tuple[str, ...] = ()) -> dict:
    if obj is None:
        return None
    out = {}
    for c in inspect(obj).mapper.column_attrs:
        if c.key in exclude:
            continue
        v = getattr(obj, c.key)
        out[c.key] = v.isoformat() if isinstance(v, datetime) else v
    return out


def rows(objs, exclude: tuple[str, ...] = ()) -> list[dict]:
    return [row(o, exclude) for o in objs]


def page(items: list, total: int, limit: int, offset: int) -> dict:
    return {"items": items, "total": total, "limit": limit, "offset": offset}
