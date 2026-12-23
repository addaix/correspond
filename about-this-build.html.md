# About this build

This documentation was built on **2026-12-23 17:27 UTC** from commit f676955 on branch main, for **correspond 0.0.113** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.113) is behind the latest release on PyPI (0.0.114): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | f6769554b4b78d7c715c0cd4525e2e7db5109219 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 51393339446                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | f6769554b4b78d7c715c0cd4525e2e7db5109219 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.32  |
| Sphinx   | 9.1.1   |
| docutils | 0.22.4  |
| Python   | 3.12.16 |

## Configuration as resolved

|               |                                         |
|---------------|-----------------------------------------|
| theme         | auto (Sphinx theme pydata_sphinx_theme) |
| accent        | #5f5c00                                 |
| api_generator | autosummary                             |
| ignore        | tests/, scrap/, examples/               |
| agent_outputs | true                                    |
| aggregates    | md                                      |
| ai_artifacts  | true                                    |

## Package on PyPI

Latest release: 0.0.114, newer than the documented version (0.0.113).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout f6769554b4b78d7c715c0cd4525e2e7db5109219
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
