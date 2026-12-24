"""One scoped snapshot for PostgreSQL FTS and exact pgvector, then RRF and BGE."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import unicodedata
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import jieba
import numpy as np

from .db import allowed, scope_revision

DIM = 384
RRF_K = 60
DEFAULT_POOL = 20
SHANGHAI = timezone(timedelta(hours=8))
DEMO_PROFILE = "offline-hash-ngram-v1"
_inference = threading.RLock()
_log = logging.getLogger(__name__)
jieba.setLogLevel(logging.WARNING)


def today() -> date:
    return datetime.now(SHANGHAI).date()


def terms(text: str) -> list[str]:
    """Index and query share normalization, identifiers and simplified Chinese terms."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens = [
        word
        for word in jieba.cut_for_search(normalized, HMM=False)
        if re.fullmatch(r"[\w]{1,60}", word)
        and word
        not in {"的", "是", "在", "和", "了", "吗", "请", "我", "有", "要", "与"}
    ]
    tokens += re.findall(
        r"[a-z0-9]+(?:[-_.][a-z0-9]+)+|第[一二三四五六七八九十百\d]+条", normalized
    )
    for key, synonyms in (
        ("住宿", ("住酒店", "住房", "宾馆")),
        ("年假", ("休假", "年休假")),
        ("上限", ("限额", "标准")),
        ("出差", ("差旅",)),
    ):
        if any(value in normalized for value in synonyms):
            tokens.append(key)
    return list(dict.fromkeys(tokens))


def _files(kind: str) -> tuple[Path, Path]:
    root = Path(os.environ.get("KF_MODELS", "models")) / kind
    return root / "model.onnx", root / "tokenizer.json"


def _available(kind: str) -> bool:
    return all(p.is_file() for p in _files(kind))


