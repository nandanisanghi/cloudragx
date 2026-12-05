"""Optional knowledge retrieval: chunking, BM25, hashed-vector similarity, RRF fusion, rerank.

Embeddings default to a deterministic feature-hashing model (no external service). The vector
column is JSON so the same code runs on SQLite and Postgres; pgvector is the scale path.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import Counter
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from cloudragx.db.models import Chunk, Document

TOKEN = re.compile(r"[a-z0-9_]+")
STOP = set("the a an and or of to in on for is are be with by at as it this that from if then when".split())
DIM = 256


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP and len(t) > 1]


def embed(text: str) -> list[float]:
    v = [0.0] * DIM
    toks = tokens(text)
    for t in toks + [a + "_" + b for a, b in zip(toks, toks[1:], strict=False)]:
        h = int(hashlib.md5(t.encode()).hexdigest(), 16)
        v[h % DIM] += 1.0 if (h >> 8) & 1 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / n, 5) for x in v]


def chunk_markdown(text: str, max_chars: int = 900) -> list[tuple[str, str]]:
    out, heading, buf = [], "", []
    for line in text.splitlines():
        if line.startswith("#"):
            if buf:
                out.append((heading, "\n".join(buf).strip()))
                buf = []
            heading = line.lstrip("# ").strip()
        else:
            buf.append(line)
            if sum(len(x) for x in buf) > max_chars:
                out.append((heading, "\n".join(buf).strip()))
                buf = []
    if buf:
        out.append((heading, "\n".join(buf).strip()))
    return [(h, t) for h, t in out if t]


def ingest(s: Session, org_id: str, title: str, content: str, kind: str = "runbook", source: str = "upload",
           meta: dict | None = None) -> Document:
    existing = s.scalar(select(Document).where(Document.org_id == org_id, Document.title == title))
    version = 1
    if existing is not None:
        if existing.content == content:
            return existing
        version = existing.version + 1
        s.delete(existing)
        s.flush()
    doc = Document(org_id=org_id, title=title, kind=kind, source=source, version=version, content=content, meta=meta or {})
    s.add(doc)
    s.flush()
    for i, (h, t) in enumerate(chunk_markdown(content)):
        s.add(Chunk(org_id=org_id, document_id=doc.id, seq=i, heading=h, text=t, embedding=embed(f"{title} {h} {t}")))
    s.flush()
    return doc


def ingest_directory(s: Session, org_id: str, path: Path) -> int:
    n = 0
    for p in sorted(path.glob("*.md")):
        text = p.read_text()
        title = text.splitlines()[0].lstrip("# ").strip() if text else p.stem
        ingest(s, org_id, title, text, "runbook", f"file:{p.name}")
        n += 1
    return n


def search(s: Session, org_id: str, query: str, k: int = 5, hybrid: bool = True, rerank: bool = True) -> list[dict]:
    rows = list(s.execute(select(Chunk, Document.title, Document.kind, Document.version)
                          .join(Document, Document.id == Chunk.document_id).where(Chunk.org_id == org_id)))
    if not rows:
        return []
    q = tokens(query)
    docs = [tokens(f"{c.heading} {c.text}") for c, *_ in rows]
    N = len(docs)
    avgdl = sum(map(len, docs)) / N
    df = Counter(t for d in docs for t in set(d))
    bm25 = []
    for d in docs:
        tf = Counter(d)
        sc = 0.0
        for t in q:
            if t in tf:
                idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
                sc += idf * tf[t] * 2.2 / (tf[t] + 1.2 * (0.25 + 0.75 * len(d) / avgdl))
        bm25.append(sc)
    order_bm = sorted(range(N), key=lambda i: -bm25[i])
    fused = {i: 1 / (60 + r) for r, i in enumerate(order_bm)}
    if hybrid:
        qv = embed(query)
        cos = [sum(a * b for a, b in zip(qv, c.embedding, strict=False)) for c, *_ in rows]
        for r, i in enumerate(sorted(range(N), key=lambda i: -cos[i])):
            fused[i] = fused.get(i, 0) + 1 / (60 + r)
    cand = sorted(fused, key=lambda i: -fused[i])[: k * 3]
    if rerank:
        qs = set(q)

        def rr(i):
            c = rows[i][0]
            head = set(tokens(c.heading + " " + rows[i][1]))
            return fused[i] + 0.02 * len(qs & head) + 0.005 * len(qs & set(docs[i]))

        cand.sort(key=lambda i: -rr(i))
    out = []
    for i in cand[:k]:
        c, title, kind, ver = rows[i]
        out.append({"chunk_id": c.id, "document_id": c.document_id, "title": title, "kind": kind, "version": ver,
                    "heading": c.heading, "text": c.text[:700], "bm25": round(bm25[i], 3), "score": round(fused[i], 5),
                    "citation": f"{title} § {c.heading}" if c.heading else title})
    return out
