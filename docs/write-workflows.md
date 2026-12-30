# Writing metadata

This document describes how to set, delete and copy tags, what the result of a write means, and what
happens to the original file. After reading it, you can change files with a command, from Python, or with
JSON output for another program.

ExifModern writes the formats that ExifTool can write, by ExifTool's rules. A tag name without a group goes
to the group that ExifTool prefers, for example `Artist` to `IFD0` in a JPEG file. `exifmodern -listw` lists
the tags that can be written, and `exifmodern -listwf` the file types.

There are three interfaces to the same code:

| Interface                                                                  | Result                                       |
| -------------------------------------------------------------------------- | -------------------------------------------- |
| options of ExifTool, such as `exifmodern -Artist="Jane Example" photo.jpg` | text messages and an exit status             |
| Python, for example `exifmodern.set_tags()`                                | an object of the class `MetadataWriteResult` |
| `exifmodern write`                                                         | JSON and an exit status                      |

## With options of ExifTool

```console
$ exifmodern -Artist="Jane Example" photo.jpg
    1 image files updated
$ ls -1 photo.jpg*
photo.jpg
photo.jpg_original
```

More examples:

| Command                                                             | Purpose                          |
| ------------------------------------------------------------------- | -------------------------------- |
| `exifmodern -Artist="Jane Example" -o new.jpg photo.jpg`            | write a new file                 |
| `exifmodern -overwrite_original -gps:all= photo.jpg`                | delete a group                   |
| `exifmodern -Keywords=travel -Keywords=launch photo.jpg`            | replace a list                   |
| `exifmodern -Keywords+=launch -Keywords-=travel photo.jpg`          | change items of a list           |
| `exifmodern "-DateTimeOriginal+=1:30" photo.jpg`                    | shift a date by 1 h 30 min       |
| `exifmodern -tagsFromFile source.jpg -all:all photo.jpg`            | copy all tags to the same groups |
| `exifmodern "-FileName<CreateDate" -d %Y%m%d_%H%M%S%%-c.%%e photos` | rename files by date             |
| `exifmodern -csv=changes.csv photos`                                | values from a table              |
| `exifmodern "-ThumbnailImage<=small.jpg" photo.jpg`                 | the content of a file as a value |

`-csv=FILE` reads a table whose column `SourceFile` names the files and whose other columns are tags:

```console
$ cat changes.csv
SourceFile,Artist
q1.jpg,Ann
q2.jpg,Bob
$ exifmodern -csv=changes.csv -overwrite_original q1.jpg q2.jpg
    2 image files updated
```

The number of files is printed even if a value was refused. The warnings on standard error tell which one:

```console
$ exifmodern -Orientation=sideways -Artist=J photo.jpg
Warning: Can't convert IFD0:Orientation (not in PrintConv)
    1 image files updated
$ exifmodern -Orientation=sideways photo.jpg
Warning: Can't convert IFD0:Orientation (not in PrintConv)
Nothing to do.
```

