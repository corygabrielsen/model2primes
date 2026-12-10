#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""Encode any file as prime numbers; decode them back to the same bytes.

Formats (usage: README.md):

Chunk prime    p = (0x01 || chunk) * 2**PAD_BITS + c, c >= 0 minimal with p
               prime. Decode: drop the low PAD_BITS bits, then the marker.
Carmody prime  p = gzip(data) * 2**PAD_BITS + c. p's bytes gunzip to data.

encode output directory:
    primes.bin  Default. Per prime, in chunk order: byte length (unsigned
                LEB128), then big-endian bytes.
    primes.txt  --format hex. One lowercase hex prime per line.
    root.txt    Decimal Carmody prime of a JSON manifest: format, listing,
                chunk_size, pad_bits, size, sha256, count, primes_sha256.

**Completion.** root.txt exists only after encode finishes.
**Integrity.** decode keeps its output only if size, sha256, count and
primes_sha256 match the manifest.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import signal
import sys
import time
import zlib
from contextlib import nullcontext
from functools import partial
from itertools import batched
from multiprocessing import Pool
from pathlib import Path

import gmpy2

__version__ = "0.1.0"

PAD_BITS = 32  # low bits searched for a prime
MARKER = b"\x01"  # chunk prefix; preserves leading zero bytes
WINDOW_PER_JOB = 64  # chunks per worker per window; encode fsyncs once per window
POOL_CHUNKSIZE = 16  # chunks per worker message

# --------------------------------------------------------------- search ----


def next_prime_in_pad(base: int, pad_bits: int) -> int:
    """Smallest prime in [base, base + 2**pad_bits). RuntimeError if none."""
    p = int(gmpy2.next_prime(base - 1))
    if p - base >> pad_bits:
        raise RuntimeError(f"no prime in a {pad_bits}-bit pad; increase pad_bits")
    return p


