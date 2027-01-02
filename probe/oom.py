"""Temporary: does Docker report an out-of-memory kill after wait() returns?"""
import collections
import concurrent.futures as cf
import time

import docker

c = docker.from_env(timeout=60)
CODE = "x=[]\nwhile True:\n    x.append(bytearray(8<<20)); x[-1][::4096]=b'1'*len(x[-1][::4096])"


def one(_):
    k = c.containers.run("python:3.12-alpine", ["python", "-c", CODE], detach=True,
                         mem_limit=64 << 20, memswap_limit=64 << 20, network_mode="none")
    try:
        code = k.wait()["StatusCode"]
        t = time.monotonic()
        k.reload()
        first = seen = k.attrs["State"]["OOMKilled"]
        while not seen and time.monotonic() - t < 5:
            time.sleep(0.005)
            k.reload()
            seen = k.attrs["State"]["OOMKilled"]
        return code, first, seen, round((time.monotonic() - t) * 1000)
    finally:
        k.remove(force=True)


print(c.version()["Version"])
c.images.pull("python:3.12-alpine")
for workers in (1, 4):
    with cf.ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(one, range(250)))
    print(workers, "at a time:", collections.Counter(r[:3] for r in results))
    print("  ms until reported, when late:", sorted(r[3] for r in results if not r[1]))
