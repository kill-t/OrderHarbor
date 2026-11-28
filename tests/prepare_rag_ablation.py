"""Export local embedding vectors for the retrieval ablation."""
import json
import argparse
from pathlib import Path
from sentence_transformers import SentenceTransformer

root = Path(__file__).resolve().parents[1]
parser = argparse.ArgumentParser()
parser.add_argument("--v2", action="store_true")
args = parser.parse_args()
fixtures = root / "tests/fixtures"
cases = json.loads((fixtures / ("retrieval_v2.json" if args.v2 else "rag_eval.json")).read_text(encoding="utf-8"))
document_path = root / "orderharbor/agent/knowledge/policies_v2.json" if args.v2 else fixtures / "rag_ablation_documents.json"
documents = json.loads(document_path.read_text(encoding="utf-8"))
model_name = "BAAI/bge-small-zh-v1.5"
revision = "7999e1d3359715c523056ef9478215996d62a620"
model = SentenceTransformer(model_name, revision=revision, device="cpu")
prefix = "为这个句子生成表示以用于检索相关文章："
texts = [d["Title"] + " " + d["Content"] for d in documents] + [prefix + c["query"] for c in cases]
vectors = model.encode(texts, normalize_embeddings=True, show_progress_bar=True).tolist()
output = {"model": model_name, "revision": revision, "queryPrefix": prefix, "documents": documents, "cases": cases, "documentVectors": vectors[:len(documents)], "queryVectors": vectors[len(documents):]}
(fixtures / ("retrieval_v2_vectors.json" if args.v2 else "rag_ablation_vectors.json")).write_text(json.dumps(output), encoding="utf-8")
