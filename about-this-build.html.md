# About this build

This documentation was built on **2026-12-23 19:28 UTC** from commit 5550c0a on branch main, for **correspond 0.0.116** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.116) is behind the latest release on PyPI (0.0.117): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 5550c0a35f0d109d4a1f424b361210825ccb0e0d |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 51418579328                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 5550c0a35f0d109d4a1f424b361210825ccb0e0d (in the history of the built commit) |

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

Latest release: 0.0.117, newer than the documented version (0.0.116).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout 5550c0a35f0d109d4a1f424b361210825ccb0e0d
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
