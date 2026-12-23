# About this build

This documentation was built on **2026-12-23 21:11 UTC** from commit 661ab7a on branch main, for **correspond 0.0.119** (from pyproject.toml).

#### NOTE
Nothing suggests a mismatch: the tree was clean at the commit above, and the documented version is the one on PyPI.

## Source

|                     |                                          |
|---------------------|------------------------------------------|
| Commit              | 661ab7a71a8ac7b50e6034c5364076562a9ef415 |
| Branch              | main                                     |
| Tags at this commit | 0.0.119                                  |
| Working tree        | clean                                    |
| Remote              | https://github.com/addaix/correspond     |

## Continuous integration

|              |                                                                               |
|--------------|-------------------------------------------------------------------------------|
| Repository   | addaix/correspond                                                             |
| Run          | 51438504643                                                                   |
| Ref          | refs/heads/main                                                               |
| Event commit | 827516b55b176b9d1eb0b53d4f1346f1f38ab230 (in the history of the built commit) |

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

Latest release: 0.0.119, the same as the documented version.

## Reproduce

```bash
git clone https://github.com/addaix/correspond && cd correspond
git checkout 661ab7a71a8ac7b50e6034c5364076562a9ef415
pip install "epythet==0.2.32"
epythet quickstart . --ignore tests/ scrap/ examples/
```

The same data, for machines: build_info.json (schema version 1).
