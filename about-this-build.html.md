# About this build

This documentation was built on **2026-12-24 09:06 UTC** from commit cf9c142 on branch main, for **correspond 0.0.123** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.123) is behind the latest release on PyPI (0.0.124): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | cf9c1422bab044798edcfb7054ad4c4cb2240104 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 51551404395                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | cf9c1422bab044798edcfb7054ad4c4cb2240104 (in the history of the built commit) |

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

Latest release: 0.0.124, newer than the documented version (0.0.123).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout cf9c1422bab044798edcfb7054ad4c4cb2240104
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
