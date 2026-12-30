# ExifModern

ExifModern reads, writes and copies the metadata of image, video, audio and document files. It is a
port of [ExifTool](https://exiftool.org) to Python 3.15. It takes the arguments of the command `exiftool`,
prints the same output, and has an API for Python programs.

ExifModern runs ExifTool's own tag tables, with the Perl expressions in them, in a small Perl virtual
machine that is written in Python. Neither Perl nor ExifTool has to be installed. This version follows
ExifTool 13.72.

This page shows how to install the program and how to do the most common tasks. The documents listed at
the [end](#documentation) describe each part completely.

## Installation

ExifModern is not on PyPI. Use it from a checkout of this repository, with [uv](https://docs.astral.sh/uv/). It needs
Python 3.15 or newer, which uv downloads if it is missing, and the packages `brotli` and `lark`.

In the folder of the checkout, this reads a file without installing a command:

```sh
uv run exifmodern photo.jpg
```

From any other folder, name the checkout:

```sh
uv run --project /path/to/checkout exifmodern photo.jpg
```

To have the command `exifmodern` in every folder, install it from the folder of the checkout:

```sh
uv tool install .
```

If your shell does not find it afterwards, run `uv tool update-shell` and open a new terminal. The examples below use
the installed command. Without it, write `uv run exifmodern` instead of `exifmodern`. The installed command also starts faster, see
`docs/performance.md`.

`-ver` prints the version of ExifModern. With `-v`, it also names the version of ExifTool:

```console
$ exifmodern -ver -v
ExifModern version 0.3.1, as ExifTool 13.72
Python version 3.15.2
Platform: darwin
```

## Reading

Use a photo of your own as `photo.jpg`, and a folder with photos as `photos`. The output that is shown here is that of the
file `GPS.jpg` in ExifTool's test images, so yours differs. Commands that write keep the original as `photo.jpg_original`,
unless they have the option `-overwrite_original`.

Without options, all tags are printed with their descriptions. A name after a minus sign selects a tag:

```console
$ exifmodern -Make -Model -DateTimeOriginal photo.jpg
Make                            : FUJIFILM
Camera Model Name               : FinePixS1Pro
Date/Time Original              : 2002:07:13 15:58:28

$ exifmodern -j -G1 -n -GPSLatitude photo.jpg
[{
  "SourceFile": "photo.jpg",
  "GPS:GPSLatitude": 54.9896666666667,
  "Composite:GPSLatitude": 54.9896666666667
}]
```

`-j` prints JSON, `-G1` adds the group of each tag, and `-n` prints values as numbers instead of text.

| Command                                                   | Purpose                                            |
| --------------------------------------------------------- | -------------------------------------------------- |
| `exifmodern -r -ext jpg photos`                           | read all JPEG files in a folder and those below it |
| `exifmodern -csv -Make -Model photos`                     | print a table with a column for each tag           |
| `exifmodern -b -ThumbnailImage photo.jpg > thumbnail.jpg` | save the bytes of a tag                            |
| `exifmodern -if '$Make eq "Canon"' -filename photos`      | print the names of the files that meet a condition |

## Writing

| Command                                                            | Purpose                  |
| ------------------------------------------------------------------ | ------------------------ |
| `exifmodern -Artist="Jane Example" photo.jpg`                      | keeps photo.jpg_original |
| `exifmodern -XMP-dc:Title="Example title" -o edited.jpg photo.jpg` | writes a new file        |
| `exifmodern -gps:all= -overwrite_original photo.jpg`               | deletes the position     |
| `exifmodern -tagsFromFile other.jpg -all:all photo.jpg`            | copies all tags          |

## Removing private data

`exifmodern privacy` removes what a photo tells about you, in one step: positions, serial numbers of the camera and the lens,
all times, names, comments, IDs, previews, and the maker notes with their unknown fields. The picture itself, its colors and
orientation stay, and so do the camera model and the exposure:

```console
$ exifmodern privacy -o public.jpg photo.jpg
photo.jpg -> public.jpg
  removed: 8 person, 8 position, 5 other metadata, 4 text, 4 time, 1 preview
```

`--in-place` replaces the file instead, without a copy of the original. `--strict` removes the camera and the exposure too, and
`--check` only tells what is private. The new file is read again before you get it. If something private cannot be removed, no
file is written, and the command says why. `docs/write-workflows.md` describes the details.

## Listing tags and file types

| Command                       | Purpose                                |
| ----------------------------- | -------------------------------------- |
| `exifmodern -listw -EXIF:all` | the EXIF tags that can be written      |
| `exifmodern -listf`           | the file types                         |
| `exifmodern -listgeo`         | the cities of the geolocation database |

## Subcommands

`exifmodern` has these commands in addition to the options of ExifTool. Each prints its options with
`--help`.

| Command        | Purpose                                                                      |
| -------------- | ---------------------------------------------------------------------------- |
| `read`         | the same as `exifmodern` without a command, with some long names for options |
| `inspect`      | print the tags and the segments or chunks of a file as JSON                  |
| `write`        | set and delete tags, and print the result as JSON                            |
| `privacy`      | remove what files tell about their owner, and check the result               |
| `server`       | keep a process running that answers requests from other programs             |
| `capabilities` | print which features work                                                    |
| `tag-lookup`   | print the tag tables that contain a tag                                      |
| `listgeo`      | print the cities of the geolocation database as CSV or JSON                  |
| `package-data` | print the paths and sizes of the installed data files                        |

## Python API

`uv add /path/to/checkout` adds ExifModern to a project that is managed by uv. For a single script, use
`uv run --project /path/to/checkout example.py`.

`exifmodern.open_file()` returns an object that reads the file when a value is first requested:

```python
import exifmodern

image = exifmodern.open_file("photo.jpg")
print(image.value("Make"), image.value("ImageWidth"))  # FUJIFILM 120
```

`exifmodern.set_tags()` writes at once. `edit()` collects changes until `save()` is called:

```python
import exifmodern

result = exifmodern.set_tags(
    "photo.jpg", {"XMP-dc:Title": "Example title"}, output_path="titled.jpg"
)
print(result.status, [str(path) for path in result.changed_paths])  # ok ['titled.jpg']

edit = exifmodern.open_file("photo.jpg").edit().remove_gps().set("Artist", "Jane Example")
edit.save(output_path="public.jpg")
```

`exifmodern.public_api` has the request and result classes for everything else, such as folders,
conditions and output formats.

## Server and client

Starting Python takes a large part of the time of a short command. `exifmodern server` starts it once.
The client `exifc` sends the arguments of a command to the server, prints what comes back, and ends with
the exit status of the command:

```sh
exifmodern server --port 8765
```

Then, in another terminal:

```sh
exifc --port 8765 -- -j -Make /home/me/photo.jpg
```

`exifc` is a small Rust program in `tools/exifmodern_rust_client`. Its `README.md` describes how to build
it, and what does not work through a server. In a Python program, use the API instead.

## Compatibility

ExifTool is created and maintained by Phil Harvey. ExifModern is a separate program.

This version follows ExifTool 13.72. All 12,376 tags of ExifTool's 201 test images have the same value in both
programs. Complete output is compared as well, also for files made for tags that those images lack:

| Compared                                       | Same result    |
| ---------------------------------------------- | -------------- |
| Reading, with 13 sets of options for each file | 3,559 of 3,559 |
| Writing, copying and deleting tags             | 6,185 of 6,185 |
| Combinations of options                        | 1,251 of 1,251 |
| Tables of tags, with made-up data for each     | 1,583 of 1,583 |
| Types of files, for all 339 extensions         | 2,124 of 2,124 |
| Damaged files                                  | 631 of 634     |
| Lists of tags, groups and file types           | 54 of 55       |

ExifModern also has metadata that ExifTool 13.72 does not show:

- the codec settings of video and audio in MOV and MP4 files, such as `AVCProfile`, `BitDepthLuma` and
  `AudioProfile`
- the gain map of HDR photos in HEIC files, such as `GainMapAlternateHeadroom`
- more fields in the maker notes of iPhones, such as `LuxLevel` and `CameraTemperature`, and of Panasonic cameras,
  such as `PreciseFocalLength`
- values that a mistake in ExifTool drops: `DeviceAltitude` in MXF, `IPv4Addr` in PCAP, and the address, user and password of FTP links in
  LNK files

Its database of 119,399 cities is built directly from [GeoNames](https://www.geonames.org) (CC BY 4.0). Unlike the one in
ExifTool, it has exact populations, 315,951 other names, and translations into 18 languages:

```console
$ exifmodern -s3 -lang de -api geolocation=48.1375,11.5755 -GeolocationCity -GeolocationPopulation
München
1505005
```

On average, it is faster than ExifTool. Reading a file in a new process takes 0.86 times the processor time, as an average of 131
types, and reading 201 files in one command 0.85 times. Changing a tag takes 0.57 times the time, and listing tags as little as
0.06 times. In a process that keeps running, most files are read in a few milliseconds. `docs/performance.md` has all measurements.

Keep the originals when you write to raw files. Types without a sample in ExifTool's tests, such as Hasselblad 3FR and Sony ARW,
are compared with files made for that purpose.

`docs/cli.md` lists all differences of the command line.

## Documentation

| Document                    | Contents                                                                                              |
| --------------------------- | ----------------------------------------------------------------------------------------------------- |
| `docs/cli.md`               | commands, options, output formats, exit status, differences from ExifTool                             |
| `docs/python-native-api.md` | all functions and classes of the Python API                                                           |
| `docs/write-workflows.md`   | writing with commands, Python and JSON, removing private data, and what happens to the original       |
| `docs/configuration.md`     | your own tags, shortcuts, types of files, lenses and places, with the configuration files of ExifTool |
| `docs/package-data.md`      | the data files in the package                                                                         |
| `docs/performance.md`       | measured times, compared with ExifTool                                                                |
| `docs/release-model.md`     | what a public release contains                                                                        |
| `CHANGELOG.md`              | what is new in each version                                                                           |

These are the paths in a public release. The development repository has the same files in `docs/public`,
and documents for developers in `docs/architecture` and `docs/development`.

## License

ExifModern has a license of its own, [The Sovereign Individual's Covenant License 1.0](LICENSE). Individuals may use,
change and share it for their own projects, free of charge. Companies, and people who work for them in that work, may
not use it. Read the whole text before you use ExifModern for anything else than a project of your own.
