# Data files in the package

This document lists the data that ExifModern is installed with, and shows how to check an installation. After
reading it, you know which files a package or a container image must contain.

ExifModern needs no other files, no Perl, no ExifTool and no network. The data for metadata is in the folder
`exifmodern/data` of the installed package. A file is only opened when a command needs it.

| File                              | Content                                                                                                                               | Size     |
| --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- | -------- |
| `tag_tables/*.tables` (241 files) | ExifTool's tag tables: names, formats and conversions of all tags. The files whose names begin with `Write` are only used for writing | 10.1 MB  |
| `tag_tables/expressions.programs` | the Perl expressions of the tag tables, compiled for the virtual machine                                                              | 6.8 MB   |
| `generated-index/tag_lookup.json` | which tables contain a tag that can be written                                                                                        | 1.3 MB   |
| `generated-index/lists.json`      | names of tags, groups and file types for `-list`, `-listw`, `-listf`, `-listg` and similar options                                    | 1.3 MB   |
| `generated-index/tags.json`       | the tables for `-listx`                                                                                                               | 7.5 MB   |
| `generated-index/manifest.json`   | the list of the indexes in this folder                                                                                                | 42 bytes |
| `html_dump.json`                  | the parts that all pages of `-htmlDump` have in common                                                                                | 7 kB     |
| `geolocation/Geolocation.dat`     | 119,399 cities, from GeoNames                                                                                                         | 3.4 MB   |
| `geolocation/AltNames.dat`        | 315,951 other names of these cities                                                                                                   | 4.2 MB   |
| `geolocation/Exact.dat`           | their exact populations and coordinates                                                                                               | 1.4 MB   |
| `geolocation/GeoLang/*.pm`        | the names of cities, regions and countries in 18 languages                                                                            | 6.7 MB   |

Each JSON file in `generated-index` has a file with the extension `.pickle` beside it. It has the same content
and loads faster. If it is missing, or more than 30 seconds older than the JSON file, the JSON file is read.
The output is the same.

## Checking an installation

`exifmodern package-data` compares the files of the package with the record of the installer, and names each one that is
missing or has another size. It then ends with status 1. It also prints seven important files with their paths and sizes:

```console
$ exifmodern package-data --format text
ExifModern package data resources:
  generated_index_lists: exists=True size=1278506 path=.../exifmodern/data/generated-index/lists.json
  generated_index_manifest: exists=True size=42 path=.../exifmodern/data/generated-index/manifest.json
  generated_index_tag_lookup: exists=True size=1264800 path=.../exifmodern/data/generated-index/tag_lookup.json
  generated_index_tags: exists=True size=7493180 path=.../exifmodern/data/generated-index/tags.json
  geolocation_database: exists=True size=3388628 path=.../exifmodern/data/geolocation/Geolocation.dat
  tag_programs: exists=True size=6760693 path=.../exifmodern/data/tag_tables/expressions.programs
  tag_tables: exists=True size=111533 path=.../exifmodern/data/tag_tables/Exif.tables
638 files of the installation checked
0 files missing or damaged
```

With `uv run` in a checkout, the program runs from its source. There is no record then, and the last two lines are
missing. Use `git status` instead. The default format is JSON: an object with `checked_files`, a number,
`damaged_files`, a list of names, and `resources`, a list whose items have the fields `name`, `path`, `exists` and
`size_bytes`.

## The geolocation database

ExifModern builds its database from the files of [geonames.org](https://www.geonames.org), which have a
Creative Commons Attribution license. It has the cities with a population of 2,000 or more, and the seats of
administrative divisions of the first two levels whatever their population. Nothing is downloaded when the
program runs. Compared with the database that ExifTool comes with, it also has:

- other names, so `-api geolocation=München` finds Munich
- names in 18 languages, which `-lang` selects for `-api Geolocation`, `-listgeo` and `Geolocate`
- exact populations and coordinates. ExifTool rounds a population of 1,505,005 to 1,500,000

The format is that of ExifTool, so `exiftool -api GeoDir=FOLDER` can use it. ExifTool does not know `Exact.dat`.

The API option `GeoDir` names the folder of another database, such as the larger one on the website of
ExifTool:

```sh
exifmodern -api GeoDir=/data/geolocation -api Geolocation photo.jpg
exifmodern listgeo --geolocation-package /data/geolocation
```
