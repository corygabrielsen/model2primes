# SPDX-License-Identifier: 0BSD
"""Tests for model2primes: chunk codec, Carmody mode, and the streaming container."""
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import gmpy2
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import model2primes  # noqa: E402


CLI = [sys.executable, str(ROOT / "model2primes.py")]


def cli(*args, check=True):
    return subprocess.run([*CLI, *map(str, args)], capture_output=True, text=True, check=check)


def paths(tmp_path, data: bytes):
    """(input, output dir, decoded file) under tmp_path, with the input written."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    src, out, back = tmp_path / "in.bin", tmp_path / "out", tmp_path / "back.bin"
    src.write_bytes(data)
    return src, out, back


def encoded(tmp_path, data: bytes, *encode_args):
    src, out, back = paths(tmp_path, data)
    cli("encode", src, out, *encode_args)
    return src, out, back


def read_listing(path, fmt):
    """[(prime, record bytes), ...] for every complete record in a prime list."""
    with open(path, "rb") as f:
        return list(model2primes.LISTINGS[fmt].read(f))


FORMATS = pytest.mark.parametrize("fmt", sorted(model2primes.LISTINGS))


# ---------------------------------------------------------- chunk codec ----

@pytest.mark.parametrize("chunk", [b"", b"\x00", b"\x00\x00\x00abc", b"\xff" * 64, os.urandom(128)])
def test_chunk_roundtrip_and_primality(chunk):
    p = model2primes.chunk_to_prime(chunk)
    assert gmpy2.is_prime(p, 25)
    assert model2primes.prime_to_chunk(p) == chunk


def test_chunk_prime_is_smallest_in_pad():
    chunk = b"model2primes"
    p = model2primes.chunk_to_prime(chunk)
    base = int.from_bytes(model2primes.MARKER + chunk, "big") << model2primes.PAD_BITS
    assert p == gmpy2.next_prime(base)


# small bases, reachable with a small --pad-bits
@pytest.mark.parametrize("base,pad_bits,expected", [(256, 8, 257), (1024, 10, 1031), (1 << 16, 16, 65537)])
def test_small_bases(base, pad_bits, expected):
    assert model2primes.next_prime_in_pad(base, pad_bits) == expected


def test_no_prime_in_pad_raises():
    with pytest.raises(RuntimeError):
        model2primes.next_prime_in_pad(24, 1)  # 24 and 25 are both composite


def test_prime_to_chunk_rejects_missing_marker():
    with pytest.raises(ValueError):
        model2primes.prime_to_chunk(int(gmpy2.next_prime(0xAB << model2primes.PAD_BITS)))


# -------------------------------------------------------------- carmody ----

def test_carmody_roundtrip():
    data = b'#include <stdio.h>\nint main(void){puts("prime");}\n'
    p = model2primes.carmody_encode(data)
    assert gmpy2.is_prime(p, 25)
    assert model2primes.carmody_decode(p) == data


@pytest.mark.skipif(shutil.which("gunzip") is None, reason="needs gunzip")
def test_carmody_decodes_with_stock_gunzip(tmp_path):
    src, prime = tmp_path / "hello.c", tmp_path / "hello.prime"
    src.write_bytes(b'int main(void){return 0;}\n')
    cli("carmody", src, prime)
    raw = model2primes._int_bytes(model2primes.read_prime(prime))
    r = subprocess.run(["gunzip"], input=raw, capture_output=True)
    assert r.returncode in (0, 2)  # 2 = "trailing garbage ignored" warning
    assert r.stdout == src.read_bytes()


# ------------------------------------------------------------ container ----

@pytest.mark.parametrize("data,args", [
    (b"", ()),
    (b"x", ()),
    (b"\x00" * 64, ()),
    (b"\x00" * 1000, ("--chunk-size", 7)),
    (os.urandom(1003), ()),
    (os.urandom(600), ("--chunk-size", 256)),
], ids=["empty", "one-byte", "one-zero-chunk", "zeros-odd-chunk", "ragged-tail", "chunk-256"])
@FORMATS
def test_encode_decode_roundtrip(tmp_path, data, args, fmt):
    _, out, back = encoded(tmp_path, data, *args, "--format", fmt)
    cli("decode", "--verify", out, back)
    assert back.read_bytes() == data
    assert (out / "root.txt").exists()


@pytest.mark.parametrize("p", [2, 3, 255, 256, 2**127 - 1, 2**1279 - 1])
@FORMATS
def test_listing_record_roundtrip(tmp_path, fmt, p):
    codec = model2primes.LISTINGS[fmt]
    path = tmp_path / "l"
    path.write_bytes(codec.record(p) + codec.record(p + 2))
    assert [q for q, _ in read_listing(path, fmt)] == [p, p + 2]


@pytest.mark.parametrize("cut", [1, 2, 10, -1])
def test_bin_listing_stops_at_torn_tail(tmp_path, cut):
    codec = model2primes.BinListing
    whole = codec.record(2**1279 - 1)  # 160-byte body: two-byte length header
    path = tmp_path / "l"
    path.write_bytes(codec.record(7) + whole[:cut])
    assert [q for q, _ in read_listing(path, "bin")] == [7]


def test_bin_is_about_half_of_hex(tmp_path):
    data = os.urandom(6400)
    sizes = {}
    for fmt in model2primes.LISTINGS:
        _, out, _ = encoded(tmp_path / fmt, data, "--format", fmt)
        sizes[fmt] = (out / model2primes.LISTINGS[fmt].file).stat().st_size
    assert sizes["bin"] < 0.55 * sizes["hex"]


def test_format_mismatch_refused(tmp_path):
    src, out, _ = encoded(tmp_path, os.urandom(640), "--format", "hex")
    r = cli("encode", src, out, "--format", "bin", check=False)
    assert r.returncode != 0 and "--format hex" in r.stderr


def test_decode_uses_the_format_the_root_names(tmp_path):
    src, out, back = encoded(tmp_path, os.urandom(640), "--format", "hex")
    (out / model2primes.BinListing.file).write_bytes(b"stray")  # not the list the root names
    cli("decode", out, back)
    assert back.read_bytes() == src.read_bytes()
    (out / model2primes.HexListing.file).unlink()
    r = cli("decode", out, tmp_path / "x", check=False)
    assert r.returncode != 0 and "names a hex-format list" in r.stderr


@FORMATS
def test_resume_after_torn_write(tmp_path, fmt):
    data = os.urandom(64 * 500)
    src, out, back = encoded(tmp_path, data, "--format", fmt)
    listing = out / model2primes.LISTINGS[fmt].file
    recs = [rec for _, rec in read_listing(listing, fmt)]
    # simulate a crash: 200 complete records, then part of the next, no root
    listing.write_bytes(b"".join(recs[:200]) + recs[200][:10])
    (out / "root.txt").unlink()
    r = cli("encode", src, out, "--format", fmt)
    assert "resuming after 200/500" in r.stderr
    cli("decode", out, back)
    assert back.read_bytes() == data


def _new_input(src, out):
    src.write_bytes(os.urandom(640))


def _non_hex_line(src, out):
    listing = out / model2primes.HexListing.file
    lines = listing.read_bytes().splitlines(keepends=True)
    lines[3] = b"not hex\n"
    listing.write_bytes(b"".join(lines))


@pytest.mark.parametrize("fmt,args,mutate", [
    ("bin", (), _new_input),
    ("bin", ("--chunk-size", 32), None),
    ("bin", ("--pad-bits", 36), None),
    ("bin", ("--pad-bits", 28), None),
    ("hex", (), _non_hex_line),
], ids=["input", "chunk-size", "pad-bits-up", "pad-bits-down", "non-hex-line"])
def test_resume_refuses_mismatched_run(tmp_path, fmt, args, mutate):
    src, out, _ = encoded(tmp_path, os.urandom(640), "--format", fmt)
    if mutate:
        mutate(src, out)
    r = cli("encode", src, out, "--format", fmt, *args, check=False)
    assert r.returncode != 0
    assert "does not match" in r.stderr and "Traceback" not in r.stderr


@FORMATS
def test_decode_rejects_tampered_primes(tmp_path, fmt):
    _, out, back = encoded(tmp_path, os.urandom(640), "--format", fmt)
    listing = out / model2primes.LISTINGS[fmt].file
    raw = bytearray(listing.read_bytes())
    raw[len(raw) // 2] ^= 0x01 if fmt == "bin" else 0x03  # '0'<->'3', 'a'<->'b': stays hex
    listing.write_bytes(bytes(raw))
    r = cli("decode", out, back, check=False)
    assert r.returncode != 0
    assert "does not match the root prime" in r.stderr
    assert not back.exists()
    assert not back.with_name(back.name + ".partial").exists()


def test_verify_catches_a_composite(tmp_path):
    """p + 1 decodes to the same chunk (only the pad changes) but is not prime."""
    _, out, back = encoded(tmp_path, os.urandom(640), "--format", "hex")
    listing = out / model2primes.HexListing.file
    ps = [p for p, _ in read_listing(listing, "hex")]
    ps[4] += 1
    listing.write_bytes(b"".join(map(model2primes.HexListing.record, ps)))
    r = cli("decode", "--verify", out, back, check=False)
    assert r.returncode != 0 and "record 4: not a probable prime" in r.stderr
    r = cli("decode", out, back, check=False)  # without --verify the root still catches it
    assert r.returncode != 0 and "does not match the root prime" in r.stderr
    assert not back.exists()


def test_decode_refuses_unfinished_encode(tmp_path):
    _, out, _ = encoded(tmp_path, os.urandom(640))
    (out / "root.txt").unlink()
    r = cli("decode", out, tmp_path / "x", check=False)
    assert r.returncode != 0
    assert "did not finish" in r.stderr


def test_sigint_exits_promptly_and_resumes(tmp_path):
    data = os.urandom(300_000)  # ~10 s single-core, so the signal lands mid-run
    src, out, back = paths(tmp_path, data)
    p = subprocess.Popen([*CLI, "encode", "-j", "1", str(src), str(out)],
                         stderr=subprocess.PIPE, text=True)
    listing = out / model2primes.BinListing.file
    deadline = time.time() + 30
    while time.time() < deadline and not (listing.exists() and listing.stat().st_size > 0):
        time.sleep(0.05)
    p.send_signal(signal.SIGINT)
    sent = time.time()
    _, err = p.communicate(timeout=30)
    assert time.time() - sent < 5
    assert p.returncode != 0 and "interrupted" in err
    assert not (out / "root.txt").exists()
    kept = len(read_listing(listing, "bin"))
    assert 0 < kept < len(data) // 64

    r = cli("encode", src, out)
    assert f"resuming after {kept}/" in r.stderr
    cli("decode", out, back)
    assert back.read_bytes() == data
