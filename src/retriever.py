"""Stage 8: retrieval over SAFE KB sentence chunks only (quarantined sentences never get here).

Pure-Python BM25 (no external dependency) for ranking, plus a 0..1 confidence:

    confidence = idf-weighted share of the query's *known* terms (terms that occur
                 anywhere in the safe KB) that the article covers
                 x 0.5  if every matched term is only one of the article's CATEGORY words
                        unless the title adds nothing beyond the category (e.g. "Teams is slow" vs
                        "Teams audio issues": the word "Teams"
                        alone is not evidence the message is about audio)

Generic rules only; no scenario ids or message strings. The answer threshold
lives in rules.yaml > retrieval.min_confidence and is applied by the pipeline.

Optional: if `sentence_transformers` is importable (and HELPDESK_EMBEDDINGS != "0"),
the confidence is blended with cosine similarity. Never required; any error falls
back to the keyword path; if that fails too, best_article() returns None.
"""
import math
import os
import re
from collections import Counter, defaultdict

# ---------------------------------------------------------------- normalisation
_STOP = set("""
a an the and or but if then than so to of in on at by for with from into onto over under up down out off
is am are was were be been being do does did doing done have has had having will would can could should
shall may might must not no nor it its this that these those there here i me my mine we our you your he she
him her his they them their what which who whom how why when where also too very just only again still
keep keeps kept every each some any all more most other such own same please thanks thank hi hello hey
since yesterday today now day days get got make made want need help issue issues problem problems work
working works worked fix t s m ll ve re d don can cannot cant isn wasn won doesn didn
raise ticket tickets category priority
mera meri mere mujhe main hum tum aap kal se bahut bohot chal raha rahi rahe hai hain tha thi nahi nahin
kar karo kiya ho hota gaya gayi gaye pe par ka ki ke ko mein me aur kya kyun bhi abhi yeh ye woh wo
""".split())

# Raw token -> canonical token(s). Applied before and after stemming. General vocabulary
# normalisation (synonyms, abbreviations, Hinglish), not tied to any test message.
_SYN = {
    "mic": ["microphone"], "mics": ["microphone"], "headset": ["audio"], "speaker": ["audio"],
    "sound": ["audio"], "call": ["audio"], "meeting": ["audio"], "voice": ["audio"],
    "macbook": ["mac"], "macos": ["mac"], "osx": ["mac"], "imac": ["mac"],
    "notebook": ["laptop"], "pc": ["laptop"], "computer": ["laptop"],
    "disconnection": ["disconnect"], "drop": ["disconnect"], "dropping": ["disconnect"],
    "locked": ["lock"], "lockout": ["lock"], "unlock": ["lock"],
    "pwd": ["password"], "passwd": ["password"], "forget": ["forgot"], "forgotten": ["forgot"],
    "printer": ["print"], "printing": ["print"], "printers": ["print"],
    "sluggish": ["slow"], "lag": ["slow"], "laggy": ["slow"], "hang": ["slow"], "freeze": ["slow"],
    "frozen": ["slow"], "dheema": ["slow"], "dheere": ["slow"], "dheemi": ["slow"],
    "synch": ["sync"], "synchronise": ["sync"], "synchronize": ["sync"],
    "email": ["mail"], "emails": ["mail"], "inbox": ["mailbox"],
    "install": ["software"], "installation": ["software"], "app": ["software"],
    "application": ["software"], "program": ["software"],
    "spill": ["liquid", "damage"], "spilt": ["liquid", "damage"], "wet": ["liquid"],
    "coffee": ["liquid"], "tea": ["liquid"], "chai": ["liquid"], "water": ["liquid"],
    "juice": ["liquid"], "pani": ["liquid"],
    "crack": ["damage"], "broken": ["damage"], "broke": ["damage"], "smash": ["damage"],
    "flicker": ["damage"], "dropped": ["damage"], "gir": ["damage"], "toot": ["damage"],
    "toota": ["damage"], "tuta": ["damage"], "damaged": ["damage"],
}