The first command ends with status 0, and the second one with 1. [`cli.md`](cli.md#exit-status) lists the
meanings of the exit status.

## With Python

These functions write one file at once:

```python
import exifmodern

exifmodern.set_tags("photo.jpg", {"Artist": "Jane Example"}, output_path="new.jpg")
exifmodern.delete_tags("photo.jpg", "XMP-dc:Title", "GPS:All", output_path="clean.jpg")
exifmodern.remove_gps("photo.jpg", policy="overwrite_original")
```

`edit()` collects several changes for one write. An edit object is immutable: each method returns a new
one, so that several variants can start from the same object. Nothing is written before `save()` or
`save_in_place()`.

```python
import exifmodern

without_gps = exifmodern.open_file("photo.jpg").edit().remove_gps()

result = (
    without_gps.copy_from("template.jpg", "Copyright", "XMP-dc:all")
    .set("Artist", "Jane Example")
    .set("Keywords", "travel")
    .add("Keywords", "launch")
    .save(output_path="public.jpg")
)
```

| Method                        | Option of ExifTool            | Effect                                                                                                    |
| ----------------------------- | ----------------------------- | --------------------------------------------------------------------------------------------------------- |
| `set(tag, value)`             | `-TAG=VALUE`                  | set a tag. Several calls for a list tag set several items                                                 |
| `set(tag, "")`                | `-TAG^=`                      | set an empty value. It does not delete the tag                                                            |
| `set_tags({tag: value, ...})` | `-TAG=VALUE ...`              | the same for several tags                                                                                 |
| `add(tag, value)`             | `-TAG+=VALUE`                 | add an item to a list, or shift a date or a number                                                        |
| `delete_value(tag, value)`    | `-TAG-=VALUE`                 | delete an item from a list, or a tag that has this value. Shift a date back by this time                  |
| `delete(*tags)`               | `-TAG=`                       | delete tags, or groups such as `GPS:All`                                                                  |
| `remove_gps()`                | `-GPS:All=`                   | delete the EXIF group with the position                                                                   |
| `copy_from(file, *tags)`      | `-tagsFromFile FILE -TAG ...` | copy tags, or all if none are named. `"TARGET<SOURCE"` copies to another tag, and `"-TAG"` leaves one out |

Changes take effect in the order of the calls. Therefore call `delete("All")` before `set()`, not after it.

`remove_gps()` only deletes the EXIF group `GPS`. A file can also have the position in XMP or in the
metadata of a movie. If a position must not be published, use [`remove_private_data()`](#removing-private-data) instead,
which finds all of them, and checks the new file.

`MetadataWriteRequest` in `exifmodern.public_api` changes several files in one call. The
[API reference](python-native-api.md#writing-with-request-objects) describes it.

### The result

| Field           | Content                                                                                                                                                                      |
| --------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status`        | `"ok"`, or `"failed"` if a file could not be written, or if there was nothing to do because no value was valid                                                               |
| `changed_paths` | the files that were written. It is empty if there was nothing to write, for example because a tag to delete does not exist. A tag that is set to the value it has is written |
| `diagnostics`   | the warnings and errors in ExifTool's words. `code` is `"warning"` or `"error"`                                                                                              |
| `request`       | the request that was carried out                                                                                                                                             |

```python
import exifmodern

result = exifmodern.set_tags("photo.jpg", {"Orientation": "sideways", "Artist": "Jane Example"})
print(result.status)
for diagnostic in result.diagnostics:
    print(diagnostic.code, diagnostic.message)
```

```text
ok
warning Can't convert IFD0:Orientation (not in PrintConv)
```

An invalid value is a warning as long as another change can be made. Check `diagnostics`, not only `status`,
if every value matters. These are some results:

| Request                          | `status` | Diagnostic                                                  |
| -------------------------------- | -------- | ----------------------------------------------------------- |
| one of two values is invalid     | `ok`     | `warning Can't convert IFD0:Orientation (not in PrintConv)` |
| the only value is invalid        | `failed` | the warning, and `error Nothing to do.`                     |
| the same with `output_path`      | `ok`     | the warning. The new file is a copy without the change      |
| delete a tag that the file lacks | `ok`     | none, and `changed_paths` is empty                          |
| the source does not exist        | `failed` | `error File not found - missing.jpg`                        |
| the new file exists              | `failed` | `error 'public.jpg' already exists - photo.jpg`             |

A name to set or delete that cannot be that of a tag, such as `"bad tag"` or the option `csv`, raises `ValueError`. Names in
`copy_from()` that do not exist only give a warning.

## What happens to the original

| `policy` in Python              | Option                         | Effect                                                                                            |
| ------------------------------- | ------------------------------ | ------------------------------------------------------------------------------------------------- |
| `"preserve_original"` (default) | none                           | the original is renamed to `photo.jpg_original`. If a file of this name exists, it stays as it is |
| `"overwrite_original"`          | `-overwrite_original`          | the new file replaces the original                                                                |
| `"overwrite_original_in_place"` | `-overwrite_original_in_place` | the content is replaced in the same file, which keeps its attributes and hard links               |

`save_in_place()` uses `"overwrite_original"`.

A new file is completely written under a temporary name before it replaces the old one. If an error
occurs, the original remains unchanged.

With `output_path` (option `-o`), the source file stays as it is. Together with `"overwrite_original"` it is
deleted after the new file is written, which moves the file. A file that exists at `output_path` is not
overwritten: this is an error. `"overwrite_original_in_place"` cannot be combined with `output_path`.

`output_path` can also be a folder, if it exists or ends with a slash. Pass a new folder as text, because `Path` drops the
slash. It can also be a format, in which `%d` is
the folder, `%f` the name and `%e` the extension of the source, so `%d%f_new.%e` writes `photo_new.jpg` next
to `photo.jpg`.

`preserve_file_times=True` in `write_file()`, `with_preserve_file_times()` of an edit, and the option `-P`
keep the modification date of the file.

## With JSON output

```console
$ exifmodern write --delete GPS:All --set Artist="Jane Example" -o public.jpg photo.jpg
{
  "changed_paths": [
    "public.jpg"
  ],
  "diagnostics": [],
  "status": "ok"
}
```

The fields are those of the Python result. `--set TAG+=VALUE` and `--set TAG-=VALUE` change items of a list, and shift dates.
All `--delete` options take effect before the first `--set`. The exit status is 0, or 1 if `status` is
`"failed"`, or 2 if an argument is wrong. [`cli.md`](cli.md#write) lists all options.

## Removing private data

`exifmodern privacy` and `remove_private_data()` make a file that tells nothing about its owner. They delete all metadata, and
copy back only what is known to be harmless. So they also remove what nobody has a name for, such as unknown fields of maker
notes.

| Removed         | Examples                                                                                            |
| --------------- | --------------------------------------------------------------------------------------------------- |
| positions       | GPS in EXIF, XMP, maker notes and movies, and names of places                                       |
| times           | when the picture was taken, digitized and changed, time zones                                       |
| serial numbers  | those of the camera, the lens and the flash, shutter counts                                         |
| persons         | owner, artist, copyright, names of faces                                                            |
| texts           | titles, descriptions, comments, keywords, names of files, software                                  |
| identifiers     | IDs of the picture, of its document and of bursts                                                   |
| previews        | thumbnails, which can show the picture before it was cropped                                        |
| everything else | maker notes, edit histories, data after the end of the picture, such as the movie of a motion photo |

| Stays                                                                               | With `--strict` |
| ----------------------------------------------------------------------------------- | --------------- |
| the picture, which is not compressed again, and its second picture for HDR displays | stays           |
| orientation and colour profile                                                      | stay            |
| make and model of the camera and lens                                               | removed         |
| exposure, aperture, ISO, focal length                                               | removed         |

Either name the new file, or replace the old one:

| Command                                                                     | Effect                                                                                      |
| --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `exifmodern privacy -o public.jpg photo.jpg`                                | write a clean copy                                                                          |
| `exifmodern privacy -o shared/ photos/Canon.jpg photos/GPS.jpg`             | write clean copies to a folder, which is made if it is missing                              |
| `exifmodern privacy -o %d%f_public.%e photo.jpg`                            | write `photo_public.jpg` beside the photo                                                   |
| `exifmodern privacy --in-place photo.jpg`                                   | replace the photo. There is no `photo.jpg_original`, because it would have the private data |
| `exifmodern privacy --strict -o public.jpg photo.jpg`                       | also remove the camera and the exposure                                                     |
| `exifmodern privacy --keep Copyright --keep Artist -o public.jpg photo.jpg` | let these two tags stay                                                                     |

`--check` changes nothing. It lists what is private, and ends with status 1 if there is something, so a script can refuse to
publish a file:

```console
$ exifmodern privacy --in-place photo.jpg
photo.jpg -> .../photo.jpg
  removed: 8 person, 8 position, 5 other metadata, 4 text, 4 time, 1 preview
$ exifmodern privacy --check photo.jpg second.jpg
photo.jpg: nothing private found
second.jpg: ...
...
  time           ExifIFD:DateTimeOriginal = 2003:12:04 06:46:52
...
```

The same from Python:

```python
import exifmodern

for item in exifmodern.find_private_data("photo.jpg"):
    if item.kind == "position":
        print(item.group, item.name, item.value)

result = exifmodern.remove_private_data("photo.jpg", output_path="public.jpg")
print(result.status, result.output_path)
print(exifmodern.find_private_data("public.jpg"))
```

```text
GPS GPSVersionID 2.0.0.0
GPS GPSLatitudeRef North
GPS GPSLatitude 54 deg 59' 22.80"
GPS GPSLongitudeRef West
GPS GPSLongitude 1 deg 54' 51.00"
GPS GPSTimeStamp 14:58:24
GPS GPSMapDatum WGS84
IPTC Country-PrimaryLocationName United Kingdom
ok public.jpg
()
```

### What is checked

The new file is written under a temporary name first. Then all of it is read again, with unknown tags and embedded files, and
its bytes are searched for the serial numbers, times, names and texts of the original. Only if nothing is found does it get
its name. Otherwise nothing is written, the original stays as it was, `status` is `"failed"`, and `remaining` lists what
could not be removed.

These files are always refused:

- **Raw files.** They have data of one individual camera, such as its calibration, and fields that nobody has decoded. Export a
  picture, and clean that.
- **PDF files.** Deleted metadata stays in them, and can be restored.
- **Photoshop files with layers, with `--in-place`.** Layers have names and texts, and can contain whole files with metadata of their
  own. A copy with `-o` has no layers, but the picture that they make up, with its transparency. A warning tells that.
- **Types that ExifModern cannot write**, such as BMP.

Encrypted movies, and those that consist of fragments, can be cleaned although no program can write tags in them. `--keep` does not
work for these.

Movies and HEIC photos have more than tags. The tracks of a movie with positions and measurements are removed, and all media data
that no other track uses are overwritten: iPhones leave an old copy of the metadata there. In HEIC photos, maps of distances and
outlines of persons, skin and hair are removed too, because their description has the calibration of the lens of one phone. The map
for HDR displays stays, in HEIC and in JPEG. Picture and sound do not change by a bit.

This is a best effort, and not a proof. It does not look at the picture: faces, house numbers and a screen with a map stay
visible. The name of the file stays, and can have a date or a name of a person. A colour profile stays, and can name your
display if you made it yourself. The system records when the new file was written.

## JPEG XL files

A JPEG XL file that consists only of a codestream has no place for metadata. ExifModern refuses to write to
it with a minor error. With `-m` it puts the image into a container, which the warning reports:

```console
$ exifmodern -XMP-dc:Title="Example title" -o new.jxl image.jxl
Error: [minor] Will wrap JXL codestream in ISO BMFF container for writing - image.jxl
    0 image files updated
    1 files weren't updated due to errors
$ exifmodern -m -XMP-dc:Title="Example title" -o new.jxl image.jxl
Warning: Wrapped JXL codestream in ISO BMFF container - image.jxl
    1 image files created
```

A file that was made from a JPEG image can contain data to restore that image. They are changed along with
the metadata. [`cli.md`](cli.md#api-options) describes how to delete them.
