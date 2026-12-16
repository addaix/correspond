# About this build

This documentation was built on **2026-12-16 09:16 UTC** from commit a956b44 on branch main, for **correspond 0.0.105** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.105) is behind the latest release on PyPI (0.0.106): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | a956b44a97f1d507675486dfe1a2a39265a32ac8 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 49761669076                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | a956b44a97f1d507675486dfe1a2a39265a32ac8 (in the history of the built commit) |

## Tools

|          |         |
|----------|---------|
| epythet  | 0.2.26  |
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

Latest release: 0.0.106, newer than the documented version (0.0.105).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout a956b44a97f1d507675486dfe1a2a39265a32ac8
pip install "epythet==0.2.26"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
