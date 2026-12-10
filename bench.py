#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""Measure the single-core cost of turning one random chunk into a prime, by chunk size."""
import os
import sys
import time

from model2primes import PAD_BITS, chunk_to_prime, prime_to_chunk

sizes = [int(s) for s in sys.argv[1:]] or [64, 256, 1024, 2048, 4096]
for size in sizes:
    trials = max(1, min(20, 40960 // size))
    t, gap = 0.0, 0
    for _ in range(trials):
        c = os.urandom(size)
        s = time.perf_counter()
        p = chunk_to_prime(c)
        t += time.perf_counter() - s
        gap += p & ((1 << PAD_BITS) - 1)  # the pad: the base's low bits are clear
        assert prime_to_chunk(p) == c
    per = t / trials
    print(f"{size:>6} B  ~{len(str(p)):>6} digits  {per:8.3f} s/prime  "
          f"gap {gap / trials:7.0f}  {size / per / 1024:9.2f} KiB/s/core", flush=True)
