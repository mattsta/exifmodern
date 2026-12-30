# Public releases

A public release is a branch with a single commit that contains the program without the files for its
development. This document lists what is in it, and shows how to build, install and test it. It is meant for
people who package ExifModern or install it from source.

## Contents

| Path                                   | Content                                                                            |
| -------------------------------------- | ---------------------------------------------------------------------------------- |
| `src/exifmodern/`                      | the package, exactly as it is in the wheel, with all [data files](package-data.md) |
| `docs/`                                | the user documentation                                                             |
| `tools/exifmodern_rust_client/`        | the source of the client `exifc`                                                   |
| `README.md`, `CHANGELOG.md`, `LICENSE` |                                                                                    |
| `pyproject.toml`                       | name, version, dependencies, command and build system                              |
| `uv.lock`                              | the versions of the dependencies that the release was tested with                  |
| `.python-version`, `.gitignore`        |                                                                                    |

The data files include the `.pickle` files that make some lists load faster. The development repository does
not contain these in git, because its scripts make them.

A release does not contain the tests, the scripts, the tools that compare ExifModern with ExifTool, the Perl
scripts that export the tag tables, or the history of the development.

A release is generated from the wheel, so the source in it is what an installation contains. Do
not edit the branch: the next release replaces it, including its history.

## Building and installing

In a checkout of the release:

```sh
uv build --wheel
uv tool install dist/exifmodern-0.3.1-py3-none-any.whl
```

The wheel needs Python 3.15 or newer, and the packages `brotli` and `lark`. It contains no compiled code and is not
specific to a platform, but `brotli` is compiled.

## Testing a wheel

These commands run the wheel in a temporary environment:

```sh
uv run --no-project --with dist/exifmodern-0.3.1-py3-none-any.whl exifmodern -ver
uv run --no-project --with dist/exifmodern-0.3.1-py3-none-any.whl exifmodern package-data --format text
uv run --no-project --with dist/exifmodern-0.3.1-py3-none-any.whl exifmodern -j photo.jpg
```

The first one prints `0.3.1`. The second one must print `0 files missing or damaged`.
