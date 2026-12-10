# model2primes

Encode open-weight models as prime numbers, and decode them back bit for bit.
Works on any file.

```console
$ model2primes encode weights.bin out/
4688 primes, 0.8s; root prime: 503 digits -> out/

$ model2primes decode out/ restored.bin
ok: 300000 bytes, sha256 aabedb3ed05bfa49…
```

A scaled-up [illegal prime](#background). Not compression, not encryption.

[Watch the 70-second explainer](https://github.com/corygabrielsen/model2primes-media/releases/latest):
GPT-2's weights become 8,564,144 primes and come back.

## Install

```sh
brew install corygabrielsen/model2primes/model2primes
```

Or with pip (Python 3.12+; pulls in [gmpy2](https://pypi.org/project/gmpy2/)):

```sh
pip install git+https://github.com/corygabrielsen/model2primes
```

## Usage

### Encode

```sh
model2primes encode model.safetensors out/
```

Output:

- `out/primes.bin`: one prime per 64-byte chunk.
- `out/root.txt`: one ~500-digit prime holding the file's size, its SHA-256,
  and the prime list's SHA-256.

Uses all cores and constant memory. **Resume:** rerun the same command.

| Option | Default | |
|---|---|---|
| `--chunk-size N` | 64 | Bytes per prime. See [Performance](#performance). |
| `--format bin\|hex` | `bin` | `hex`: `primes.txt`, one prime per line, ~2× larger. |
| `-j N` | all cores | Worker processes. |

### Decode

```sh
model2primes decode out/ model.safetensors
model2primes decode --verify out/ model.safetensors   # re-test every prime
```

Writes the output only if it matches the root prime; otherwise exits with an
error.

### One prime (small files)

```console
$ model2primes carmody hello.txt hello.prime
94-digit prime (0.00s) -> hello.prime
$ cat hello.prime
1028070572892202224962043624809263065475548386736169041352808948927933311696799527552161939809
$ model2primes uncarmody hello.prime
Hello, primes!
```

The prime's bytes are a gzip file plus padding. Decode without this tool:

```sh
python3 -c "import sys;n=int(open(sys.argv[1]).read());sys.stdout.buffer.write(n.to_bytes((n.bit_length()+7)//8,'big'))" hello.prime | gunzip
```

gunzip warns `trailing garbage ignored`; the output is correct.

## How it works

Each chunk becomes the smallest prime at or above `(0x01 ‖ chunk) · 2³²`:

```
 0x01 | 64-byte chunk | 4 bytes searched until prime
```

The chunk is the prime's high bytes, in plain view. Decoding drops the low 4
bytes and the `0x01`, which preserves leading zero bytes.

The root prime is a gzipped JSON manifest plus padding (`uncarmody
out/root.txt` prints it). It holds the prime list's hash, so it covers every
prime.

## Performance

One core, `bench.py`. Cost per byte grows ~quadratically with chunk size.

| Chunk size | Time per prime | Throughput |
|---|---|---|
| 16 B | < 0.1 ms | ~200 KiB/s |
| **64 B** (default) | ~1.4 ms | ~45 KiB/s |
| 256 B | ~0.11 s | ~2.3 KiB/s |
| 1024 B | ~11 s | ~0.09 KiB/s |

16 cores, 64 B chunks (~370 KiB/s): GPT-2 small (500 MB) ~22 min; 7B fp16
(14 GB) ~10 h.

## Limitations

- **Probable primes.** Found with GMP's `next_prime`, checked with BPSW
  (`--verify`). Not proven prime.
- **Size.** Output is ~9% larger than input (~2.2× with `--format hex`).

## Background

In 1999 DeCSS, a short program that breaks DVD encryption, was released. Movie
studios sued under the DMCA to suppress it. In *Universal v. Reimerdes* (2000)
a court barred 2600 magazine's Eric Corley from posting the code or linking to
it.

In 2001 Phil Carmody published one of the first **illegal primes**: a prime
whose binary form is a gzip of the DeCSS source. gzip ignores bytes after the
end of its data, so he varied the trailing bytes until the number was prime.
`carmody` reproduces the construction; `encode` scales it to files too large
for one prime.

See Wikipedia: [Illegal number](https://en.wikipedia.org/wiki/Illegal_number),
[DeCSS](https://en.wikipedia.org/wiki/DeCSS).

## Development

```sh
git clone https://github.com/corygabrielsen/model2primes && cd model2primes
pip install -e . pytest && python -m pytest    # tests
python bench.py                           # time per prime by chunk size
```

## License

[0BSD](LICENSE).
