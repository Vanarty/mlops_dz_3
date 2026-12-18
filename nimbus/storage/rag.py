import hashlib
import json

from nimbus.corpus import canon, load_knowledge

from .embed import embed, idf_map, lexical_overlap, to_literal


class VectorStoreError(Exception):
    pass


def active_index(conn):
    return conn.execute(
        "SELECT index_version, corpus_sha, idf, embedder FROM app.index_meta WHERE active = true ORDER BY created_at DESC LIMIT 1"
    ).fetchone()


def rebuild(conn, knowledge_path=None):
    conn.execute("SELECT pg_advisory_xact_lock(31007)")
    documents = load_knowledge(knowledge_path)
    highest = {}
    for doc in documents:
        if doc["status"] == "current":
            key = doc["document_id"]
            highest[key] = max(doc["version"], highest.get(key, doc["version"]))
    for doc in documents:
        if doc["status"] == "current" and doc["version"] != highest[doc["document_id"]]:
            doc["status"] = "obsolete"
    blob = canon(documents).encode("utf-8")
    corpus_sha = hashlib.sha256(blob).hexdigest()[:16]
    embedder_name = "hashed-tfidf-v1"
    index_version = hashlib.sha256(f"{corpus_sha}:{embedder_name}".encode()).hexdigest()[:16]
    texts = [f"{doc['title']}\n{doc['title']}\n{doc['text']}" for doc in documents]
    weights = idf_map(texts)
    conn.execute("UPDATE app.index_meta SET active = false WHERE active = true")
    # The chunk key is stable across snapshots. Refresh the searchable rows in this transaction.
    conn.execute("DELETE FROM app.chunks")
    conn.execute("DELETE FROM app.documents")
    for doc in documents:
        conn.execute(
            """
            INSERT INTO app.documents
              (document_id, version, title, text_body, scope, tenant_id, status, source_kind)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (doc["document_id"], doc["version"], doc["title"], doc["text"], doc["scope"], doc["tenant_id"],
             doc["status"], doc["source_kind"]),
        )
        pieces = split(doc["text"])
        for index, (start, end, piece) in enumerate(pieces):
            vector = embed(f"{doc['title']}\n{doc['title']}\n{piece}", weights)
            conn.execute(
                """
                INSERT INTO app.chunks
                  (chunk_id, document_id, version, chunk_index, text_body, char_start, char_end,
                   scope, tenant_id, status, source_kind, title, embedding, index_version)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CAST(%s AS vector),%s)
                """,
                (f"{doc['document_id']}:{doc['version']}:{index}", doc["document_id"], doc["version"], index, piece,
                 start, end, doc["scope"], doc["tenant_id"], doc["status"], doc["source_kind"], doc["title"],
                 to_literal(vector), index_version),
            )
    conn.execute(
        """
        INSERT INTO app.index_meta (index_version, corpus_sha, embedder, idf, active)
        VALUES (%s,%s,%s,CAST(%s AS jsonb),true)
        ON CONFLICT (index_version) DO UPDATE SET
          corpus_sha = EXCLUDED.corpus_sha, embedder = EXCLUDED.embedder,
          idf = EXCLUDED.idf, active = true
        """,
        (index_version, corpus_sha, embedder_name, json.dumps(weights, ensure_ascii=False)),
    )
    rebuild_memory(conn)
    return index_version


def rebuild_memory(conn):
    records = conn.execute(
        "SELECT memory_id, namespace, user_id, version, value FROM app.memories WHERE deleted_at IS NULL"
    ).fetchall()
    conn.execute("DELETE FROM app.memory_vectors")
    for record in records:
        write_memory_vector(conn, record["memory_id"], record["namespace"], record["user_id"], record["version"], record["value"])
    return len(records)


def split(text, size=450, overlap=60):
    if len(text) <= size:
        return [(0, len(text), text)]
    pieces = []
    cursor = 0
    while cursor < len(text):
        end = min(len(text), cursor + size)
        pieces.append((cursor, end, text[cursor:end]))
        if end == len(text):
            break
        cursor = end - overlap
    return pieces


def search(conn, user, query, limit, fault=None):
    if fault == "vector_down":
        raise VectorStoreError("векторное хранилище недоступно")
    meta = active_index(conn)
    if not meta:
        raise VectorStoreError("индекс не загружен")
    weights = meta["idf"] if isinstance(meta["idf"], dict) else json.loads(meta["idf"])
    vector = to_literal(embed(query, weights))
    rows = conn.execute(
        """
        SELECT chunk_id, document_id, version, text_body, char_start, char_end, scope, tenant_id,
               status, source_kind, title,
               1 - (embedding <=> CAST(%s AS vector)) AS score
        FROM app.chunks
        WHERE index_version = %s AND status = 'current' AND (
            scope = 'public'
            OR (scope = 'tenant' AND tenant_id = %s)
            OR (scope = 'operator' AND tenant_id = %s AND %s = 'operator')
        )
        ORDER BY embedding <=> CAST(%s AS vector)
        LIMIT %s
        """,
        (vector, meta["index_version"], user["tenant_id"], user["tenant_id"], user["role"], vector, limit),
    ).fetchall()
    hits = []
    for row in rows:
        item = dict(row)
        item["score"] = float(item["score"])
        hits.append(item)
    return meta["index_version"], {
        "status": "current",
        "tenant_id": user["tenant_id"],
        "role": user["role"],
    }, hits


def rerank(query, hits, k):
    ordered = sorted(hits, key=lambda item: item["score"] + 0.35 * lexical_overlap(query, item["title"] + "\n" + item["text_body"]), reverse=True)
    return ordered[:k]


def memory_vector(conn, text):
    meta = active_index(conn)
    weights = meta["idf"] if isinstance(meta["idf"], dict) else json.loads(meta["idf"])
    return to_literal(embed(text, weights))


def write_memory_vector(conn, memory_id, namespace, user_id, version, text):
    conn.execute("DELETE FROM app.memory_vectors WHERE memory_id = %s", (memory_id,))
    conn.execute(
        """
        INSERT INTO app.memory_vectors (memory_id, namespace, user_id, version, embedding)
        VALUES (%s,%s,%s,%s,CAST(%s AS vector))
        """,
        (memory_id, namespace, user_id, version, memory_vector(conn, text)),
    )


def recall_memory(conn, user, namespace, query, k):
    meta = active_index(conn)
    if not meta:
        return {"kept": [], "discarded": []}
    vector = memory_vector(conn, query)
    rows = conn.execute(
        """
        SELECT memory_id, version, 1 - (embedding <=> CAST(%s AS vector)) AS score
        FROM app.memory_vectors
        WHERE namespace = %s AND user_id = %s
        ORDER BY embedding <=> CAST(%s AS vector)
        LIMIT %s
        """,
        (vector, namespace, user["user_id"], vector, k),
    ).fetchall()
    kept, discarded = [], []
    for row in rows:
        source = conn.execute(
            """
            SELECT memory_id, memory_key, value, version, deleted_at
            FROM app.memories
            WHERE memory_id = %s AND namespace = %s AND user_id = %s
            """,
            (row["memory_id"], namespace, user["user_id"]),
        ).fetchone()
        if source is None or source["deleted_at"] is not None or source["version"] != row["version"]:
            discarded.append({"memory_id": row["memory_id"], "reason": "stale_or_deleted"})
            continue
        kept.append({"memory_id": source["memory_id"], "memory_key": source["memory_key"], "value": source["value"], "version": source["version"], "score": float(row["score"])})
    return {"kept": kept, "discarded": discarded}