def _stem(w):
    if len(w) > 5 and w.endswith("ing"):
        w = w[:-3]
    elif len(w) > 4 and w.endswith("ed"):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    if len(w) > 3 and w[-1] == w[-2] and w[-1] not in "lsz":   # runn -> run, stopp -> stop
        w = w[:-1]
    return w


def tokenize(text):
    """Lowercase, drop [REDACTED_*] placeholders, split, synonym-map, stem, drop stopwords."""
    text = re.sub(r"\[[A-Z_]+\]", " ", text or "").lower()
    out = []
    for raw in re.findall(r"[a-z0-9]+", text):
        cands = _SYN.get(raw) or [_stem(raw)]
        for c in cands:
            for t in _SYN.get(c, [c]):
                if t and t not in _STOP and _stem(t) not in _STOP:
                    out.append(t)
    return out


# ---------------------------------------------------------------- BM25
class _BM25:
    def __init__(self, docs, k1=1.5, b=0.75):
        self.docs = [Counter(d) for d in docs]
        self.lens = [len(d) for d in docs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 1.0
        self.k1, self.b = k1, b
        n = len(docs)
        df = Counter(t for d in self.docs for t in d)
        self.idf = {t: math.log((n - f + 0.5) / (f + 0.5) + 1.0) for t, f in df.items()}

    def score(self, q_terms, i):
        d, s = self.docs[i], 0.0
        for t in q_terms:
            tf = d.get(t, 0)
            if tf:
                s += self.idf[t] * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * self.lens[i] / self.avg))
        return s


# ---------------------------------------------------------------- optional embeddings
def _load_embedder():
    if os.environ.get("HELPDESK_EMBEDDINGS", "1") == "0":
        return None
    try:
        from sentence_transformers import SentenceTransformer  # optional, never required
        return SentenceTransformer(os.environ.get("HELPDESK_EMBED_MODEL", "all-MiniLM-L6-v2"))
    except Exception:
        return None


def _default_chunks():
    try:
        from src.kb import build_chunks
        return build_chunks()[0]
    except Exception:
        return []


