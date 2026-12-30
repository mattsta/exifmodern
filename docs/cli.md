# Command line

This document describes the program `exifmodern`: which arguments it takes, what it prints, how it ends,
and where it differs from `exiftool`. After reading it, you can use every command and option, and a
program can evaluate the output and the exit status.

The examples use the file `GPS.jpg` from ExifTool's test images under the name `photo.jpg`.

## Forms of a command

```text
exifmodern [OPTIONS] FILE ...     the arguments of exiftool
exifmodern COMMAND ...            one of the commands below
exifmodern                        a short help text, as with --help
```

| Command                         | Purpose                                                                      | Output       |
| ------------------------------- | ---------------------------------------------------------------------------- | ------------ |
| [`read`](#read)                 | the same as `exifmodern` without a command, with some long names for options | as chosen    |
| [`inspect`](#inspect)           | the tags of files, and the parts of JPEG and RIFF files                      | JSON         |
| [`write`](#write)               | set and delete tags                                                          | JSON         |
| [`privacy`](#privacy)           | remove what files tell about their owner, and check the result               | text or JSON |
| [`capabilities`](#capabilities) | which features work                                                          | JSON or text |
| [`tag-lookup`](#tag-lookup)     | the tag tables that contain a tag                                            | JSON         |
| [`listgeo`](#listgeo)           | the cities of the geolocation database                                       | CSV or JSON  |
| [`package-data`](#package-data) | the paths and sizes of the installed data files                              | JSON or text |
| [`server`](#server)             | a process that answers requests from other programs                          | JSON lines   |

A command is only recognized as the first argument. To read a file that is called `write`, name it
`./write`.

## Options of ExifTool

`exifmodern` accepts the options of `exiftool` 13.72 with the same spellings, including the long names and
the rules about capital letters. The tables list them by their short names. ExifTool's own
[documentation](https://exiftool.org/exiftool_pod.html) describes each in detail. The
[last section](#differences-from-exiftool) lists what differs.

### Selecting tags

| Option            | Meaning                                                                                    |
| ----------------- | ------------------------------------------------------------------------------------------ |
| `-TAG`            | show this tag. `*` and `?` are wildcards, and `-GROUP:TAG` or `-GROUP:all` select by group |
| `-TAG#`           | show the value of this tag without its conversion to text                                  |
| `--TAG`, `-x TAG` | show all other tags                                                                        |
| `-a`              | show tags that occur more than once each time, not only the preferred one                  |
| `-e`              | leave out Composite tags, which are calculated from others                                 |
| `-u`, `-U`        | show unknown tags, or unknown tags in binary blocks as well                                |
| `-ee[NUM]`        | read documents and timed metadata inside a file                                            |
| `-listItem INDEX` | show one item of each list                                                                 |
| `-f`              | show a requested tag that the file lacks, with the value `-`                               |

```console
$ exifmodern -a -G1 -s -XResolution photo.jpg
[IFD0]          XResolution                     : 300
[IFD1]          XResolution                     : 72

$ exifmodern -Orientation -Orientation# photo.jpg
Orientation                     : Horizontal (normal)
Orientation                     : 1
```

### Output formats

The last column has the name of the format for `exifmodern read --format` and for the Python class
`OutputRenderRequest`.

| Option      | Output                                                                | `format`             |
| ----------- | --------------------------------------------------------------------- | -------------------- |
| none        | a line with the description and the value of each tag                 | `text`               |
| `-j`        | JSON: a list with an object for each file                             | `json`               |
| `-X`        | RDF/XML, always with groups                                           | `xml`                |
| `-csv`      | a table with a column for each tag, for all files together            | `csv`                |
| `-t`        | description and value, with a tab between them                        | `tab`                |
| `-T`        | the values of a file in one line, with tabs between them              |                      |
| `-h`        | an HTML table                                                         | `html`               |
| `-php`      | a PHP array                                                           | `php`                |
| `-args`     | each tag as an argument that writes it                                |                      |
| `-htmlDump` | an HTML page that shows all bytes of the file with their meaning      | `html_dump`          |
| `-plot`     | an SVG image of the values                                            | `plot` (Python only) |
| `-b`        | the values alone, without conversion. Binary data is written as it is |                      |
| `-v[NUM]`   | how the file is structured, in more detail for each level up to 5     |                      |

```console
$ exifmodern -j -Make -FNumber -ExifVersion photo.jpg
[{
  "SourceFile": "photo.jpg",
  "Make": "FUJIFILM",
  "FNumber": 0.64,
  "ExifVersion": "0200"
}]

$ exifmodern -csv -Make photo.jpg second.jpg
SourceFile,Make
photo.jpg,FUJIFILM
second.jpg,Canon
    2 image files read
```

These options change how names and values are shown:

| Option                     | Meaning                                                                                      |
| -------------------------- | -------------------------------------------------------------------------------------------- |
| `-s`, `-S`                 | names instead of descriptions; `-S` does not align them in columns. `-s3` prints values only |
| `-l`                       | description and value on separate lines                                                      |
| `-G[NUM...]`, `-g[NUM...]` | the group of each tag on its line, or as a heading. The number is a group family             |
| `-n`                       | values without conversion to text                                                            |
| `-d FORMAT`                | the format of dates, for example `%Y-%m-%d`                                                  |
| `-c FORMAT`                | the format of GPS coordinates, for example `"%.4f"`                                          |
| `-sep TEXT`                | what stands between the items of a list                                                      |
| `-struct`                  | XMP structures as objects instead of separate tags                                           |
| `-D`, `-H`                 | the ID of each tag in decimal or hexadecimal digits                                          |
| `-sort`                    | sort by name                                                                                 |
| `-lang CODE`               | descriptions and values in another language. Without a code, the languages are listed        |
| `-charset [[TYPE=]NAME]`   | the character set of the output or of a kind of metadata. Without a name, they are listed    |
| `-L`                       | the character set Latin 1                                                                    |
| `-E`, `-ex`, `-ec`         | escape values for HTML, XML or C                                                             |
| `-csvDelim TEXT`           | what stands between the values of `-csv`                                                     |

`-G` and `-g` without a number use family 0, the general location such as `EXIF`. Family 1 is the exact
location such as `IFD0`, and family 2 is a category such as `Camera`. `-listg1` lists the groups of family 1.

### Selecting files

| Option                   | Meaning                                                                                               |
| ------------------------ | ----------------------------------------------------------------------------------------------------- |
| `-r`                     | also read the folders below a folder, except those whose names start with a dot. `-r.` includes them  |
| `-ext EXT`, `--ext EXT`  | only files with this extension, or without it. `-ext+` adds an extension to the usual ones            |
| `-i NAME`                | leave out folders with this name. `-i HIDDEN` leaves out files whose names start with a dot           |
| `-if[NUM] EXPRESSION`    | only files that meet a condition. With a number, the condition only sees what `-fast[NUM]` would read |
| `-fileOrder[NUM] [-]TAG` | sort the files by a tag. The minus sign reverses the order                                            |
| `-srcfile FORMAT`        | read a different file, whose name is made from that of the source                                     |
| `-fileNUM FILE`          | make the tags of another file available in the group `FileNUM`                                        |
| `-list_dir`              | show the tags of a folder itself, not of the files in it                                              |
| `-@ FILE`                | read arguments from a file, one on each line                                                          |
| `--`                     | all arguments after this one are file names                                                           |

```console
$ exifmodern -if '$model =~ /canon/i' -p '$filename ${createdate;DateFmt("%Y")}' photos
Canon.jpg 2003
    1 directories scanned
    2 files failed condition
    1 image files read
```

A condition and the expressions in a format are Perl code. ExifModern runs them in its Perl virtual
machine. The summary goes to standard error here, so it does not mix with the lines of `-p`.

### Writing the output to files

| Option      | Meaning                                                                                                               |
| ----------- | --------------------------------------------------------------------------------------------------------------------- |
| `-p FORMAT` | print lines with the values of tags. `FORMAT` is text such as `'$filename $make'`, or a file. `-p-` adds no line feed |
| `-w EXT`    | write the output for `photo.jpg` to `photo.EXT`. `EXT` can also be a format such as `out/%f.txt`                      |
| `-W FORMAT` | write each tag to its own file. `%t` stands for the name of the tag and `%s` for a suitable extension                 |
| `-Wext EXT` | with `-W`, only write files with this extension                                                                       |

A file that exists is not changed: this is an error for the source file. An exclamation mark after the
option replaces the file, and a plus sign appends to it.

```console
$ exifmodern -w txt -s -Make photo.jpg
    1 output files created
$ exifmodern -w txt -s -Make photo.jpg
Output file photo.txt already exists for photo.jpg
    1 files could not be read
    0 output files created
```

### Lists

| Option                        | Prints                                                                                                                             |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------- |
| `-list`, `-listw`             | all tags, or those that can be written. `-listw -EXIF:all` prints those of one group                                               |
| `-listx`                      | the tag tables with descriptions and values, as XML. `-lang CODE` selects one language. Texts without a translation are in English |
| `-listf`, `-listr`, `-listwf` | the file extensions that are supported, recognized or writable                                                                     |
| `-listg[NUM]`, `-listd`       | the groups of a family, or those that can be deleted                                                                               |
| `-listgeo`                    | the cities of the geolocation database                                                                                             |
| `-api`, `-lang`, `-charset`   | without a value: the API options, the languages, the character sets                                                                |

### Writing metadata

| Option                                  | Meaning                                                                        |
| --------------------------------------- | ------------------------------------------------------------------------------ |
| `-TAG=VALUE`                            | set a tag. `-TAG=` deletes it, and `-TAG^=` sets an empty value                |
| `-TAG+=VALUE`, `-TAG-=VALUE`            | add an item to a list or remove it; shift a date or a number                   |
| `"-TAG<=FILE"`                          | set a tag to the content of a file                                             |
| `"-TAG<SOURCE"`                         | copy the value of another tag of the same file                                 |
| `-tagsFromFile FILE`                    | copy the tags that follow from this file, or all tags if none follow           |
| `-csv=FILE`, `-j=FILE`                  | set tags from a table or from JSON, which has the values for each `SourceFile` |
| `-geotag FILE`                          | set the GPS tags from a track log                                              |
| `-globalTimeShift SHIFT`                | shift all dates that are read, also those that `-tagsFromFile` copies          |
| `-o FILE`                               | write a new file. `FILE` can be a folder or a format such as `%d%f_new.%e`     |
| `-o- FILE`                              | as `-o`, but without a new file if nothing changes                             |
| `-overwrite_original`                   | keep no copy `FILE_original`                                                   |
| `-overwrite_original_in_place`          | as before, but replace the content, so that attributes and links remain        |
| `-P`                                    | keep the modification date of the file                                         |
| `-wm MODE`                              | what may be written: `w` existing tags, `c` new tags, `g` new groups           |
| `-restore_original`, `-delete_original` | use or delete the copies. `-delete_original!` does not ask first               |
| `-use MWG`                              | follow the rules of the Metadata Working Group for tags of the group `MWG`     |

[`write-workflows.md`](write-workflows.md) explains these with examples.

### Other options

| Option                                   | Meaning                                                                                                                                                                               |
| ---------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-api NAME[=VALUE]`                      | set an [API option](#api-options)                                                                                                                                                     |
| `-fast[NUM]`                             | read less of a file. `-fast2` does not read maker notes, and `-fast3` only identifies the file                                                                                        |
| `-m`                                     | ignore minor errors and warnings                                                                                                                                                      |
| `-q`                                     | print no summary. `-q -q` prints no warnings either; errors are always printed                                                                                                        |
| `-progress[NUM][:TITLE]`                 | print a counter for each file                                                                                                                                                         |
| `-validate`                              | check the structure of a file, and show what is wrong as tags                                                                                                                         |
| `-diff FILE`                             | print the differences between the metadata of two files                                                                                                                               |
| `-scanForXMP`                            | search all of a file for XMP                                                                                                                                                          |
| `-F[OFFSET]`                             | correct the offsets in maker notes                                                                                                                                                    |
| `-z`                                     | write compressed data where the format allows it, for example with Brotli in JPEG XL files; read `.gz` and `.bz2` files                                                               |
| `-password TEXT`                         | the password of a protected file                                                                                                                                                      |
| `-userParam NAME=VALUE`                  | define a value for conditions and formats                                                                                                                                             |
| `-require VERSION`                       | end with an error if the followed version of ExifTool is older                                                                                                                        |
| `-ver`                                   | print the version                                                                                                                                                                     |
| `-echo[NUM] TEXT`                        | print a text before (1, 2) or after (3, 4) the command, to standard output or standard error                                                                                          |
| `-efile[NUM] FILE`                       | save the names of files with errors. `NUM` is the sum of the kinds to save: 1 for errors, 2 for unchanged files, 4 for those that failed `-if`, 8 for updated and 16 for created ones |
| `-k`                                     | wait for the return key at the end                                                                                                                                                    |
| `-execute`, `-common_args`, `-stay_open` | see [several commands](#several-commands)                                                                                                                                             |
| `-config FILE`                           | load own tags and options, see [`configuration.md`](configuration.md). Only as the first argument                                                                                     |
| `-use MODULE`                            | see [differences](#differences-from-exiftool)                                                                                                                                         |

## Several commands

`-execute` ends a command and starts the next one. The arguments after `-common_args` are added to each
of them:

```console
$ exifmodern -Make photo.jpg -execute -Model second.jpg -common_args -s3
FUJIFILM
Canon EOS DIGITAL REBEL
```

With `-stay_open True -@ FILE`, the program keeps reading arguments from a file that grows, or from
standard input if `FILE` is `-`. Another program writes one argument on each line and ends each command
with `-execute`. A number after `-execute` is repeated in the line that marks the end of the output:

```console
$ cat args.txt
-Make
photo.jpg
-execute7
-stay_open
False
$ exifmodern -stay_open True -@ args.txt
Make                            : FUJIFILM
{ready7}
```

## API options

`-api NAME=VALUE` sets an option of ExifTool's Perl interface. `-api NAME` sets it to 1, and `-api NAME=`
resets it. `exifmodern -api` lists all of them. An unknown name is ignored without a message, as in ExifTool.

ExifTool added these options after 13.58:

| Option                  | Effect                                                                                                                                                                                              |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-api StrictXMP=0`      | also edit XMP in unusual places of JPEG, PSD and TIFF files, such as a trailer. Without it, such XMP stays unchanged, and the warning `Not editing non-standard XMP at ...` names the place         |
| `-api StrictWrite`      | do not write a file if a part of its metadata is damaged. Without it, that part of a HEIC image or a movie stays as it is, with a warning that begins with `[error]`, and other metadata is written |
| `-api QuickTimeUndLang` | mark text without a language in QuickTime files with the code for `und` instead of 0. Some versions of Apple Photos need it                                                                         |

Two tags have special uses. `NewUUID` is a new random UUID in each run, for copying to another tag. It is
only generated if it is requested:

```sh
exifmodern -tagsFromFile @ "-XMP-xmpMM:DocumentID<NewUUID" photo.jpg
```

`JPEGReconstructionData` exists in JPEG XL files that were made from a JPEG image and can be converted
back to it. When ExifModern edits such a file, it changes these data as well, so that the restored JPEG
image has the new metadata. This command removes them instead, after which the JPEG image can no longer be
restored:

```sh
exifmodern -JPEGReconstructionData= restorable.jxl
```

### Geolocation

With `-api Geolocation`, reading adds the tags of the city that is closest to the GPS position in a file:

```console
$ exifmodern -s -api Geolocation -GeolocationCity -GeolocationDistance photo.jpg
GeolocationCity                 : Prudhoe
GeolocationDistance             : 5.07 km
```

The value of the option is the place to use if the file has none, or the tags to take it from. Without a
file, the option searches for the place:

| Command                                                          | Purpose                               |
| ---------------------------------------------------------------- | ------------------------------------- |
| `exifmodern -api geolocation=48.1375,11.5755`                    | the city at a position                |
| `exifmodern -a -api geolocation=48.1375,11.5755,num=3`           | the three closest cities              |
| `exifmodern -api geolocation=Paris,France`                       | a city by name                        |
| `exifmodern -api geolocation='$XMP:City,$XMP:Country' photo.jpg` | the city that the tags of a file name |

If several cities have the name, a warning says so and nothing is shown. A region or country narrows the
search. The options `GeolocMinPop`, `GeolocMaxDist`, `GeolocFeature`, `GeolocAltNames` and `GeoDir` work as
[ExifTool describes them](https://exiftool.org/geolocation.html). With `-lang de`, the names are in German if there is a translation.

## read

`exifmodern read` takes the same arguments as `exifmodern`, and these longer names:

| Option                  | Same as                                                                                      |
| ----------------------- | -------------------------------------------------------------------------------------------- |
| `--format FORMAT`       | the option for the format: `text`, `json`, `xml`, `csv`, `tab`, `html`, `php` or `html_dump` |
| `--tag TAG`, `-tag TAG` | `-TAG`. It can be repeated                                                                   |
| `--group-names`         | `-G`                                                                                         |
| `--allow-duplicates`    | `-a`                                                                                         |
| `--short-names`         | `-s`                                                                                         |
| `--very-short`          | `-S`                                                                                         |
| `--recursive`           | `-r`                                                                                         |
| `--csv-delim TEXT`      | `-csvDelim TEXT`                                                                             |
| `--xml-table-metadata`  | `-t`, which adds the tag table of each tag to the XML of `-X`                                |

```console
$ exifmodern read --format json --tag Make --group-names photo.jpg
[{
  "SourceFile": "photo.jpg",
  "EXIF:Make": "FUJIFILM"
}]
```

## inspect

`exifmodern inspect FILE ...` prints an object with a record for each file. A record has the `file_type`,
all tags in `values` with their groups of family 1, and the `structure`. The structure has the segments
and the EXIF directories of a JPEG file, or the chunks of a RIFF file (WAV, AVI, WebP). It is empty for
other files. Use `-v3` or `-htmlDump` to see how those are structured.

```console
$ exifmodern inspect sound.wav
{
  "diagnostics": [],
  "operation": "inspect",
  "paths": [
    "sound.wav"
  ],
  "records": [
    {
      "file_type": "WAV",
      "path": "sound.wav",
      "structure": {
        "chunks": [
          {
            "action": "preserve_unknown",
            "chunk_id": "fmt ",
...
```

The command has no options.

## write

`exifmodern write` sets and deletes tags with the same rules as ExifTool, and prints the result as JSON.

| Option                                                        | Meaning                                                                                                                                                                     |
| ------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--set TAG=VALUE`                                             | set a tag. It can be repeated, and several values for a list tag are added up. An empty value is kept as such                                                               |
| `--set TAG+=VALUE`, `--set TAG-=VALUE`                        | add an item to a list or remove it; shift a date or a number                                                                                                                |
| `--delete TAG`                                                | delete a tag, or a group with `GROUP:all`. It can be repeated                                                                                                               |
| `-o FILE`, `-out`, `--output-file`                            | write a new file instead of changing the source                                                                                                                             |
| `--overwrite-original`                                        | keep no copy of the original                                                                                                                                                |
| `--overwrite-original-in-place`                               | replace the content of the file, which keeps its attributes and links                                                                                                       |
| `-P`, `-preserve`, `--preserve`, `--preserve-file-times`      | keep the modification date of the file                                                                                                                                      |
| `-sep TEXT`, `-separator TEXT`                                | split the values of list tags at this text                                                                                                                                  |
| `--tag-lookup-package PATH`, `--tag-lookup-package-path PATH` | add diagnostics that tell in which tag tables the tags occur. `PATH` is the file `manifest.json` that `exifmodern package-data` shows. This does not change what is written |

All deletions are made first, whatever the order of the arguments.

```console
$ exifmodern write --delete GPS:all --set Artist="Jane Example" -o public.jpg photo.jpg
{
  "changed_paths": [
    "public.jpg"
  ],
  "diagnostics": [],
  "status": "ok"
}
```

Diagnostics are also printed to standard error, for example `error: 'public.jpg' already exists - photo.jpg`.

## privacy

`exifmodern privacy` removes positions, serial numbers, times, names, texts and everything unknown from files, and checks the
result before it gets its name. [`write-workflows.md`](write-workflows.md#removing-private-data) describes what stays, what is
checked, and which files are refused.

| Option                     | Meaning                                                                                                     |
| -------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `-o PATH`, `--output PATH` | write a clean copy: a file, a folder that exists or ends with a slash, or a format such as `%d%f_public.%e` |
| `--in-place`               | replace the file, and keep no copy of the original                                                          |
| `--check`                  | only list what is private                                                                                   |
| `--keep TAG`               | let this tag stay, such as `Copyright`. It can be repeated                                                  |
| `--strict`                 | also remove the camera, the lens and the exposure                                                           |
| `--format FORMAT`          | `text` (default) or `json`. JSON has the private values, so do not publish it                               |

One of the first three options is needed. The exit status is 0 if all files are clean, and 1 if a file was refused, or if
`--check` found something.

```console
$ exifmodern privacy --check photo.jpg
photo.jpg: 8 person, 8 position, 5 other metadata, 4 text, 4 time, 1 preview
  text           IFD0:ImageDescription = Communications
...
  position       GPS:GPSLatitude = 54 deg 59' 22.80"
...
```

## capabilities

`exifmodern capabilities` prints a list of features, each with a `status` of `ok` or `not_yet_implemented`.

| Option                                                        | Meaning                                                                                 |
| ------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `--format json`, `--format text`                              | the output format. The default is JSON                                                  |
| `--tag TAG`, `--tag-name TAG`                                 | add the tag tables of this tag, which can have wildcards. It can be repeated            |
| `--writable-tag TAG`, `--writable-tag-name TAG`               | add how the tag would be selected for writing, as with `tag-lookup`. It can be repeated |
| `--tag-lookup-package PATH`, `--tag-lookup-package-path PATH` | use another index of tags than that of the package                                      |
| `--include-experimental`                                      | recorded in the JSON output. At present there are no experimental features to add       |

## tag-lookup

`exifmodern tag-lookup` searches ExifTool's index of tag names. The index has the tag tables for each tag
that can be written, and only the names of all other tags.

| Option                                                        | Meaning                                                                             |
| ------------------------------------------------------------- | ----------------------------------------------------------------------------------- |
| `--tag TAG`, `--tag-name TAG`                                 | print the tables that contain the tag, which can have wildcards. It can be repeated |
| `--writable-tag TAG`, `--writable-tag-name TAG`               | print whether the name selects one table for writing. It can be repeated            |
| `--tag-lookup-package PATH`, `--tag-lookup-package-path PATH` | use another index than that of the package                                          |

The `status` of a result for `--tag` is one of these:

| Status                          | Meaning                                                                  |
| ------------------------------- | ------------------------------------------------------------------------ |
| `resolved`, `wildcard_resolved` | at least one table has a writable tag of this name                       |
| `exists_only`                   | the tag exists, but cannot be written, for example `FileType`            |
| `not_found`                     | the index has no tag of this name. It lacks shortcuts such as `AllDates` |
| `wildcard_not_found`            | no tag that can be written matches. Other tags are not searched          |

The `outcome` for `--writable-tag` is `resolved` if one table remains, as for `XMP-dc:Title`. It is `ambiguous`
if several have the tag, as for `Title`, `blocked` if the tag cannot be written or the index does not know the group, and
`not_found`
otherwise. The index only knows groups such as `EXIF`, and not `IFD0` or `ExifIFD`, although `write` accepts these. An
ambiguous name can be written as well: ExifTool then prefers a group.

## listgeo

`exifmodern listgeo` prints the same table as `exifmodern -listgeo`.

| Option                                                          | Meaning                                                                                      |
| --------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| `--json`                                                        | print a JSON object. `rows` has an object for each city                                      |
| `-sort`                                                         | sort by the name of the city                                                                 |
| `-api NAME=VALUE`                                               | `GeolocMinPop`, `GeolocFeature`, `GeolocAltNames` or `GeoDir`. It can be repeated            |
| `-lang CODE`                                                    | names in a language, such as `de` or `zh-cn`. A name without a translation stays as it is    |
| `--geolocation-package PATH`, `--geolocation-package-path PATH` | another `Geolocation.dat`, or the folder with it. Populations and positions are rounded then |

```console
$ exifmodern listgeo -sort -api GeolocMinPop=5000000 -api GeolocFeature=PPLC -api GeolocAltNames=0
Geolocation database:
City,Region,Subregion,CountryCode,Country,TimeZone,FeatureCode,Population,Latitude,Longitude
Baghdad,Baghdad,Al Rusafa,IQ,Iraq,Asia/Baghdad,PPLC,7216000,33.3406,44.4009
Bangkok,Bangkok,,TH,Thailand,Asia/Bangkok,PPLC,5104476,13.7540,100.5014
...
```

## package-data

`exifmodern package-data` checks all files of an installation, and ends with status 1 if one is missing or damaged. It also
prints the name, path and size of the main data files.
`--format text` prints lines instead of JSON. [`package-data.md`](package-data.md) describes the
files.

## server

`exifmodern server` runs commands for other programs on the same computer, so that Python starts only once.
`exifc` is a client for it, which `tools/exifmodern_rust_client/README.md` describes.

| Option                     | Default     | Meaning                                                                                                                                                        |
| -------------------------- | ----------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--host HOST`              | `127.0.0.1` | the address to listen on                                                                                                                                       |
| `--port PORT`              | 0           | the port. 0 lets the system choose a free one                                                                                                                  |
| `--unix-socket PATH`       |             | listen on a Unix socket instead. A socket at this path is replaced, also one that another server uses. If another file is there, the server ends with an error |
| `--max-line-bytes N`       | 1048576     | the longest request                                                                                                                                            |
| `--max-arg-count N`        | 512         | the most arguments of a request                                                                                                                                |
| `--max-arg-bytes N`        | 65536       | the most bytes in all arguments together                                                                                                                       |
| `--max-response-bytes N`   | 8388608     | the most bytes of output. A longer output is replaced by an error                                                                                              |
| `--read-timeout-seconds N` | 30.0        | a connection without a request is closed after this time                                                                                                       |

It prints a line when it is ready, and then runs until it is stopped:

```console
$ exifmodern server --port 8765
{"protocol":"exifmodern-jsonl-v1","host":"127.0.0.1","port":8765}
```

Anyone who can connect can read and write all files that the user of the server can. The server has no
passwords and no encryption, so do not make it available to other computers with `--host`.

Two things differ from a command that runs on its own:

- Relative paths start at the working directory of the server, not of the client.
- A request has no standard input. The file name `-` stands for an empty file, and `-@ -` has no arguments. `-stay_open`
  is an error.

## Messages

Tags and lists go to standard output, and warnings and errors to standard error. The words are those of
ExifTool. A summary such as `1 image files updated` goes to standard output. With `-j`, `-X`, `-csv`, `-php`, `-h`, `-p`,
`-htmlDump` and `-api Plot`, it goes to standard error, and with `-b` and `-T` there is none. If a program reads the output of
`-t`, `-args` or `-s3` for several files, use `-q` to leave the summary out.

A problem that concerns the content of a file is also a tag, `Warning` or `Error`. It is printed among the
tags if all tags are shown. If you ask for some tags, it is printed to standard error with the name of the file, but only if
the file has none of them. Add `-Warning -Error` to see it in any case. Errors that have no tags at all look like this:

```console
$ exifmodern -Make photo.jpg missing.jpg
======== photo.jpg
Make                            : FUJIFILM
Error: File not found - missing.jpg
    1 image files read
    1 files could not be read
```

`[minor]` at the start of a warning or an error means that `-m` turns it off. A file that is refused
because of a minor error can be written with `-m`.

A tag that the file lacks is no error. Nothing is printed for it, and the exit status is 0. This also means that a misspelled
option goes unnoticed, because it counts as the name of a tag. As in ExifTool, some wrong arguments only print a message, and
the status is still 0: an unknown character set, or a missing file after `-csv=`, `-j=` or `-geotag`.

## Exit status

| Status | With options of ExifTool                                                                | With a command                                                                               |
| ------ | --------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------- |
| 0      | success, also if only warnings were printed                                             | success                                                                                      |
| 1      | a file could not be read or written, or an argument is wrong                            | `write`: the status is `failed`; `privacy`: a file was refused, or `--check` found something |
| 2      | no file met the condition of `-if`; or the expression of `-api Filter` is not supported | an argument is wrong; `inspect` and `tag-lookup`: the status is not `ok`                     |

`inspect` and `tag-lookup` still print their JSON with status 2, so that the diagnostics can be read from
it. With several commands separated by `-execute`, the status is that of the last one that failed.

## Differences from ExifTool

| Subject                                                   | ExifModern                                                                                                                                                                                                                   |
| --------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `-ver`                                                    | prints the version of ExifModern, 0.3.1. `-ver -v` also prints the version of ExifTool. `-require` compares with the latter                                                                                                  |
| `-config FILE`                                            | reads definitions, and does not run a program. A file that does more is refused with status 1 and the line, see [`configuration.md`](configuration.md#what-is-refused)                                                       |
| `-use MODULE`                                             | ends with status 1 and `Error using module MODULE`, except for `MWG`                                                                                                                                                         |
| expressions in `-if`, `-p`, `-api Filter` and copied tags | run in a virtual machine that cannot open files or start programs. An expression that uses an unsupported part of Perl prints a warning. In `-if`, the file then does not meet the condition, and only `-v` shows the reason |
| `-api Filter`                                             | an expression that cannot be compiled leaves the values as they are, prints a message, and ends with status 2. ExifTool ignores it silently                                                                                  |
| output for several files                                  | is printed after the last file was read. ExifTool prints it file by file                                                                                                                                                     |
| `-X`, `-listx`                                            | name ExifModern as the program that made the output                                                                                                                                                                          |
| tags that ExifTool lacks                                  | are printed as well, and are in the lists, such as `AVCProfile` and `LuxLevel`. The `README.md` names their kinds                                                                                                            |
| `-api Geolocation`, `-listgeo`                            | use a newer database with more names, and with exact populations and positions. See [`package-data.md`](package-data.md#the-geolocation-database)                                                                            |

XMP that ExifModern writes has `Image::ExifTool 13.72` as its toolkit, so that the files are the same as
those of ExifTool.

[`configuration.md`](configuration.md) describes how to define new tags.
