# Python API

This document is the reference for using ExifModern from Python. It covers all functions, classes and
result fields that the packages `exifmodern` and `exifmodern.public_api` export. After reading it, you can
read and write metadata in a program without starting another process, and handle every kind of result.

There are two levels, which use the same code and return the same result classes:

| Package                                                      | Use it for                                                                                    |
| ------------------------------------------------------------ | --------------------------------------------------------------------------------------------- |
| [`exifmodern`](#the-package-exifmodern)                      | reading and writing single files or a list of files                                           |
| [`exifmodern.public_api`](#the-package-exifmodernpublic_api) | output formats, folders, conditions, writing several files, inspecting files, looking up tags |

The examples use the file `GPS.jpg` from ExifTool's test images as `photo.jpg`, and `Canon.jpg` as
`second.jpg`. Text below an example is its real output.

```python
import exifmodern

image = exifmodern.open_file("photo.jpg")
print(image.value("Make"))
print(image.value("ImageWidth"))
print(image.value("SerialNumber"))
```

```text
FUJIFILM
120
None
```

## Names and values

### Names of tags

The keys of the values are tag names without a group, such as `Make`. If several tags have the same
name, the preferred one is returned, by ExifTool's rules.

With `include_group_names=True` in an [`OutputRenderRequest`](#outputrenderrequest), the keys have the group
and a colon. The default is the exact location, such as `IFD0`, which is ExifTool's group family 1.
`group_name_families=(0,)` selects the general location, such as `EXIF`, as the option `-G` does.

```python
import exifmodern
from exifmodern.public_api import OutputRenderRequest

with_groups = OutputRenderRequest(include_group_names=True)
image = exifmodern.open_file("photo.jpg", render=with_groups)
print(image.value("IFD0:Make"))
print(image.value("Make"))
print(image.group_values("GPS"))
```

```text
FUJIFILM
None
{'GPSVersionID': '2.0.0.0', 'GPSLatitudeRef': 'North', 'GPSLongitudeRef': 'West', 'GPSTimeStamp': '14:58:24', 'GPSMapDatum': 'WGS84'}
```

`value()` and the related methods look up exactly these keys, with the same capital letters. So
`value("IFD0:Make")` returns `None` if group names were not requested, even though the file has the tag.

The parameter `tags` selects tags, and works like the options `-TAG` of ExifTool. It ignores the difference
between capital and small letters, and accepts:

- a group: `"EXIF:Make"` or `"IFD0:Make"`,
- all tags of a group: `"GPS:all"`,
- the wildcards `*` and `?`: `"*Date*"`,
- a `#` at the end for the value without its conversion to text: `"Orientation#"`.

A minus sign does not exclude a tag here. Use [`tag_exclusions`](#metadatareadrequest) for that.

Selecting tags also affects which copy is preferred and which tags are read at all. For example, some
tags are only extracted if they are requested by name.

For each file that was read, `values` has the key `SourceFile` with its path. For a missing file, `values` and the result of
`read_file()` are empty, without an exception: use `open_file()`, and look at `ok`.

### Types of values

| Type                 | Used for                                                                                                                                                                                |
| -------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `str`                | text, including dates and converted values such as `"Horizontal (normal)"`                                                                                                              |
| `int`, `float`       | values that are numbers, such as `ISO`. Text with a leading zero such as `"0200"` stays text                                                                                            |
| `list`               | the items of a list tag that has more than one item, such as `Keywords`. A single item can be a value of its own                                                                        |
| `BinaryTagValue`     | binary data. `byte_count` is its size in the file. `data` can be empty for large data such as `PreviewImage`, unless the tag is requested by its full name or with `binary_output=True` |
| `BinaryTagListValue` | several of them, in `items`                                                                                                                                                             |
| `StructureValue`     | an XMP structure, in `content`, if `structured_output=True` was requested                                                                                                               |

The three classes are defined in `exifmodern.read_graph_runtime.models`. `values` contains converted values,
as ExifTool prints them. `OutputRenderRequest(numeric_output=True)` returns the values before the conversion
to text, as the option `-n` does:

```python
import exifmodern
from exifmodern.public_api import OutputRenderRequest

tags = ("GPSLatitude", "Orientation")
print(exifmodern.read_file("photo.jpg", tags=tags))
print(exifmodern.read_file("photo.jpg", tags=tags, render=OutputRenderRequest(numeric_output=True)))
```

```text
{'SourceFile': 'photo.jpg', 'GPSLatitude': '54 deg 59\' 22.80" N', 'Orientation': 'Horizontal (normal)'}
{'SourceFile': 'photo.jpg', 'GPSLatitude': 54.9896666666667, 'Orientation': 1}
```

## The package `exifmodern`

### Reading functions

| Function            | Returns                                                                               |
| ------------------- | ------------------------------------------------------------------------------------- |
| `open_file(path)`   | an [`ExifModernFile`](#exifmodernfile), which reads the file later                    |
| `read_file(path)`   | the values of a file as a mapping                                                     |
| `read_files(paths)` | a [`MetadataReadResult`](#metadatareadresult) for several files or folders            |
| `from_bytes(data)`  | an [`ExifModernBytes`](#exifmodernbytes), which reads the bytes later                 |
| `read_bytes(data)`  | the values of a file whose content is in memory                                       |
| `read_args(args)`   | a [`MetadataReadResult`](#metadatareadresult) for arguments of the command `exiftool` |

All but `read_args()` have these keyword parameters:

| Parameter         | Default | Meaning                                                                                                       |
| ----------------- | ------- | ------------------------------------------------------------------------------------------------------------- |
| `tags`            | `()`    | the tags to return. Without any, all are returned                                                             |
| `render`          | `None`  | an [`OutputRenderRequest`](#outputrenderrequest), which determines keys, values and the text output           |
| `fast_scan_level` | `None`  | as the option `-fast`: 1 to 5 read less and less of the file. From 3 on, the metadata in the file is not read |
| `suffix`          | `""`    | only for `from_bytes()` and `read_bytes()`: the extension that the file would have, such as `".jpg"`          |

`read_files()` returns a result for all files in one object:

```python
import exifmodern

result = exifmodern.read_files(("photo.jpg", "second.jpg"), tags=("Make", "ImageSize"))
for record in result.records:
    print(record.path, record.values["Make"], record.values["ImageSize"])
```

```text
photo.jpg FUJIFILM 120x80
second.jpg Canon 8x8
```

A folder in `paths` stands for the files in it. `open_file()` and `read_file()` only return the first of
those, so use them for files.

`read_args()` accepts the arguments of a command that reads files. It is useful for argument lists that a
program already has:

```python
import exifmodern

result = exifmodern.read_args(["-G1", "-n", "-GPS:all", "--GPSMapDatum", "photo.jpg"])
print(result.records[0].values)
```

```text
{'SourceFile': 'photo.jpg', 'GPS:GPSVersionID': '2 0 0 0', 'GPS:GPSLatitudeRef': 'N', 'GPS:GPSLatitude': 54.9896666666667, 'GPS:GPSLongitudeRef': 'W', 'GPS:GPSLongitude': 1.91416666666667, 'GPS:GPSTimeStamp': '14:58:24'}
```

It raises `ValueError` if an argument is wrong, if there is no file, or if the arguments write metadata or
print a list. The options `-w` and `-W` do write their output files.

### ExifModernFile

An `ExifModernFile` is immutable. Creating it does not open the file. The first use of a value reads the
file, and the result is kept: later changes of the file are not seen. Create a new object to read again.

| Attribute or method                                      | Meaning                                                                                                             |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `path`, `tags`, `render`, `fast_scan_level`              | what the object was created with                                                                                    |
| `value(name)`                                            | the value of a tag, or `None`                                                                                       |
| `text(name)`                                             | the value as text. The items of a list are joined with `", "`. `None` for a missing tag, binary data and structures |
| `require(name)`                                          | the value. Raises `KeyError` if the tag is missing                                                                  |
| `group_values(group)`                                    | the tags of a group, without the group in their names. Empty unless group names were requested                      |
| `values`                                                 | all values as a mapping                                                                                             |
| `status`, `ok`                                           | the status of the result, and whether it is `"ok"`. See [status and messages](#status-and-messages)                 |
| `diagnostics`                                            | the [`Diagnostic`](#diagnostic) objects of the result                                                               |
| `record`                                                 | the [`MetadataReadRecord`](#metadatareadrecord), or `None` if the file could not be read                            |
| `result`                                                 | the [`MetadataReadResult`](#metadatareadresult)                                                                     |
| `request`                                                | the [`MetadataReadRequest`](#metadatareadrequest) that is carried out                                               |
| `rendered_text`, `rendered_binary`                       | the output for this file, as text or, with `binary_output=True`, as bytes                                           |
| `with_tags(*names)`, `with_render(render)`               | a new object for the same file with other tags or another output                                                    |
| `from_path(path)`                                        | class method. The same as `open_file()`                                                                             |
| `write()`, `set_tags()`, `delete_tags()`, `remove_gps()` | the [writing functions](#writing-functions) for this file                                                           |
| `edit()`                                                 | an [`ExifModernEdit`](#exifmodernedit) for this file                                                                |

### ExifModernBytes

`from_bytes()` returns an immutable `ExifModernBytes`. It has the attributes `data`, `suffix`, `tags`, `render`,
`fast_scan_level`, `value()`, `text()`, `values`, `status`, `ok`, `diagnostics`, `record` and `result`, with the
same meaning as in `ExifModernFile`.

The readers need a file. Therefore the bytes are written to a temporary file, which is deleted right
after it was read. The tags `SourceFile`, `FileName`, `Directory` and the dates of the file describe that
temporary file. Use `open_file()` for files that already exist on disk.

```python
from pathlib import Path

import exifmodern

image = exifmodern.from_bytes(Path("photo.jpg").read_bytes(), suffix=".jpg")
print(image.value("FileType"), image.value("ImageSize"))
```

```text
JPEG 120x80
```

### Writing functions

These functions write when they are called, and return a [`MetadataWriteResult`](#metadatawriteresult).
[`write-workflows.md`](write-workflows.md) describes what happens to the original file and how to evaluate
the result.

| Function                                             | Effect                                     |
| ---------------------------------------------------- | ------------------------------------------ |
| `write_file(path, assignments=..., delete_tags=...)` | delete tags, and then set others           |
| `set_tags(path, assignments)`                        | set the tags in a mapping of names to text |
| `delete_tags(path, *names)`                          | delete tags, or groups such as `"GPS:All"` |
| `remove_gps(path)`                                   | the same as `delete_tags(path, "GPS:All")` |

| Keyword parameter     | Default               | Meaning                                                                                                 |
| --------------------- | --------------------- | ------------------------------------------------------------------------------------------------------- |
| `output_path`         | `None`                | write a new file instead of changing this one                                                           |
| `policy`              | `"preserve_original"` | whether to keep a copy of the original: also `"overwrite_original"` and `"overwrite_original_in_place"` |
| `preserve_file_times` | `False`               | keep the modification date. Only for `write_file()` and `ExifModernFile.write()`                        |

Values are always text. They are converted as with ExifTool's option `-TAG=VALUE`, so `"Rotate 90 CW"` is a
value for `Orientation`, and `"6"` for `Orientation#`.

```python
import exifmodern

result = exifmodern.write_file(
    "photo.jpg",
    assignments={"Artist": "Jane Example", "Orientation#": "6"},
    delete_tags=("GPS:All",),
    output_path="public.jpg",
)
print(result.status, result.changed_paths[0])
print(exifmodern.read_file("public.jpg", tags=("Artist", "Orientation", "GPS:all")))
```

```text
ok public.jpg
{'SourceFile': 'public.jpg', 'Artist': 'Jane Example', 'Orientation': 'Rotate 90 CW'}
```

A name with a character that no tag has, such as a space, raises `ValueError`, as does one that ExifTool takes for an option
with a value, such as `csv`. Other names that do not exist give a warning in `diagnostics`. Tag names from an
untrusted source can still name tags that change the file system: `FileName` and `Directory` rename or move the
file.

### Privacy functions

These find and remove what a file tells about its owner, such as positions, times and serial numbers.
[`write-workflows.md`](write-workflows.md#removing-private-data) describes what is removed and how the result is checked.

| Function                                                                                | Returns                                                            |
| --------------------------------------------------------------------------------------- | ------------------------------------------------------------------ |
| `find_private_data(path, *, keep=())`                                                   | a tuple of `PrivateItem` objects. It is empty if nothing was found |
| `remove_private_data(path, *, output_path=None, in_place=False, keep=(), strict=False)` | a `PrivacyFileResult`. `ExifModernFile` has a method of this name  |

One of `output_path` and `in_place=True` is needed, otherwise this raises `ValueError`. `keep` has names of tags that may stay.
`strict=True` also removes the camera and the exposure.

A `PrivateItem` has the fields `kind`, `group`, `name` and `value`. `kind` is `"position"`, `"time"`, `"serial number"`,
`"person"`, `"identifier"`, `"text"`, `"preview"`, `"maker notes"` or `"other metadata"`.

| Field of `PrivacyFileResult` | Content                                                                                |
| ---------------------------- | -------------------------------------------------------------------------------------- |
| `path`                       | the original                                                                           |
| `status`                     | `"ok"`, or `"failed"` if nothing was written                                           |
| `output_path`                | the clean file, or `None`                                                              |
| `found`                      | what was private in the original                                                       |
| `remaining`                  | what could not be removed. Only a result with the status `"failed"` has something here |
| `messages`                   | errors, such as `"Error: File not found - a.jpg"`                                      |

`remove_private_data()` of `exifmodern.public_api` cleans several files. It takes a `PrivacyRequest(paths, keep, is_strict,
output_path, in_place)`, and returns a `PrivacyResult` with the fields `request`, `status` and `files`.
`privacy_result_to_json_value()` makes JSON of it, with the private values.

### ExifModernEdit

`ExifModernFile.edit()` returns an immutable `ExifModernEdit`, which collects changes in their order.

| Attribute or method                                                                                                                              | Meaning                                                                                                       |
| ------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------- |
| `set(tag, value)`, `set_tags(mapping)`, `add(tag, value)`, `delete_value(tag, value)`, `delete(*tags)`, `remove_gps()`, `copy_from(file, *tags)` | return a new edit with one more change. The [table of changes](write-workflows.md#with-python) describes them |
| `with_preserve_file_times(preserve=True)`                                                                                                        | returns a new edit that keeps the modification date                                                           |
| `save(output_path=..., policy=...)`                                                                                                              | write a new file                                                                                              |
| `save_in_place()`                                                                                                                                | replace the file, and keep no copy of the original                                                            |
| `request(output_path=..., policy=...)`                                                                                                           | return the [`MetadataWriteRequest`](#writing-with-request-objects) without writing                            |
| `path`, `changes`, `preserve_file_times`                                                                                                         | what was collected                                                                                            |

```python
import exifmodern

base = exifmodern.open_file("photo.jpg").edit().remove_gps()
web = base.set("XMP-dc:Title", "Web copy")
archive = base.set("XMP-dc:Title", "Archive copy")
print(web.save(output_path="web.jpg").status, archive.save(output_path="archive.jpg").status)
print(web.request(output_path="web.jpg").changes)
```

```text
ok ok
(MetadataAssignment(tag='GPS:All', value='', operation='delete'), MetadataAssignment(tag='XMP-dc:Title', value='Web copy', operation='set'))
```

### Configuration files

`load_configuration(*sources)` adds the tags of configuration files to those of ExifTool, for all functions of this package.
[`configuration.md`](configuration.md#in-python) describes it with an example.

### Types and version

`MetadataPath` (`str | Path`), `MetadataTagNames`, `MetadataValues`, `MetadataTagAssignments` and
`MetadataDeleteTags` are type aliases for annotations. `__version__` is the version of ExifModern as text.
The package has type information (`py.typed`).

## Status and messages

Problems with a file do not raise exceptions while reading. They appear in three places:

| Place                | Content                                                                                                                                         |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| `result.status`      | whether the request as a whole was carried out                                                                                                  |
| `result.diagnostics` | problems with a file or with the request, as [`Diagnostic`](#diagnostic) objects                                                                |
| `record.messages`    | ExifTool's warnings and errors about the content of a file, such as `"Error: File is empty"`. The tags `Warning` and `Error` have the same text |

| `status`                | Meaning                                                                                                                  |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------ |
| `"ok"`                  | the files were read. Individual tags can be missing                                                                      |
| `"unsupported"`         | at least one file could not be read, or a part of the request cannot be carried out. `records` still has the other files |
| `"condition_failed"`    | no file met the conditions                                                                                               |
| `"not_yet_implemented"` | the output format is unknown                                                                                             |

A file that exists but is empty, has no known type or cannot be opened has the status `"ok"`. Test
`record.messages` to find such files:

```python
from pathlib import Path

import exifmodern

Path("empty.jpg").touch()
result = exifmodern.read_files(("photo.jpg", "empty.jpg", "missing.jpg"), tags=("Make",))
print(result.status)
for record in result.records:
    print(record.path, record.values.get("Make"), record.messages)
for diagnostic in result.diagnostics:
    print(diagnostic.code, "|", diagnostic.message)
```

```text
unsupported
photo.jpg FUJIFILM ()
empty.jpg None ('Error: File is empty',)
requested_tag_not_rendered | empty.jpg: absent_source_data: Make (The file has no Make.)
error_file_not_found | Error: File not found - missing.jpg
```

The diagnostic `requested_tag_not_rendered` means that a file does not have a requested tag. It does not
change the status.

Exceptions are raised for wrong use of the API: `KeyError` by `require()`, and `ValueError` by `read_args()` and
by the writing functions for something that is not the name of a tag.

### Diagnostic

| Field     | Content                                                               |
| --------- | --------------------------------------------------------------------- |
| `code`    | a name for the kind of problem                                        |
| `message` | a text for people                                                     |
| `details` | a dictionary with more information, for example the `path`, or `None` |

These codes occur when files are read:

| Code                                 | Meaning                                                                         | Changes the status |
| ------------------------------------ | ------------------------------------------------------------------------------- | ------------------ |
| `error_file_not_found`               | the file does not exist                                                         | yes                |
| `file_read_failed`                   | the operating system reported another error than a missing file                 | yes                |
| `requested_tag_not_rendered`         | a requested tag is missing                                                      | no                 |
| `files_failed_condition`             | some files did not meet a condition                                             | no                 |
| `read_graph_diagnostic`              | a note from a reader                                                            | no                 |
| `public_output_filter_not_connected` | the expression in `output_filter` cannot be compiled, so values are not changed | yes                |
| `numeric_output_not_connected`       | some tags have only converted text, although `numeric_output` was set           | yes                |
| `unsafe_binary_output_blocked`       | binary data was left out because of `unsafe_binary_policy`                      | no                 |
| `plot_warning`, `plot_error`         | a note about a plot, or the reason why there is none                            | only `plot_error`  |

## The package `exifmodern.public_api`

This package has a function for each operation. The function takes one request object and returns one
result object. All of them are frozen dataclasses.

| Function               | Request                  | Result                  |
| ---------------------- | ------------------------ | ----------------------- |
| `read_metadata()`      | `MetadataReadRequest`    | `MetadataReadResult`    |
| `write_metadata()`     | `MetadataWriteRequest`   | `MetadataWriteResult`   |
| `inspect_file()`       | `FileInspectRequest`     | `FileInspectResult`     |
| `query_capabilities()` | `CapabilityQueryRequest` | `CapabilityQueryResult` |
| `query_tag_lookup()`   | `PublicTagLookupRequest` | `PublicTagLookupResult` |

```python
from pathlib import Path

from exifmodern.public_api import MetadataReadRequest, OutputRenderRequest, read_metadata

result = read_metadata(
    MetadataReadRequest(
        paths=(Path("photo.jpg"),),
        tags=("Make", "FNumber"),
        render=OutputRenderRequest(format="json", include_group_names=True),
    )
)
print(result.rendered_text, end="")
```

```text
[{
  "SourceFile": "photo.jpg",
  "IFD0:Make": "FUJIFILM",
  "ExifIFD:FNumber": 0.64
}]
```

### MetadataReadRequest

| Field                     | Default                 | Meaning                                                                                                                                                                                                                                                                | Option                   |
| ------------------------- | ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------ |
| `paths`                   |                         | files and folders, as a tuple of `Path`                                                                                                                                                                                                                                |                          |
| `tags`                    | `()`                    | the tags to return                                                                                                                                                                                                                                                     | `-TAG`                   |
| `tag_exclusions`          | `()`                    | tags to leave out, as `PublicReadTagExclusion("GPS:all")`                                                                                                                                                                                                              | `--TAG`                  |
| `recursive`               | `False`                 | also read folders in folders                                                                                                                                                                                                                                           | `-r`                     |
| `recurse_dot_directories` | `False`                 | also read the folders below the named ones, including those whose names start with a dot                                                                                                                                                                               | `-r.`                    |
| `ignore_directories`      | `()`                    | names of folders to leave out                                                                                                                                                                                                                                          | `-i`                     |
| `extension_filters`       | `()`                    | `ExtensionFilter("jpg")`, or with the mode `"exclude"` or `"include_extra"`                                                                                                                                                                                            | `-ext`, `--ext`, `-ext+` |
| `conditions`              | `()`                    | `PublicReadCondition("-if", expression)`. With `"-if4"`, the expression only sees what `fast_scan_level=4` reads                                                                                                                                                       | `-if`                    |
| `file_order`              | `()`                    | `PublicReadFileOrder("-fileOrder", "-CreateDate")`. The minus sign reverses the order                                                                                                                                                                                  | `-fileOrder`             |
| `alternate_files`         | `()`                    | `PublicReadAlternateFile("-file1", path, 1)` adds the tags of another file as the group `File1`. Conditions and formats use `$File1:Make`. In `values`, they need `include_group_names=True` and `group_name_families=(8, 1)`, and have keys such as `File1:IFD0:Make` | `-file1`                 |
| `source_files`            | `()`                    | `PublicReadSourceFile("-srcfile", path)`: a format for the name of the file to read instead                                                                                                                                                                            | `-srcfile`               |
| `user_params`             | `()`                    | `PublicUserParam("-userParam", name, value)`: values for conditions and formats. `name` is in small letters                                                                                                                                                            | `-userParam`             |
| `fast_scan_level`         | `None`                  | how little to read of a file                                                                                                                                                                                                                                           | `-fast`                  |
| `render`                  | `OutputRenderRequest()` | the form of the keys, values and text                                                                                                                                                                                                                                  |                          |
| `geolocation_only`        | `False`                 | read no file, and look up the place in the option `Geolocation`. `paths` then needs one placeholder, `Path("-")`                                                                                                                                                       | `-api Geolocation`       |

The first argument of these classes is the option as text. That of a condition must be `"-if"`, or `"-if"` with a number,
which limits what is read as on the command line. For the others, it is only a label
for the results. `fast_pass` of a file order is the number in options such as `-fileOrder4`.

If a request needs many of these fields, `exifmodern.read_args()` is shorter.

```python
from pathlib import Path

from exifmodern.public_api import (
    ExtensionFilter,
    MetadataReadRequest,
    PublicReadCondition,
    read_metadata,
)

result = read_metadata(
    MetadataReadRequest(
        paths=(Path("photos"),),
        tags=("Make",),
        recursive=True,
        extension_filters=(ExtensionFilter("jpg"),),
        conditions=(PublicReadCondition("-if", "$Make eq 'Canon'"),),
    )
)
print([str(record.path) for record in result.records], result.condition_failed_count)
```

```text
['photos/Canon.jpg'] 2
```

### OutputRenderRequest

The fields of this class correspond to options of the command line. [`cli.md`](cli.md#output-formats)
describes the formats.

These fields change the keys and values in `values` as well as the text:

| Field                                       | Default      | Meaning                                                                                                                   | Option             |
| ------------------------------------------- | ------------ | ------------------------------------------------------------------------------------------------------------------------- | ------------------ |
| `include_group_names`                       | `False`      | put the group before the name                                                                                             | `-G1`              |
| `group_name_families`                       | `()`         | the families of the groups: `(0,)`, or `(0, 2)` for two groups. Empty means family 1                                      | `-G0`, `-G0:2`     |
| `allow_duplicate_tags`                      | `False`      | keep tags that occur more than once. In `values`, a key can only occur once, so also request groups, or use `lines`       | `-a`               |
| `include_unknown_tags`, `unknown_tag_level` | `False`, `0` | also return unknown tags. Level 2 includes those in binary blocks. The level only counts with `include_unknown_tags=True` | `-u`, `-U`         |
| `numeric_output`                            | `False`      | values before the conversion to text                                                                                      | `-n`               |
| `structured_output`                         | `False`      | XMP structures as `StructureValue`                                                                                        | `-struct`          |
| `list_item_index`                           | `None`       | return only this item of each list, counted from 0                                                                        | `-listItem`        |
| `missing_tag_value`                         | `None`       | the value of requested tags that are missing                                                                              | `-f`               |
| `extract_embedded_level`                    | `0`          | read documents and timed metadata inside a file                                                                           | `-ee`              |
| `request_all_level`                         | `0`          | also extract tags that are normally only extracted by name                                                                | `-api RequestAll`  |
| `scan_for_xmp`                              | `False`      | search all of the file for XMP                                                                                            | `-scanForXMP`      |
| `suppress_binary_tags`                      | `False`      | leave out binary data                                                                                                     | `--b`              |
| `output_filter`                             | `None`       | a Perl expression that changes `$_` for each value. It does nothing with `numeric_output`                                 | `-api Filter`      |
| `ignore_minor_errors`                       | `False`      | ignore minor errors and warnings                                                                                          | `-m`               |
| `reads_compressed_files`                    | `False`      | read the content of files whose names end in `.gz` or `.bz2`                                                              | `-z`               |
| `exiftool_options`                          | `()`         | other API options, as pairs of name and value: `(("DateFormat", "%Y"),)`                                                  | `-api`, `-d`, `-c` |

These fields affect the text. Some of them also change `values`, which the table says:

| Field                                             | Default               | Meaning                                                                                                                                                      | Option                         |
| ------------------------------------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------ |
| `format`                                          | `"text"`              | `"text"`, `"json"`, `"xml"`, `"csv"`, `"tab"`, `"html"`, `"php"`, `"html_dump"` or `"plot"`. `"xml"` also adds the groups of family 1 to the keys            | `-j`, `-X`, ...                |
| `short_output_level`                              | `0`                   | 1 for names instead of descriptions, 2 without columns, 3 for values only, below 0 for two lines                                                             | `-s`, `-S`, `-s3`, `-l`        |
| `short_tag_names`, `very_short_output`            | `False`               | the same as levels 1 and 2                                                                                                                                   | `-s`, `-S`                     |
| `group_headings`                                  | `False`               | with `include_group_names`, print each group once as a heading                                                                                               | `-g`                           |
| `argument_format`                                 | `False`               | print tags as arguments that write them                                                                                                                      | `-args`                        |
| `sort_output`, `sort_order`, `sorts_by_group`     | `False`, `""`, `True` | sort by name, or by another order such as `"Group1"`; whether output with groups is sorted by them                                                           | `-sort`, `-api Sort`, `--sort` |
| `csv_delimiter`                                   | `","`                 | what stands between the values of a table                                                                                                                    | `-csvDelim`                    |
| `xml_tag_id_format`, `xml_include_table_metadata` | `"none"`, `False`     | show the IDs of tags as `"decimal"` or `"hex"`; add the names of tables to XML                                                                               | `-D`, `-H`, `-X -t`            |
| `join_list_values`, `list_separator`              | `False`, `", "`       | print a list as one text with this separator in JSON, PHP and XML too. Other formats always do. `values` still has lists                                     | `-sep`                         |
| `print_format_templates`                          | `()`                  | `PublicPrintFormatTemplate("inline", text, lines)`. `lines` is a tuple with the lines of the text, and each must end with a line feed                        | `-p`                           |
| `missing_value_in_expressions`                    | `None`                | the value of missing tags in conditions and formats                                                                                                          | `-api MissingTagValue`         |
| `escape`, `escapes_c`                             | `""`, `False`         | escape values for `"HTML"` or `"XML"`, or as in C. `escape` and `format="html"` also change `values`                                                         | `-E`, `-ex`, `-ec`             |
| `output_charset`, `prints_bytes`                  | `"UTF8"`, `False`     | the character set. With `prints_bytes`, text and `values` have surrogates for bytes that are not UTF-8, for writing with the error handler `surrogateescape` | `-charset`                     |
| `language_code`                                   | `"en"`                | the language of descriptions, and of converted values in `values`                                                                                            | `-lang`                        |
| `verbose_level`, `keeps_tags_with_verbose`        | `0`, `False`          | describe the structure of the file, and print the tags as well                                                                                               | `-v`                           |
| `html_dump_level`, `plot_settings`                | `0`, `""`             | details of a dump, from 1 to 3, and options of a plot such as `"Type=Histogram"`                                                                             | `-htmlDump`, `-api Plot`       |
| `progress_step`                                   | `0`                   | used by the command line for `-progress`                                                                                                                     | `-progress`                    |

These fields are for output as bytes and to files:

| Field                                   | Default                      | Meaning                                                                                                              | Option     |
| --------------------------------------- | ---------------------------- | -------------------------------------------------------------------------------------------------------------------- | ---------- |
| `binary_output`                         | `False`                      | put the values of the tags into `rendered_binary`, without names. `values` then has numbers as with `numeric_output` | `-b`       |
| `binary_separator`, `binary_terminator` | `"\n"`, `""`                 | what stands between the items of a list then, and after each tag                                                     | `-sep`     |
| `output_file_routing`                   | `OutputFileRoutingRequest()` | write the output to files. See the next section                                                                      | `-w`, `-W` |

### Output files

`OutputFileRoutingRequest` has these fields:

- `per_source_file`: `OutputPerSourceFileRouting(format_template, overwrite_policy)` writes one file for each
  source, as `-w`.
- `per_tag_file`: `OutputPerTagFileRouting(format_template, overwrite_policy, extension_filters)` writes one
  file for each tag, as `-W`. `OutputTagFileExtensionFilter(extension, mode)` limits the extensions; `mode` is
  `"include"` or `"exclude"`.
- `unsafe_binary_policy`: `"suppress_binary_tags"` leaves binary data out of `rendered_binary`.
  `"request_all_allows_unsafe"` also extracts tags with large data. With the default, `"explicit_tags_only"`, JSON, PHP and
  XML output with `binary_output` leaves out protected blocks of data, unless they are requested by name.

`overwrite_policy` is `"error_if_exists"` (default), `"overwrite_existing"`, `"append_existing"` or
`"overwrite_new_then_append"`, which replaces a file that existed before and then appends to it.

```python
from pathlib import Path

from exifmodern.public_api import (
    MetadataReadRequest,
    OutputFileRoutingRequest,
    OutputPerSourceFileRouting,
    OutputRenderRequest,
    read_metadata,
)

to_files = OutputFileRoutingRequest(per_source_file=OutputPerSourceFileRouting("texts/%f.txt"))
request = MetadataReadRequest(
    paths=(Path("photo.jpg"),),
    tags=("Make",),
    render=OutputRenderRequest(output_file_routing=to_files),
)
for _ in range(2):
    files = read_metadata(request).output_files
    assert files is not None
    print(list(files.created), files.failures, files.messages)
```

```text
['texts/photo.txt'] 0 []
[] 1 ['Output file texts/photo.txt already exists for photo.jpg']
```

An output file that could not be written does not change the status of the result. Test `failures`.

### MetadataReadResult

| Field                              | Content                                                                                                           |
| ---------------------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `request`                          | the request                                                                                                       |
| `status`, `diagnostics`            | see [status and messages](#status-and-messages)                                                                   |
| `records`                          | a [`MetadataReadRecord`](#metadatareadrecord) for each file that was read                                         |
| `rendered_text`, `rendered_binary` | the output for all files. `verbose_text` is only in the records                                                   |
| `output_files`                     | `None`, or an object with the names of the output files in `created` and `appended`, and the number of `failures` |
| `file_count`                       | the number of files that were found                                                                               |
| `condition_failed_count`           | how many of them did not meet the conditions                                                                      |
| `failed_condition`                 | for each of those: its position, its name, and a warning from the expression                                      |

### MetadataReadRecord

| Field                              | Content                                                                                                                          |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- |
| `path`                             | the file                                                                                                                         |
| `values`                           | the tags, as described under [names and values](#names-and-values)                                                               |
| `lines`                            | the tags in the order of the output, including repeated ones. Each has a `group`, `name`, `value`, and the `tag` with its origin |
| `messages`                         | warnings and errors about the content, such as `"Warning: ..."`                                                                  |
| `rendered_text`, `rendered_binary` | the output for this file. JSON, XML, CSV, PHP and plots have one text for all files, which is only in the result                 |
| `position`                         | which of the files this is, counted from 1                                                                                       |
| `verbose_text`                     | what `verbose_level` produced. It belongs before `rendered_text`                                                                 |
| `original_name`                    | the name that the file had in the camera or converter, if the metadata has it                                                    |

### Writing with request objects

`write_metadata()` makes the same changes in several files:

```python
from pathlib import Path

from exifmodern.public_api import (
    MetadataAssignment,
    MetadataCopy,
    MetadataWriteRequest,
    write_metadata,
)

result = write_metadata(
    MetadataWriteRequest(
        paths=(Path("photo.jpg"), Path("second.jpg")),
        changes=(
            MetadataAssignment("GPS:All", operation="delete"),
            MetadataCopy(Path("template.jpg"), ("Copyright",)),
            MetadataAssignment("Keywords", "travel; launch"),
        ),
        policy="overwrite_original",
        list_separator="; ",
    )
)
print(result.status, [str(path) for path in result.changed_paths])
```

```text
ok ['photo.jpg', 'second.jpg']
```

| Field of `MetadataWriteRequest` | Default               | Meaning                                                                                        |
| ------------------------------- | --------------------- | ---------------------------------------------------------------------------------------------- |
| `paths`                         |                       | files and folders                                                                              |
| `changes`                       | `()`                  | `MetadataAssignment` and `MetadataCopy` objects. They take effect in this order                |
| `policy`                        | `"preserve_original"` | what happens to the original file                                                              |
| `preserve_file_times`           | `False`               | keep the modification date                                                                     |
| `output_path`                   | `None`                | a file, a folder or a format for new files, as text                                            |
| `list_separator`                | `None`                | split the values of list tags at this text                                                     |
| `tag_lookup_package_path`       | `None`                | add diagnostics that tell in which tables the tags occur. This does not change what is written |

`MetadataAssignment(tag, value="", operation="set")` changes a tag. The operation is `"set"`, `"set_from_file"` with the name of a file that has the value, `"add_list_value"`,
`"delete_list_value"` or `"delete"`. `MetadataCopy(source, tags=())` copies tags from another file, or all tags.

Without changes and without an `output_path`, nothing is done, and the status is `"ok"`.

### MetadataWriteResult

The fields are `request`, `status` (`"ok"` or `"failed"`), `diagnostics` and `changed_paths`.
[`write-workflows.md`](write-workflows.md#the-result) describes them.

### Inspecting files

`inspect_file()` returns a record for each file, with its `path`, `file_type`, `values` with groups of family
1, and `structure`. The structure describes the segments of a JPEG file or the chunks of a RIFF file, and is
empty for other files.

```python
from pathlib import Path

from exifmodern.public_api import FileInspectRequest, inspect_file

result = inspect_file(FileInspectRequest((Path("sound.wav"),)))
record = result.records[0]
print(result.status, record.file_type)
print([(chunk["chunk_id"], chunk["payload_length"]) for chunk in record.structure["chunks"]])
```

```text
ok WAV
[('fmt ', 16), ('LIST', 24), ('LIST', 140), ('data', 0)]
```

The status is `"ok"`, or `"unsupported"` if at least one file could not be read. The codes of the diagnostics
are then `file_inspect_failed` and `unsupported_file_format`.

### Looking up tags

`query_tag_lookup()` searches ExifTool's index of tag names. `package_path` is the index in the package:

```python
from exifmodern.package_resources import generated_index_package_path
from exifmodern.public_api import PublicTagLookupRequest, query_tag_lookup

result = query_tag_lookup(
    PublicTagLookupRequest(
        package_path=generated_index_package_path(),
        tag_names=("Make", "FileType", "Nonsense"),
        writable_tag_names=("Title", "XMP-dc:Title"),
    )
)
for found in result.tag_results:
    print(found.request.tag_name, found.status, len(found.candidates))
for selection in result.writable_selections:
    print(selection.request.raw_name, selection.outcome, len(selection.candidates))
```

```text
Make resolved 10
FileType exists_only 0
Nonsense not_found 0
Title ambiguous 11
XMP-dc:Title resolved 11
```

[`cli.md`](cli.md#tag-lookup) explains each status and outcome. A candidate has the `table_name`, `tag_ids` and
the groups `family0` and `family1`. `PublicTagLookupResult` has the fields `request`, `status`, `diagnostics`,
`tag_results`, `writable_selections`, and `summary` with counts.

`query_capabilities()` returns the list of features as `CapabilityDescriptor` objects in `capabilities`. Each has a
`name`, `status`, `summary`, and `surfaces` with its parts:

```python
from exifmodern.public_api import CapabilityQueryRequest, query_capabilities

for capability in query_capabilities(CapabilityQueryRequest()).capabilities:
    print(capability.name, capability.status)
```

```text
capabilities ok
read ok
inspect ok
api-configuration ok
geolocation ok
write ok
privacy ok
```

`CapabilityQueryRequest` also has `tag_names` and `writable_tag_names`, which need `tag_lookup_package_path`, and
`include_experimental`, which has no effect at present. The result then has `tag_lookup_capabilities`,
`tag_lookup_writable_selections` and `tag_lookup_summary`.

### Conversion to JSON

These functions return dictionaries that `json.dumps()` accepts. Binary data becomes base64 text.

| Function                                      | For                                                                          |
| --------------------------------------------- | ---------------------------------------------------------------------------- |
| `metadata_read_result_to_json_value()`        | `MetadataReadResult`, without the `lines` of its records                     |
| `metadata_write_result_to_json_value()`       | `MetadataWriteResult`. The same as the output of `exifmodern write`          |
| `file_inspect_result_to_json_value()`         | `FileInspectResult`. The same as the output of `exifmodern inspect`          |
| `capability_query_result_to_json_value()`     | `CapabilityQueryResult`. The same as the output of `exifmodern capabilities` |
| `public_tag_lookup_result_to_json_value()`    | `PublicTagLookupResult`. The same as the output of `exifmodern tag-lookup`   |
| `output_render_request_to_json_value()`       | the main fields of an `OutputRenderRequest`                                  |
| `output_file_routing_request_to_json_value()` | `OutputFileRoutingRequest`                                                   |

### Type aliases

| Name                          | Values                                                                                              |
| ----------------------------- | --------------------------------------------------------------------------------------------------- |
| `RenderFormat`                | the formats of `OutputRenderRequest.format`                                                         |
| `PublicOperationStatus`       | `"ok"`, `"unsupported"`, `"not_yet_implemented"`, `"condition_failed"`                              |
| `WritePolicy`                 | the values of `policy`                                                                              |
| `MetadataAssignmentOperation` | the operations of `MetadataAssignment`                                                              |
| `OutputFileOverwritePolicy`   | the values of `overwrite_policy`                                                                    |
| `UnsafeBinaryOutputPolicy`    | the values of `unsafe_binary_policy`                                                                |
| `UnsupportedReason`           | codes of diagnostics for operations that are not connected. Only `renderer_not_connected` can occur |

## Stability

The names in `exifmodern.__all__` and `exifmodern.public_api.__all__` are the public API. Version 0.3.1 does not
promise that they stay the same in later versions. Other modules, such as `exifmodern.table_engine`, are
internal and can change at any time. The exceptions are the few classes that this document imports from
other modules.

## Performance

- Request only the tags that you need, and pass several files to `read_files()` in one call.
- Prefer `open_file()` to `from_bytes()` for files on disk, because the latter writes a temporary file.
- The first read in a process is slower, because it loads the tag tables that it needs.

[`performance.md`](performance.md) has measured times.
