# About this build

This documentation was built on **2026-12-28 14:04 UTC** from commit 80e46fa on branch main, for **correspond 0.0.128** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.128) is behind the latest release on PyPI (0.0.129): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 80e46faede18d09a08ba74306a31342967463221 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 52310608401                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 80e46faede18d09a08ba74306a31342967463221 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.36  |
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

Latest release: 0.0.129, newer than the documented version (0.0.128).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout 80e46faede18d09a08ba74306a31342967463221
pip install "epythet==0.2.36"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
