import hashlib
import math
import re

DIM = 384
TOKEN = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]+")


def tokenize(text):
    words = [tok.replace("ё", "е") for tok in TOKEN.findall((text or "").lower())]
    bigrams = [f"{a}_{b}" for a, b in zip(words, words[1:])]
    return words + bigrams


def _bucket(token):
    digest = hashlib.sha256(token.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "little") % DIM


def document_frequency(texts):
    df = {}
    for text in texts:
        for token in set(tokenize(text)):
            df[token] = df.get(token, 0) + 1
    return df, len(texts)


def idf_map(texts):
    df, total = document_frequency(texts)
    return {token: math.log((total + 1) / (count + 1)) + 1.0 for token, count in df.items()}


def embed(text, idf):
    counts = {}
    for token in tokenize(text):
        counts[token] = counts.get(token, 0) + 1
    vector = [0.0] * DIM
    for token, count in counts.items():
        weight = (1.0 + math.log(count)) * float(idf.get(token, 1.0))
        vector[_bucket(token)] += weight
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


_SUFFIXES = (
    "иями", "ями", "ами", "ого", "ему", "ому", "ыми", "ими",
    "ость", "ение", "ения", "ать", "ять", "ить", "еть",
    "ую", "юю", "ая", "яя", "ое", "ее", "ые", "ие", "ой", "ый", "ий",
    "ов", "ев", "ам", "ям", "ах", "ях", "ом", "ем",
    "а", "я", "ы", "и", "у", "ю", "е", "о",
)


def _stem(token):
    for suffix in _SUFFIXES:
        if len(token) - len(suffix) >= 4 and token.endswith(suffix):
            return token[:-len(suffix)]
    return token


def lexical_overlap(query, text):
    left = {_stem(tok) for tok in tokenize(query) if "_" not in tok}
    right = {_stem(tok) for tok in tokenize(text) if "_" not in tok}
    if not left:
        return 0.0
    return len(left & right) / len(left)


def to_literal(vector):
    return "[" + ",".join(f"{value:.7f}" for value in vector) + "]"
