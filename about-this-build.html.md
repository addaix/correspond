# About this build

This documentation was built on **2026-12-28 14:40 UTC** from commit 12d3f09 on branch main, for **correspond 0.0.130** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 12d3f0945c838ad031e80f7ab426cf5f850bcdb7 |
| Branch              | main                                     |
| Tags at this commit | none                                     |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 52316936521                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 12d3f0945c838ad031e80f7ab426cf5f850bcdb7 (in the history of the built commit) |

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

Latest release: 0.0.130, the same as the documented version.

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout 12d3f0945c838ad031e80f7ab426cf5f850bcdb7
pip install "epythet==0.2.36"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
