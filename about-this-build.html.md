# About this build

This documentation was built on **2026-12-16 18:04 UTC** from commit c7453bf on branch main, for **correspond 0.0.107** (from pyproject.toml).

#### WARNING
The documentation and the package may be misaligned:

- The documented version (0.0.107) is behind the latest release on PyPI (0.0.108): `pip install correspond` gives newer code than these docs describe.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | c7453bf14eaf116c9a00b393c1450019a597d2c2 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 49866369280                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | c7453bf14eaf116c9a00b393c1450019a597d2c2 (in the history of the built commit) |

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

Latest release: 0.0.108, newer than the documented version (0.0.107).

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout c7453bf14eaf116c9a00b393c1450019a597d2c2
pip install "epythet==0.2.26"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