@lru_cache(maxsize=4)
def _fingerprint(files: tuple[tuple[Path, int, int], ...]) -> str:
    digest = hashlib.sha256()
    for path, _, _ in files:
        with path.open("rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(block)
    return digest.hexdigest()[:16]


def _profile(kind: str) -> str:
    if not _available(kind):
        return DEMO_PROFILE if kind == "e5" else "rrf-only"
    files = tuple((p, p.stat().st_size, p.stat().st_mtime_ns) for p in _files(kind))
    name = "multilingual-e5-small" if kind == "e5" else "bge-reranker-base"
    return f"{name}/onnx/{_fingerprint(files)}"


def embedding_profile() -> str:
    return _profile("e5")


def reranker_profile() -> str:
    return _profile("bge")


@lru_cache(maxsize=2)
def _model(kind: str, profile: str):
    import onnxruntime as ort
    from tokenizers import Padding, Tokenizer

    model_path, tokenizer_path = _files(kind)
    tokenizer = Tokenizer.from_file(str(tokenizer_path)).compile()
    padding = Padding(pad_id=tokenizer.token_to_id("<pad>") or 0)
    options = ort.SessionOptions()
    options.intra_op_num_threads = max(1, min(8, int(os.getenv("KF_ORT_THREADS", "3"))))
    options.inter_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(
        str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
    )
    if profile != _profile(kind):
        raise ValueError("模型文件变更，请重新加载。")
    return tokenizer, session, padding


def _run(kind: str, profile: str, texts: list) -> np.ndarray:
    with _inference:
        tokenizer, session, padding = _model(kind, profile)
        enc = tokenizer.encode_batch(texts, padding=padding, truncation=None)
        if any(len(row.ids) > 512 for row in enc):
            raise ValueError("输入超过本地模型长度，请缩短查询或重新切分。")
        fields = {
            "input_ids": "ids",
            "attention_mask": "attention_mask",
            "token_type_ids": "type_ids",
        }
        values = {
            node.name: np.asarray(
                [getattr(row, fields[node.name]) for row in enc], dtype=np.int64
            )
            for node in session.get_inputs()
        }
        output = session.run(None, values)[0]
        if kind == "e5" and output.ndim == 3:
            mask = values["attention_mask"][:, :, None].astype(np.float32)
            output = (output * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1)
        if not np.isfinite(output).all():
            raise ValueError("本地模型输出无效。")
        return output


def _offline_vector(text: str) -> np.ndarray:
    # A lexical baseline for development with no local model weights.
    vector = np.zeros(DIM, dtype=np.float32)
    chars = re.sub(r"\s+", "", text.lower())
    for word in terms(text) + [chars[i : i + 2] for i in range(len(chars) - 1)]:
        h = hashlib.blake2s(word.encode(), digest_size=4).digest()
        vector[int.from_bytes(h[:2], "little") % DIM] += 1 if h[2] & 1 else -1
    if not vector.any():
        vector[0] = 1
    return vector


def embed(texts: list[str], profile: str, *, query: bool = False) -> list[list[float]]:
    if not texts:
        return []
    if profile == DEMO_PROFILE:
        values = np.stack([_offline_vector(t) for t in texts])
    else:
        if profile != embedding_profile():
            raise ValueError("向量配置不匹配，请重新构建。")
        prefix = "query: " if query else "passage: "
        values = _run("e5", profile, [prefix + t for t in texts])
    norms = np.linalg.norm(values, axis=1, keepdims=True)
    if values.shape != (len(texts), DIM) or not np.all(norms > 0):
        raise ValueError("向量维度或取值无效。")
    return (values / norms).tolist()


def vector_literal(values: list[float]) -> str:
    return "[" + ",".join(format(x, ".8g") for x in values) + "]"


def visible_versions(conn, user_id, kb_ids=None, as_of=None) -> list[dict]:
    """Use a deterministic expiry boundary. Never return a superseded older release."""
    when = as_of or today()
    selected = conn.execute(
        "SELECT kb_id FROM knowledge_bases WHERE (%s::text[] IS NULL OR kb_id=ANY(%s))",
        (kb_ids, kb_ids),
    ).fetchall()
    visible = [
        r["kb_id"] for r in selected if allowed(conn, user_id, r["kb_id"], "read")
    ]
    if not visible:
        return []
    return conn.execute(
        """
        WITH latest AS (
            SELECT DISTINCT ON (d.document_id) d.kb_id,d.document_id,d.title,d.category,
                v.version_id,v.version_no,v.effective_from,v.effective_to,v.filename,
                r.build_id,b.embedding_profile,r.generation
            FROM documents d JOIN document_versions v USING(document_id)
            JOIN version_releases r ON r.version_id=v.version_id AND r.document_id=d.document_id
            JOIN index_builds b ON b.build_id=r.build_id AND b.version_id=v.version_id
            WHERE d.kb_id=ANY(%s) AND d.deleted_at IS NULL AND v.published_at IS NOT NULL
              AND v.effective_from<=%s
            ORDER BY d.document_id, v.effective_from DESC, v.version_no DESC
        ) SELECT * FROM latest WHERE (effective_to IS NULL OR effective_to>%s)
        ORDER BY kb_id, document_id
    """,
        (visible, when, when),
    ).fetchall()


def fetch_chunk(conn, user_id, chunk_id, as_of=None) -> dict | None:
    initial = scope_revision(conn)
    versions = {v["build_id"]: v for v in visible_versions(conn, user_id, as_of=as_of)}
    if not versions:
        return None
    row = conn.execute(
        """
        SELECT chunk_id,build_id,locator,text,requires_review
        FROM chunks WHERE chunk_id=%s AND build_id=ANY(%s)
    """,
        (chunk_id, list(versions)),
    ).fetchone()
    if not row or scope_revision(conn) != initial:
        return None
    return {**versions[row["build_id"]], **row}


def interleave(branches: list[list[dict]], limit: int) -> list[dict]:
    """Round robin by branch order, not retrieval completion order."""
    seen = set()
    result = []
    for offset in range(max(map(len, branches), default=0)):
        for branch in branches:
            if offset >= len(branch):
                continue
            row = branch[offset]
            if row["chunk_id"] not in seen:
                seen.add(row["chunk_id"])
                result.append(row)
                if len(result) == limit:
                    return result
    return result


def fuse(keyword: list[dict], vector: list[dict], k: int = RRF_K) -> list[dict]:
    rows: dict[str, dict] = {}
    for name, candidates in (("keyword_rank", keyword), ("vector_rank", vector)):
        for rank, row in enumerate(candidates, 1):
            result = rows.setdefault(
                row["chunk_id"],
                {
                    **row,
                    "keyword_rank": None,
                    "vector_rank": None,
                    "rrf_score": 0.0,
                    "rerank_score": None,
                },
            )
            if result[name] is None:
                result[name] = rank
                result["rrf_score"] += 1.0 / (k + rank)
    ordered = sorted(
        rows.values(),
        key=lambda r: (
            -r["rrf_score"],
            min(r["keyword_rank"] or 10**9, r["vector_rank"] or 10**9),
            r["chunk_id"],
        ),
    )
    for rank, row in enumerate(ordered, 1):
        row.update(fusion_rank=rank, final_rank=rank, reranker="disabled")
    return ordered


def _scoped(conn, user_id, items, as_of):
    versions = visible_versions(conn, user_id, list({r["kb_id"] for r in items}), as_of)
    valid = {(r["kb_id"], r["version_id"], r["build_id"]) for r in versions}
    return [
        dict(row)
        for row in items
        if (row["kb_id"], row["version_id"], row["build_id"]) in valid
    ]


def rerank_candidates(conn, user_id, query, items, limit=5, as_of=None):
    rows = _scoped(conn, user_id, items, as_of)
    if not rows:
        return []
    profile = reranker_profile()
    if profile != "rrf-only":
        try:
            scores = []
            for i in range(0, len(rows), 4):
                pairs = [
                    (query, r["title"] + "\n" + r["text"]) for r in rows[i : i + 4]
                ]
                logits = _run("bge", profile, pairs)
                if logits.size != len(pairs):
                    raise ValueError("重排输入超长或输出不完整。")
                scores.extend(logits.ravel().tolist())
            for row, score in zip(rows, scores):
                row["rerank_score"] = float(score)
            rows.sort(key=lambda r: (-r["rerank_score"], r["fusion_rank"]))
        except Exception:  # noqa: BLE001 - optional native inference must preserve the fused order on failure
            _log.warning("BGE unavailable, returning fused ranks")
            profile = "rrf-fallback"
    rows = _scoped(conn, user_id, rows, as_of)
    for rank, row in enumerate(rows, 1):
        row.update(final_rank=rank, reranker=profile)
    return rows[:limit]


def _retrieve(
    conn, query: str, builds: list[str], limit: int, vector: list[float] | None
):
    if vector is None:
        words = [re.sub(r"[^\w]", "", w) for w in terms(query)]
        if not any(words):
            return []
        expr = " | ".join(w for w in words if w)[:6000].strip(" |")
        return conn.execute(
            """
            SELECT c.chunk_id,c.build_id
            FROM chunks c CROSS JOIN to_tsquery('simple',%s) q
            WHERE build_id=ANY(%s) AND c.search_vector @@ q
            ORDER BY ts_rank_cd(c.search_vector,q) DESC, c.chunk_id LIMIT %s
        """,
            (expr, builds, limit),
        ).fetchall()
    return conn.execute(
        """
        SELECT chunk_id,build_id FROM chunks
        WHERE build_id=ANY(%s) AND embedding IS NOT NULL
        ORDER BY embedding <=> %s::vector,chunk_id LIMIT %s
    """,
        (builds, vector_literal(vector), limit),
    ).fetchall()


def search(
    conn,
    user_id,
    query,
    kb_ids=None,
    limit=5,
    mode="hybrid",
    rerank=True,
    as_of=None,
    *,
    branches=None,
):
    if mode not in {"keyword", "vector", "hybrid"}:
        raise ValueError("检索模式无效。")
    query = query.strip()
    if not query or not 1 <= limit <= 100:
        return []
    revision = scope_revision(conn)
    versions = {
        v["build_id"]: v for v in visible_versions(conn, user_id, kb_ids, as_of)
    }
    if not versions:
        return []
    pool = max(limit, DEFAULT_POOL)
    parts = branches or [query]
    keywords, vectors = [], []
    if mode != "vector":
        keywords = [_retrieve(conn, text, list(versions), pool, None) for text in parts]
    if mode != "keyword":
        profile = embedding_profile()
        builds = [k for k, v in versions.items() if v["embedding_profile"] == profile]
        if builds:
            vectors = [
                _retrieve(conn, "", builds, pool, embedding)
                for embedding in embed(parts, profile, query=True)
            ]
    merged = fuse(interleave(keywords, pool), interleave(vectors, pool))
    if not merged or scope_revision(conn) != revision:
        return []
    # Fetch passage bodies only for the deduplicated pool, after the ACL check.
    candidates = merged[: pool if rerank else limit]
    details = conn.execute(
        """
        SELECT chunk_id,build_id,text,locator,requires_review FROM chunks
        WHERE build_id=ANY(%s) AND chunk_id=ANY(%s)
    """,
        (list(versions), [r["chunk_id"] for r in candidates]),
    ).fetchall()
    bodies = {row["chunk_id"]: row for row in details}
    combined = [
        {**versions[r["build_id"]], **r, **bodies[r["chunk_id"]]}
        for r in candidates
        if r["chunk_id"] in bodies
    ]
    if rerank:
        result = rerank_candidates(conn, user_id, query, combined, limit, as_of)
    else:
        result = _scoped(conn, user_id, combined, as_of)[:limit]
    return result if revision == scope_revision(conn) else []
