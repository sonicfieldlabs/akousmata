"""Time warm exact lookup on 1,000 distinct synthetic, precomputed 512-D clips."""

from hashlib import sha256
from tempfile import TemporaryDirectory
from time import perf_counter
import numpy as np
from akousmata_app.acoustic.index import Index, identity


def benchmark():
    rng = np.random.default_rng(37)
    space = dict(
        model="benchmark",
        revision="a" * 40,
        preprocessing_sha256="b" * 64,
        dimensions=512,
        pooling="fixture",
        metric="cosine",
    )
    inventory = {}
    queries = []
    with TemporaryDirectory() as root:
        index = Index(root)
        for n in range(1000):
            aid = f"record:{n}"
            sha = sha256(aid.encode()).hexdigest()
            inventory[aid] = dict(id=aid, sha256=sha, kind="memory")
            queries.append(dict(space=space, vector=rng.standard_normal(512).tolist()))
            index.save_asset(
                aid,
                identity(space),
                sha,
                [
                    dict(
                        embedding=queries[-1],
                        deployment_id="fixture",
                        receipt=dict(source_sha256=sha, start_seconds=0, end_seconds=10),
                    )
                ],
            )
        times = []
        for i in range(101):
            start = perf_counter()
            results = index.search(queries[i], inventory)
            times.append(1000 * (perf_counter() - start))
            assert results[0]["id"] == f"record:{i}"
        print(
            dict(
                cold_index_ms=times[0],
                warm_p95_ms=float(np.percentile(times[1:], 95)),
                eligible=len(inventory),
                queries=len(times) - 1,
            )
        )


if __name__ == "__main__":
    benchmark()
