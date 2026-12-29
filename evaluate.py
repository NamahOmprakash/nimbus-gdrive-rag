import json
from pathlib import Path

from connectors.drive import Local
from search.index import Index

root = Path("nimbus_sample_data")
questions = [
    s[2:] for s in (root / "README.txt").read_text().splitlines() if s.startswith("- ")
]
if __name__ == "__main__":
    index = Index("demo.sqlite", Local(root / "drive_upload"))
    print(index.sync(), flush=True)
    results = []
    for q in questions:
        r = index.ask(q)
        results.append({"query": q, "answer": r["answer"], "sources": r["sources"]})
        print(results[-1], flush=True)
    Path("examples.json").write_text(json.dumps(results, indent=2) + "\n")
