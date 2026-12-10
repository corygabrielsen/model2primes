#!/usr/bin/env python3
# SPDX-License-Identifier: 0BSD
"""model2primes: encode arbitrary bytes as prime numbers, and decode them back.

Format reference; README.md has the background, usage, costs and caveats.

One chunk:  p = (0x01 || chunk) * 2^PAD_BITS + c,  smallest c >= 0 with p prime.
            The marker keeps leading zero bytes; decoding drops the low PAD_BITS
            and the marker.

Carmody:    p = gzip(file) * 2^PAD_BITS + c. gunzip ignores the c bytes as
            trailing garbage, so p's bytes gunzip back to the file.

encode/decode directory:
    primes.bin   default (--format bin): each prime as an unsigned LEB128 byte
                 length, then its big-endian bytes, in chunk order
    primes.txt   --format hex: one prime per line in lowercase hex
    root.txt     a Carmody prime of a JSON header: format, listing (bin or hex),
                 chunk_size, pad_bits, size, sha256, count, primes_sha256
                 (SHA-256 of the prime list)

Invariants: root.txt exists only after encode finished; it names the prime
list's format; decode publishes output only if the Digest matches root.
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

PAD_BITS = 32
MARKER = b"\x01"
WINDOW_PER_JOB = 64  # chunks in flight per worker: bounds memory, sets fsync cadence
POOL_CHUNKSIZE = 16  # tasks per IPC round trip

# --------------------------------------------------------------- search ----


def next_prime_in_pad(base: int, pad_bits: int) -> int:
    """Smallest prime base + c with 0 <= c < 2^pad_bits (base has its low pad_bits clear)."""
    p = int(gmpy2.next_prime(base - 1))
    if p - base >> pad_bits:
        raise RuntimeError(f"no prime in a {pad_bits}-bit pad; increase pad_bits")
    return p


def _int_bytes(n: int) -> bytes:
    return n.to_bytes((n.bit_length() + 7) // 8, "big")


def bytes_to_prime(raw: bytes, pad_bits: int) -> int:
    """Smallest prime whose high bytes are raw, followed by pad_bits of padding."""
    return next_prime_in_pad(int.from_bytes(raw, "big") << pad_bits, pad_bits)


# --------------------------------------------------------- chunk codec ----


def chunk_to_prime(chunk: bytes, pad_bits: int = PAD_BITS) -> int:
    return bytes_to_prime(MARKER + chunk, pad_bits)


def prime_to_chunk(p: int, pad_bits: int = PAD_BITS) -> bytes:
    raw = _int_bytes(p >> pad_bits)
    if not raw.startswith(MARKER):
        raise ValueError("not a model2primes chunk prime (missing marker)")
    return raw[len(MARKER) :]


# ------------------------------------------------------------- carmody ----


def carmody_encode(data: bytes) -> int:
    return bytes_to_prime(gzip.compress(data, compresslevel=9, mtime=0), PAD_BITS)


def carmody_decode(p: int) -> bytes:
    d = zlib.decompressobj(wbits=31)  # gzip, one member; trailing garbage left in unused_data
    out = d.decompress(_int_bytes(p))
    if not d.eof:
        raise ValueError("gzip stream truncated")
    return out


def write_prime(path: Path, p: int) -> int:
    """Write p in decimal; returns its digit count."""
    digits = str(p)
    path.write_text(digits + "\n")
    return len(digits)


def read_prime(path: Path) -> int:
    return int(path.read_text())


def write_root(path: Path, manifest: dict) -> int:
    """Store manifest as a Carmody prime; returns its digit count."""
    return write_prime(path, carmody_encode(json.dumps(manifest, separators=(",", ":")).encode()))


def read_root(path: Path) -> dict:
    return json.loads(carmody_decode(read_prime(path)))


# ------------------------------------------------------------ listings ----


class HexListing:
    """One prime per line, lowercase hex: readable, twice the size of binary."""
    name, file = "hex", "primes.txt"

    @staticmethod
    def record(p: int) -> bytes:
        return format(p, "x").encode() + b"\n"

    @staticmethod
    def read(f):
        """Yield (prime, record bytes) for each complete record; stop at a torn tail."""
        for line in f:
            if not line.endswith(b"\n"):
                return
            yield int(line, 16), line


class BinListing:
    """Each prime as an unsigned LEB128 byte length, then its big-endian bytes."""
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
        """Yield (prime, record bytes) for each complete record; stop at a torn tail."""
        while True:
            head, n, shift = bytearray(), 0, 0
            while True:
                b = f.read(1)
                if not b:
                    return  # clean EOF before a record, or torn length
                head += b
                n |= (b[0] & 0x7F) << shift
                shift += 7
                if not b[0] & 0x80:
                    break
            body = f.read(n)
            if len(body) < n:
                return
            yield int.from_bytes(body, "big"), bytes(head) + body


LISTINGS = {c.name: c for c in (HexListing, BinListing)}


def read_chunks(f, codec, pad_bits: int):
    """Yield (index, prime, chunk, record bytes) per complete record. Raises
    ValueError naming the record for a line that is not hex or a prime with no marker."""
    i = 0
    try:
        for p, rec in codec.read(f):
            yield i, p, prime_to_chunk(p, pad_bits), rec
            i += 1
    except ValueError as e:
        raise ValueError(f"record {i}: {e}") from None


class Digest:
    """The root prime's commitment, accumulated one (chunk, record) at a time."""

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
    data = Path(a.input).read_bytes()
    t = time.perf_counter()
    p = carmody_encode(data)
    dt = time.perf_counter() - t
    digits = write_prime(Path(a.output), p)
    assert carmody_decode(p) == data
    print(f"{digits}-digit prime ({dt:.2f}s) -> {a.output}", file=sys.stderr)
    print(f"decode: model2primes.py uncarmody {a.output}, or with only python3 and gunzip "
          "as shown in README.md", file=sys.stderr)


