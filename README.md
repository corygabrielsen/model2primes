# model2primes

Encode open-weight models, or any other file, as prime numbers, and decode them
back exactly.

## Background

In October 1999, DeCSS, a short program that removes the CSS encryption from
DVDs, was released. Movie studios sued under the US DMCA to stop it spreading.
In *Universal City Studios v. Reimerdes* (2000), Judge Kaplan barred 2600
magazine's Eric Corley from posting DeCSS or even linking to sites that hosted
it, and the Second Circuit upheld that in 2001 (*Universal v. Corley*). That made
"can source code be illegal speech?" a real legal question.

In March 2001 Phil Carmody answered with mathematics. One of the earliest
**illegal primes**, his number's binary form is a gzip-compressed copy of the
DeCSS source code. Bytes appended after the gzip data don't change what it
decompresses to, so the number has the form k·256ⁿ + b: k is the compressed
program, and b is free to vary until the whole number is prime. Dirichlet's
theorem on primes in arithmetic progressions says such primes exist. Candidates
were found with a probable-prime test, then proven prime with ECPP. A prime big
enough to make a public list of record primes (such as the PrimePages ECPP
category) would be published by mathematicians, which was the point.

See Wikipedia: *Illegal number* ("Illegal prime" redirects there) and *DeCSS*.

model2primes reproduces that construction. It then scales it up to files of many
gigabytes, such as open-weight model files.

## Setup

```sh
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
```

Needs Python 3.12 or later. `gmpy2` (GMP) does the big-number arithmetic and
the prime search; it is the only dependency besides `pytest` for the tests.

## Usage

### One prime, Carmody style

```sh
.venv/bin/python model2primes.py carmody hello.c hello.prime     # writes a decimal prime
.venv/bin/python model2primes.py uncarmody hello.prime > hello.out  # gives the file back
```

You can also decode it with stock tools and no model2primes at all:

```sh
python3 -c "import sys;n=int(open(sys.argv[1]).read());sys.stdout.buffer.write(n.to_bytes((n.bit_length()+7)//8,'big'))" hello.prime | gunzip
```

gunzip prints `trailing garbage ignored` and exits with status 2. The output is
still correct: the padding that made the number prime is the trailing garbage.

This mode suits small files. The cost of finding the prime grows steeply with
size (see below).

### Many primes, for large files

```sh
.venv/bin/python model2primes.py encode model.safetensors out/   # file -> primes
.venv/bin/python model2primes.py decode out/ model.safetensors   # primes -> file
```

| option | default | meaning |
|---|---|---|
| `--chunk-size N` | 64 | bytes per prime |
| `--format bin\|hex` | bin | `primes.bin` (length-prefixed bytes) or `primes.txt` (hex, one per line, 2× larger) |
| `--pad-bits N` | 32 | low bits searched to reach a prime |
| `-j N` | all cores | worker processes |
| `decode --verify` | off | re-test every prime with BPSW while decoding, in parallel (`-j`) |

`encode` streams the input with constant memory. If it is interrupted (Ctrl-C,
crash, reboot), run the same command again and it resumes. Before it carries
on, it checks that every prime already written still decodes to the matching
chunk of the input.

`decode` reads the prime list once, writing to `<output>.partial` as it goes.
It renames that to the output only if the prime list's hash, the size, the
chunk count and the SHA-256 all match the root prime; otherwise it deletes it.

## How it works

### One chunk

```
p = (0x01 ‖ chunk) · 2^32 + c        smallest c ≥ 0 that makes p prime
```

The `0x01` marker byte keeps any leading zero bytes of the chunk. The low 32
bits are padding. Decoding is a right shift and dropping the marker. Nothing is
hidden or encrypted: the chunk's bytes are the high digits of the prime.

The prime number theorem says about one in every ln p integers near p is prime.
A 64-byte chunk gives a number near 2^552, where ln p ≈ 380, so the search
always ends quickly. The search itself is GMP's `next_prime`: it sieves out
candidates with small factors and runs a probable-prime test on the rest.

### The root prime

`out/root.txt` is a single Carmody-style prime of about 500 digits. It encodes a
small JSON header: file size, chunk size, padding bits, chunk count, the
prime list's format, SHA-256 of the file, and SHA-256 of the prime list. Its size is the
same whatever the input size. That one prime commits to the entire model, and
`decode` checks everything against it.

This is the useful sense in which the scheme is recursive. Encoding the primes
as primes again cannot shrink anything, because each layer adds marker and
padding bytes. A layer that commits to the layer below by hash costs almost
nothing.

## Cost

Single core, random data (`bench.py`):

| bytes per prime | digits | time per prime | throughput |
|---|---|---|---|
| 16 | 49 | < 0.1 ms | ~200 KiB/s |
| 64 | 164 | ~1.4 ms | ~45 KiB/s |
| 256 | 627 | ~0.11 s | ~2.3 KiB/s |
| 1024 | 2,476 | ~11 s | ~0.09 KiB/s |

Each candidate's test costs roughly the square of its size, or more. The number
of candidates grows linearly with size. So **the cost per byte grows about
quadratically with chunk size**, and splitting the input into smaller chunks
always makes it cheaper. 64 bytes is the default because it is fast and the
per-prime overhead (marker, padding and length prefix: 6 bytes) stays around
9%.

On 16 cores, at 64 B per prime, encoding runs at about 370 KiB/s:

| file | approx. time |
|---|---|
| GPT-2 small (~500 MB) | ~22 min |
| 7B model, fp16 (~14 GB) | ~10 h |

One prime for a whole model is out of reach. A 14 GB file is a number with
about 34 billion digits. The largest prime known today has about 41 million
digits, and that one has a special form (a Mersenne prime).

## Caveats

- **Probable primes.** BPSW has no known counterexample, but passing it is not
  a proof of primality. Proving primality with ECPP at these sizes costs far
  more and is not done here.
- **Not compression and not encryption.** The output is about 9% larger than
  the input (2.2× with `--format hex`). The data can be read straight out of
  each prime.

## Files

```
model2primes.py      the tool (CLI and library)
bench.py             cost per prime at a range of chunk sizes
tests/               pytest suite: .venv/bin/python -m pytest
requirements.txt
```

## License

0BSD (BSD Zero Clause): use, copy, modify and distribute for any purpose,
with no conditions. See `LICENSE`.
