# Vendored dependencies — unmodified snapshots

Nothing in this directory has been edited. The pipeline imports these rather than
reimplementing them, so Jose's algorithm remains the single source of truth.

| File | Origin | Why vendored |
|---|---|---|
| `reconciliation.py` | [`PHY-Key-Generation`](https://github.com/C2A2-at-Florida-Atlantic-University/PHY-Key-Generation) `AI/src/channelFingerprintg/reconciliation.py`, `main` branch, fetched 2026-08-13 | Reference for `BitToSymbolTransformation` and `ReedSolomonReconciliation`. `selftest.py` asserts `rs_protocol.to_symbols()` matches it byte for byte |
| `Quantization.py` | same repo, same path | Reference for the quantization stage (upstream of this pipeline) |
| `reedsolo.py` | [reedsolo](https://pypi.org/project/reedsolo/) 1.7.0, pure-Python single file | Vendored so `bob.py` runs on migue without pip access. Verified to require no numpy |

## Re-syncing Jose's files

These are snapshots and will drift. To refresh:

```bash
cd vendor
BASE=https://raw.githubusercontent.com/C2A2-at-Florida-Atlantic-University/PHY-Key-Generation/main/AI/src/channelFingerprintg
curl -O $BASE/reconciliation.py
curl -O $BASE/Quantization.py
cd .. && /home/caai/sionna-rk/env/bin/python selftest.py
```

`selftest.py` will fail loudly if a change to `BitToSymbolTransformation` breaks
agreement with `rs_protocol.to_symbols()` — that is the intended tripwire, since a
silent mapping divergence would desynchronise Alice and Bob on the wire.

## Not vendored

`privacy_amplification.py` is **not** here. `rs_protocol.amplify()` reimplements
its SHA3-512 step from the paper's Section V, but that has been checked against
the file's *documented* behaviour rather than diffed against its source. Before
relying on the final key matching his tooling, pull the real file and confirm the
hash input is the symbol string (not the bit string, and not a hex
representation) — those three choices produce different digests from identical
keys.
