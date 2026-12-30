"""Typed public UserParam subset for trusted oracle-compatible reads."""

from __future__ import annotations

lazy from pathlib import Path

lazy from exifmodern.given_path import split_name
lazy from exifmodern.light_dataclasses import dataclass


@dataclass(frozen=True)
class PublicUserParam:
    raw_argument: str
    name: str
    value: str | int | None
    extracted: bool = False


def original_file_user_params(path: Path) -> tuple[PublicUserParam, PublicUserParam]:
    folder, name = split_name(path.as_posix())
    return (
        PublicUserParam(
            raw_argument="OriginalDirectory#",
            name="originaldirectory#",
            value=folder,
            extracted=True,
        ),
        PublicUserParam(
            raw_argument="OriginalFileName#",
            name="originalfilename#",
            value=name,
            extracted=True,
        ),
    )