def _int_bytes(n: int) -> bytes:
    """Minimal big-endian bytes of n."""
    return n.to_bytes((n.bit_length() + 7) // 8, "big")


def bytes_to_prime(raw: bytes, pad_bits: int) -> int:
    """Smallest prime with high bytes raw and pad_bits low bits of padding."""
    return next_prime_in_pad(int.from_bytes(raw, "big") << pad_bits, pad_bits)


# --------------------------------------------------------- chunk codec ----


def chunk_to_prime(chunk: bytes, pad_bits: int = PAD_BITS) -> int:
    """Chunk prime of chunk."""
    return bytes_to_prime(MARKER + chunk, pad_bits)


def prime_to_chunk(p: int, pad_bits: int = PAD_BITS) -> bytes:
    """Inverse of chunk_to_prime. ValueError if the marker is missing."""
    raw = _int_bytes(p >> pad_bits)
    if not raw.startswith(MARKER):
        raise ValueError("not a model2primes chunk prime (missing marker)")
    return raw[len(MARKER) :]


# ------------------------------------------------------------- carmody ----


def carmody_encode(data: bytes) -> int:
    """Carmody prime of data."""
    return bytes_to_prime(gzip.compress(data, compresslevel=9, mtime=0), PAD_BITS)


def carmody_decode(p: int) -> bytes:
    """Inverse of carmody_encode."""
    d = zlib.decompressobj(wbits=31)  # gzip; trailing padding stays in unused_data
    out = d.decompress(_int_bytes(p))
    if not d.eof:
        raise ValueError("gzip stream truncated")
    return out


def write_prime(path: Path, p: int) -> int:
    """Write p in decimal; return its digit count."""
    digits = str(p)
    path.write_text(digits + "\n")
    return len(digits)


def read_prime(path: Path) -> int:
    """Inverse of write_prime."""
    return int(path.read_text())


def write_root(path: Path, manifest: dict) -> int:
    """Write manifest as a decimal Carmody prime of compact JSON; return its digit count."""
    return write_prime(path, carmody_encode(json.dumps(manifest, separators=(",", ":")).encode()))


def read_root(path: Path) -> dict:
    """Inverse of write_root."""
    return json.loads(carmody_decode(read_prime(path)))


# ------------------------------------------------------------ listings ----
# Prime list formats. A record is one prime's bytes in the file.
# read() ignores an incomplete last record.


class HexListing:
    """primes.txt: one lowercase hex prime per line."""
    name, file = "hex", "primes.txt"

    @staticmethod
    def record(p: int) -> bytes:
        return format(p, "x").encode() + b"\n"

    @staticmethod
    def read(f):
        """Yield (prime, record) per complete record."""
        for line in f:
            if not line.endswith(b"\n"):
                return
            yield int(line, 16), line


class BinListing:
    """primes.bin: byte length (unsigned LEB128), then big-endian bytes, per prime."""
    name, file = "bin", "primes.bin"

    @staticmethod
    def record(p: int) -> bytes:
        body = _int_bytes(p)
        n, head = len(body), bytearray()
        while True:
            byte, n = n & 0x7F, n >> 7
            head.append(byte | (0x80 if n else 0))
            if not n:
                return bytes(head) + body

    @staticmethod
    def read(f):
        """Yield (prime, record) per complete record."""
        while True:
            head, n, shift = bytearray(), 0, 0
            while True:
                b = f.read(1)
                if not b:
                    return  # EOF, possibly mid-length
                head += b
                n |= (b[0] & 0x7F) << shift
                shift += 7
                if not b[0] & 0x80:
                    break
            body = f.read(n)
            if len(body) < n:
                return  # incomplete last record
            yield int.from_bytes(body, "big"), bytes(head) + body


LISTINGS = {c.name: c for c in (HexListing, BinListing)}


def read_chunks(f, codec, pad_bits: int):
    """Yield (index, prime, chunk, record) per complete record.

    ValueError names a malformed record.
    """
    i = 0
    try:
        for p, rec in codec.read(f):
            yield i, p, prime_to_chunk(p, pad_bits), rec
            i += 1
    except ValueError as e:
        raise ValueError(f"record {i}: {e}") from None


class Digest:
    """Running size, sha256, count and primes_sha256: the manifest's data fields."""

    def __init__(self):
        self.data, self.listing = hashlib.sha256(), hashlib.sha256()
        self.count = self.size = 0

    def add(self, chunk: bytes, rec: bytes):
        self.data.update(chunk)
        self.listing.update(rec)
        self.count += 1
        self.size += len(chunk)

    def fields(self) -> dict:
        return {"size": self.size, "sha256": self.data.hexdigest(),
                "count": self.count, "primes_sha256": self.listing.hexdigest()}


# ----------------------------------------------------------------- cli ----


def cmd_carmody(a):
    """carmody: file -> one decimal prime."""
    data = Path(a.input).read_bytes()
    t = time.perf_counter()
    p = carmody_encode(data)
    dt = time.perf_counter() - t
    digits = write_prime(Path(a.output), p)
    assert carmody_decode(p) == data
    print(f"{digits}-digit prime ({dt:.2f}s) -> {a.output}", file=sys.stderr)
    print(f"decode: model2primes uncarmody {a.output}, or with only python3 and gunzip: "
          "github.com/corygabrielsen/model2primes#one-prime-small-files", file=sys.stderr)


def cmd_uncarmody(a):
    """uncarmody: decimal prime -> file on stdout."""
    sys.stdout.buffer.write(carmody_decode(read_prime(Path(a.input))))


def _ignore_sigint():
    # Worker initializer: only the parent handles Ctrl-C. Otherwise the pool hangs.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _pool(jobs: int):
    """Worker pool that ignores Ctrl-C."""
    return Pool(jobs, initializer=_ignore_sigint)


def _pipelined(pool, fn, batches, key=None):
    """Yield (batch, fn over each item or key(item)), in order. Workers run one batch ahead."""
    pending = None
    for batch in batches:
        submitted = batch, pool.imap(fn, map(key, batch) if key else batch, POOL_CHUNKSIZE)
        if pending:
            yield pending
        pending = submitted
    if pending:
        yield pending


def _verified(pool, records, window: int):
    """Pass read_chunks tuples through, BPSW-testing each prime in pool. ValueError on failure."""
    for batch, oks in _pipelined(pool, gmpy2.is_bpsw_prp, batched(records, window),
                                 key=lambda r: r[1]):
        for record, ok in zip(batch, oks):
            if not ok:
                raise ValueError(f"record {record[0]}: not a probable prime")
            yield record


class _Progress:
    """Print progress, rate and ETA to stderr every 10 s and at the end.

    start: chunks done before this run.
    """

    def __init__(self, total: int, chunk_size: int, start: int):
        self.total, self.cs, self.start = total, chunk_size, start
        self.t0 = self.last = time.perf_counter()

    def __call__(self, done: int):
        now = time.perf_counter()
        if now - self.last <= 10 and done != self.total:
            return
        self.last = now
        rate = (done - self.start) * self.cs / (now - self.t0)
        print(f"  {done}/{self.total} chunks ({100 * done / self.total:.1f}%), "
              f"{rate / 1024:.1f} KiB/s, eta {(self.total - done) * self.cs / rate / 3600:.2f} h",
              file=sys.stderr)


def _resume(listing_path: Path, codec, chunks, pad: int, digest: Digest):
    """Resume an interrupted encode.

    Consume one chunk per existing record into digest, then truncate after the
    last complete record. ValueError names the first record that doesn't match
    its chunk.
    """
    if not listing_path.exists():
        return
    kept_bytes = 0
    with open(listing_path, "rb") as old:
        for i, _, chunk, rec in read_chunks(old, codec, pad):
            if next(chunks, None) != chunk:
                raise ValueError(f"record {i}: different bytes")
            digest.add(chunk, rec)
            kept_bytes += len(rec)
    os.truncate(listing_path, kept_bytes)


def cmd_encode(a):
    """encode: file -> chunk primes, then root prime. Resumes."""
    src, out = Path(a.input), Path(a.output)
    out.mkdir(parents=True, exist_ok=True)
    codec = LISTINGS[a.format]
    for other in LISTINGS.values():
        if other is not codec and (out / other.file).exists():
            sys.exit(f"{out / other.file} exists from a {other.name}-format run; "
                     f"use --format {other.name} or delete it")
    listing_path, root_path = out / codec.file, out / "root.txt"
    root_path.unlink(missing_ok=True)  # root.txt exists only after a finished run
    cs, pad = a.chunk_size, a.pad_bits
    n = -(-src.stat().st_size // cs)  # ceil
    digest = Digest()

    t0 = time.perf_counter()
    try:
        with open(src, "rb") as f, _pool(a.jobs) as pool:
            chunks = iter(partial(f.read, cs), b"")
            try:
                _resume(listing_path, codec, chunks, pad, digest)
            except ValueError as e:
                sys.exit(f"{listing_path} ({e}) does not match {src} at --chunk-size {cs} "
                         f"--pad-bits {pad}; delete it to start over")
            if digest.count:
                print(f"resuming after {digest.count}/{n} chunks", file=sys.stderr)
            progress = _Progress(n, cs, digest.count)

            find = partial(chunk_to_prime, pad_bits=pad)
            windows = batched(chunks, a.jobs * WINDOW_PER_JOB)
            with open(listing_path, "ab") as lst:
                for batch, primes in _pipelined(pool, find, windows):
                    for chunk, p in zip(batch, primes):
                        rec = codec.record(p)
                        lst.write(rec)
                        digest.add(chunk, rec)
                    lst.flush()
                    os.fsync(lst.fileno())
                    progress(digest.count)
    except KeyboardInterrupt:
        sys.exit(f"\ninterrupted; {listing_path} keeps every finished window, rerun to resume")

    # Fixed-size manifest: the root prime is ~500 digits for any input size.
    digits = write_root(root_path, {
        "format": "model2primes/1", "listing": codec.name, "chunk_size": cs, "pad_bits": pad,
        **digest.fields()})
    print(f"{n} primes, {time.perf_counter() - t0:.1f}s; root prime: {digits} digits -> {out}/",
          file=sys.stderr)


def cmd_decode(a):
    """decode: encode output directory -> file."""
    d, out = Path(a.input), Path(a.output)
    root_path = d / "root.txt"
    if not root_path.exists():
        sys.exit(f"{root_path} missing: encode did not finish (rerun it to resume)")
    m = read_root(root_path)
    codec = LISTINGS[m["listing"]]
    if not (d / codec.file).exists():
        sys.exit(f"{d / codec.file} missing: the root prime names a {codec.name}-format list")
    mismatch = f"{codec.file} does not match the root prime"

    # Write .partial; rename only if every Digest field matches the manifest.
    tmp = out.with_name(out.name + ".partial")
    digest = Digest()
    try:
        with (open(d / codec.file, "rb") as lst, open(tmp, "wb") as o,
              _pool(a.jobs) if a.verify else nullcontext() as pool):
            records = read_chunks(lst, codec, m["pad_bits"])
            if pool:
                records = _verified(pool, records, a.jobs * WINDOW_PER_JOB)
            for _, _, chunk, rec in records:
                o.write(chunk)
                digest.add(chunk, rec)
        if differ := [k for k, v in digest.fields().items() if m[k] != v]:
            sys.exit(f"{mismatch} ({', '.join(differ)} differ)")
        tmp.replace(out)
    except ValueError as e:
        sys.exit(f"{mismatch} ({e})")
    finally:
        tmp.unlink(missing_ok=True)
    print(f"ok: {digest.size} bytes, sha256 {m['sha256'][:16]}…", file=sys.stderr)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(required=True)
    io = argparse.ArgumentParser(add_help=False)
    io.add_argument("input")
    io.add_argument("output")
    jobs = argparse.ArgumentParser(add_help=False)
    jobs.add_argument("-j", "--jobs", type=int, default=os.cpu_count(),
                      help="worker processes (default: all cores)")

    s = sub.add_parser("carmody", parents=[io], help="file -> one decimal prime (gzip + pad, Carmody 2001)")
    s.set_defaults(fn=cmd_carmody)

    s = sub.add_parser("uncarmody", help="decimal prime -> original file on stdout")
    s.add_argument("input")
    s.set_defaults(fn=cmd_uncarmody)

    s = sub.add_parser("encode", parents=[io, jobs],
                       help="large file -> directory of chunk primes + root prime (streams; resumes if interrupted)")
    s.add_argument("--chunk-size", type=int, default=64,
                   help="bytes per prime (default 64; cost per byte grows ~quadratically with size)")
    s.add_argument("--pad-bits", type=int, default=PAD_BITS,
                   help=f"low bits searched to make each chunk prime (default {PAD_BITS})")
    s.add_argument("--format", choices=sorted(LISTINGS), default="bin",
                   help="prime list: bin (length-prefixed bytes, default) or hex (one per line)")
    s.set_defaults(fn=cmd_encode)

    s = sub.add_parser("decode", parents=[io, jobs], help="directory from `encode` -> original file")
    s.add_argument("--verify", action="store_true", help="re-check every prime with BPSW, in parallel")
    s.set_defaults(fn=cmd_decode)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
