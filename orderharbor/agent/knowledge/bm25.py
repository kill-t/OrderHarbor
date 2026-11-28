import json
import math
import re
from collections import Counter
from pathlib import Path

TOKEN_RUNS = re.compile(r"[A-Za-z0-9-]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+")
POLICY_CORPUS = Path(__file__).with_name("policies_v2.json")


def terms(value: str):
    for run in TOKEN_RUNS.findall(value.lower()):
        if run.isascii():
            yield run
        else:
            for index, character in enumerate(run):
                yield character
                if index + 1 < len(run):
                    yield run[index:index + 2]


class Knowledge:
    mode = "bm25"

    def __init__(self, corpus: Path = POLICY_CORPUS):
        self.documents = json.loads(corpus.read_text(encoding="utf-8"))
        self.index = BM25([
            {"documentId": f'{document["ID"]}#{index}', "title": document["Title"],
             "category": document["Category"], "content": content}
            for document in self.documents
            for index, content in enumerate(rule_units(document["Content"]), start=1)
        ])

    def search(self, query: str, limit=32):
        return self.index.search(query, limit)

    async def retrieve(self, query: str):
        return self.search(query)


def rule_units(content):
    return [unit.strip() for unit in content.split("\n\n") if unit.strip()]


class BM25:
    def __init__(self, chunks):
        self.chunks = []
        self.frequency = Counter()
        for chunk in chunks:
            counts = Counter(terms(f'{chunk["title"]} {chunk["content"]}'))
            self.frequency.update(counts.keys())
            self.chunks.append((chunk, counts, sum(counts.values())))
        self.average = (sum(length for _, _, length in self.chunks) / len(self.chunks)
                        if self.chunks else 0) or 1

    def search(self, query: str, limit=32):
        weights = {
            term: math.log1p((len(self.chunks) - self.frequency[term] + 0.5) / (self.frequency[term] + 0.5))
            for term in sorted(set(terms(query)))
        }
        results = []
        for chunk, counts, length in self.chunks:
            norm = 1.2 * (0.25 + 0.75 * length / self.average)
            score = sum(weight * counts[term] * 2.2 / (counts[term] + norm) for term, weight in weights.items())
            if score > 0:
                results.append({**chunk, "score": score})
        results.sort(key=lambda chunk: (-chunk["score"], chunk["documentId"]))
        return results[:limit]


def fuse_ranks(limit, *rankings):
    results = {}
    for ranking in rankings:
        seen = set()
        for rank, item in enumerate(ranking, start=1):
            identifier = item["documentId"]
            if identifier in seen:
                continue
            seen.add(identifier)
            result = results.setdefault(identifier, {**item, "score": 0.0})
            result["score"] += 1 / (60 + rank)
    return sorted(results.values(), key=lambda item: (-item["score"], item["documentId"]))[:limit]