def cmd_uncarmody(a):
    sys.stdout.buffer.write(carmody_decode(read_prime(Path(a.input))))


def _ignore_sigint():
    # Workers ignore Ctrl-C; the parent alone handles it, so the pool never hangs.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _pool(jobs: int):
    return Pool(jobs, initializer=_ignore_sigint)


def _pipelined(pool, fn, batches, key=None):
    """Yield (batch, results of fn over each item, or over key(item)) one batch
    behind submission: workers already have the next batch while the caller
    handles this one."""
    pending = None
    for batch in batches:
        submitted = batch, pool.imap(fn, map(key, batch) if key else batch, POOL_CHUNKSIZE)
        if pending:
            yield pending
        pending = submitted
    if pending:
        yield pending


def _verified(pool, records, window: int):
    """Pass read_chunks records through, BPSW-checking each prime in pool one
    window ahead. Raises ValueError at the first composite."""
    for batch, oks in _pipelined(pool, gmpy2.is_bpsw_prp, batched(records, window),
                                 key=lambda r: r[1]):
        for record, ok in zip(batch, oks):
            if not ok:
                raise ValueError(f"record {record[0]}: not a probable prime")
            yield record


class _Progress:
    """Report done/total, rate and ETA at most every 10 s, and at the end."""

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
    """Stream an earlier run's records into digest, checking each decodes to the
    next input chunk, then cut off any torn record. Raises ValueError naming the
    first record that does not match."""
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
    src, out = Path(a.input), Path(a.output)
    out.mkdir(parents=True, exist_ok=True)
    codec = LISTINGS[a.format]
    for other in LISTINGS.values():
        if other is not codec and (out / other.file).exists():
            sys.exit(f"{out / other.file} exists from a {other.name}-format run; "
                     f"use --format {other.name} or delete it")
    listing_path, root_path = out / codec.file, out / "root.txt"
    root_path.unlink(missing_ok=True)  # root.txt present <=> run complete
    cs, pad = a.chunk_size, a.pad_bits
    n = -(-src.stat().st_size // cs)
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

    # The root prime encodes a fixed-size header, not a per-chunk list: it commits
    # to the prime list by hash, so it stays ~500 digits whatever the input size.
    digits = write_root(root_path, {
        "format": "model2primes/1", "listing": codec.name, "chunk_size": cs, "pad_bits": pad,
        **digest.fields()})
    print(f"{n} primes, {time.perf_counter() - t0:.1f}s; root prime: {digits} digits -> {out}/",
          file=sys.stderr)


def cmd_decode(a):
    d, out = Path(a.input), Path(a.output)
    root_path = d / "root.txt"
    if not root_path.exists():
        sys.exit(f"{root_path} missing: encode did not finish (rerun it to resume)")
    m = read_root(root_path)
    codec = LISTINGS[m["listing"]]
    if not (d / codec.file).exists():
        sys.exit(f"{d / codec.file} missing: the root prime names a {codec.name}-format list")
    mismatch = f"{codec.file} does not match the root prime"

    # One pass: decode into a .partial file while hashing, publish only if the
    # digest matches the root. The .partial never outlives this call.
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
    sub = ap.add_subparsers(required=True)
    io = argparse.ArgumentParser(add_help=False)
    io.add_argument("input")
    io.add_argument("output")
    jobs = argparse.ArgumentParser(add_help=False)
    jobs.add_argument("-j", "--jobs", type=int, default=os.cpu_count(), help="worker processes")

    s = sub.add_parser("carmody", parents=[io], help="file -> one decimal prime (gzip + pad, Carmody 2001)")
    s.set_defaults(fn=cmd_carmody)

    s = sub.add_parser("uncarmody", help="decimal prime -> original file on stdout")
    s.add_argument("input")
    s.set_defaults(fn=cmd_uncarmody)

    s = sub.add_parser("encode", parents=[io, jobs],
                       help="large file -> directory of chunk primes + root prime (streams; resumes if interrupted)")
    s.add_argument("--chunk-size", type=int, default=64,
                   help="bytes per prime (default 64; cost per byte grows ~quadratically with size)")
    s.add_argument("--pad-bits", type=int, default=PAD_BITS)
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