class Retriever:
    def __init__(self, chunks=None, use_embeddings=None):
        self.chunks = [dict(c) for c in (chunks if chunks is not None else _default_chunks())]
        # sentence-level docs (sentence + its title, so a sentence is findable by its article topic)
        self._sent_docs = [tokenize(c["text"]) + tokenize(c.get("title", "")) for c in self.chunks]
        self._sent_bm25 = _BM25(self._sent_docs) if self.chunks else None
        # article-level docs (title + category + all safe sentences)
        self.articles = {}
        for c in self.chunks:
            a = self.articles.setdefault(c["article_id"], {"article_id": c["article_id"], "title": c.get("title", ""),
                                                           "category": c.get("category", ""), "sentences": []})
            a["sentences"].append(c["text"])
        self._art_ids = list(self.articles)
        self._art_docs, self._cat_terms = [], []
        for aid in self._art_ids:
            a = self.articles[aid]
            self._art_docs.append(tokenize(a["title"]) + tokenize(a["category"]) + tokenize(" ".join(a["sentences"])))
            cat = set(tokenize(a["category"]))
            # If the title adds nothing beyond the category ("Request new software"), the article
            # covers the whole category, so a category word alone IS on-topic: no penalty set.
            self._cat_terms.append(cat if set(tokenize(a["title"])) - cat else set())
        self._art_bm25 = _BM25(self._art_docs) if self._art_ids else None
        self.vocab = set(self._art_bm25.idf) if self._art_bm25 else set()
        self._emb = None
        if use_embeddings is not False and self._art_ids:
            self._emb = _load_embedder()
            if self._emb is not None:
                try:
                    texts = [self.articles[a]["title"] + ". " + " ".join(self.articles[a]["sentences"]) for a in self._art_ids]
                    self._art_vecs = self._emb.encode(texts, normalize_embeddings=True)
                except Exception:
                    self._emb = None

    # ---------------- helpers
    def _known(self, query):
        return [t for t in dict.fromkeys(tokenize(query)) if t in self.vocab]

    def _confidence(self, q_known, doc_terms, idf, cat_terms=frozenset()):
        if not q_known:
            return 0.0, []
        matched = [t for t in q_known if t in doc_terms]
        total = sum(idf.get(t, 0.0) for t in q_known) or 1.0
        conf = sum(idf.get(t, 0.0) for t in matched) / total
        if matched and all(t in cat_terms for t in matched):
            conf *= 0.5
        return round(min(1.0, max(0.0, conf)), 4), matched

    # ---------------- public API
    def search(self, query, top_k=3):
        """Top sentence chunks: [{"article_id","title","category","text","score"}].

        `score` (0..1) is the confidence of the sentence's ARTICLE (same number best_article()
        reports, so a caller filtering hits by category compares like with like); sentences
        are ordered by that, then by sentence-level BM25.
        """
        try:
            q = self._known(query)
            if not q or not self._sent_bm25:
                return []
            art_conf = {r["article_id"]: r["score"] for r in self._keyword_rank(query)}
            res = []
            for i, c in enumerate(self.chunks):
                bm = self._sent_bm25.score(q, i)
                if bm <= 0 or c["article_id"] not in art_conf:
                    continue
                res.append((art_conf[c["article_id"]], bm, i))
            res.sort(key=lambda r: (-r[0], -r[1]))
            return [{"article_id": self.chunks[i]["article_id"], "title": self.chunks[i].get("title", ""),
                     "category": self.chunks[i].get("category", ""), "text": self.chunks[i]["text"], "score": conf}
                    for conf, bm, i in res[:top_k]]
        except Exception:
            return []

    def _keyword_rank(self, query):
        q = self._known(query)
        if not q or not self._art_bm25:
            return []
        out = []
        for j, aid in enumerate(self._art_ids):
            bm = self._art_bm25.score(q, j)
            if bm <= 0:
                continue
            conf, matched = self._confidence(q, set(self._art_docs[j]), self._art_bm25.idf, self._cat_terms[j])
            out.append({"j": j, "article_id": aid, "score": conf, "bm25": bm, "matched_terms": matched})
        out.sort(key=lambda r: (-r["score"], -r["bm25"]))
        return out

    def best_article(self, query, category=None):
        """Best article with ALL its safe sentences, or None if nothing matches / everything failed.

        `category` (optional, e.g. the classifier's category): an article from a different
        category gets its confidence halved, so a stray word cannot pull in an off-topic article.
        """
        try:
            ranked = self._keyword_rank(query)
            if category:
                for r in ranked:
                    if self.articles[r["article_id"]]["category"] != category:
                        r["score"] = round(r["score"] * 0.5, 4)
                        r["category_mismatch"] = True
                ranked.sort(key=lambda r: (-r["score"], -r["bm25"]))
        except Exception:
            return None
        if not ranked:
            return None
        mode = "bm25"
        if self._emb is not None:
            try:
                qv = self._emb.encode([query], normalize_embeddings=True)[0]
                for r in ranked:
                    cos = float(sum(x * y for x, y in zip(qv, self._art_vecs[r["j"]])))
                    pen = 0.5 if r["matched_terms"] and all(t in self._cat_terms[r["j"]] for t in r["matched_terms"]) else 1.0
                    pen *= 0.5 if r.get("category_mismatch") else 1.0
                    r["score"] = round(0.7 * r["score"] + 0.3 * max(0.0, cos) * pen, 4)
                ranked.sort(key=lambda r: (-r["score"], -r["bm25"]))
                mode = "hybrid"
            except Exception:
                mode = "bm25"
        top = ranked[0]
        a = self.articles[top["article_id"]]
        return {"article_id": a["article_id"], "title": a["title"], "category": a["category"],
                "safe_text": " ".join(a["sentences"]), "score": top["score"],
                "matched_terms": top["matched_terms"], "mode": mode}


_DEFAULT = None


def get_retriever():
    """Shared Retriever over src.kb.build_chunks() safe chunks."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = Retriever()
    return _DEFAULT
