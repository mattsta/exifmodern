# Configuration files

A configuration file of ExifTool defines tags, shortcuts, types of files and options of its user. ExifModern reads the same
files, so a file that works with ExifTool usually works here without a change.

## Loading a file

`-config FILE` must be the first argument. Several of them can follow each other, and later files add to those before.

| Argument       | Effect                                                     |
| -------------- | ---------------------------------------------------------- |
| `-config FILE` | load a file                                                |
| `-config -`    | read it from standard input                                |
| `-config ""`   | load nothing, also not the default file                    |
| none           | load `.ExifTool_config` in the home directory if it exists |

The variable `EXIFTOOL_HOME` names another directory for the default file. ExifTool also looks for it in the directory of its
own program, and ExifModern does not.

## An example

This is `own.config`. It adds two tags of XMP in a namespace of its own, and one that is calculated:

```perl
%Image::ExifTool::UserDefined = (
    "Image::ExifTool::XMP::Main" => {
        archive => {
            SubDirectory => { TagTable => "Image::ExifTool::UserDefined::archive" },
        },
    },
    "Image::ExifTool::Composite" => {
        Megabytes => {
            Require => "FileSize",
            ValueConv => '$val / 1000000',
            PrintConv => q{sprintf("%.3f MB", $val)},
        },
    },
);
%Image::ExifTool::UserDefined::archive = (
    GROUPS => { 0 => "XMP", 1 => "XMP-archive", 2 => "Image" },
    NAMESPACE => { archive => "http://ns.example.com/archive/1.0/" },
    WRITABLE => "string",
    Box => { Writable => "integer" },
    Keywords => { List => "Bag" },
);
1;
```

```console
$ exifmodern -config own.config -XMP-archive:Box=12 -XMP-archive:Keywords=harbour photo.jpg
    1 image files updated
$ exifmodern -config own.config -G1 -s -XMP-archive:all photo.jpg
[XMP-archive]   Box                             : 12
[XMP-archive]   Keywords                        : harbour
```

Without the file, the new tags can be read but not written: XMP has their names, and ExifTool shows unknown ones too.

## What a file can define

| Variable                                     | Contents                                                         |
| -------------------------------------------- | ---------------------------------------------------------------- |
| `%Image::ExifTool::UserDefined`              | tags for the tables of ExifTool, also `Composite` ones           |
| `%Image::ExifTool::UserDefined::NAME`        | a table of its own, such as a namespace of XMP or a group of MIE |
| `%Image::ExifTool::UserDefined::Shortcuts`   | names that stand for several tags                                |
| `%Image::ExifTool::UserDefined::FileTypes`   | types of files                                                   |
| `%Image::ExifTool::UserDefined::Options`     | options, as with `-api`                                          |
| `@Image::ExifTool::UserDefined::Arguments`   | arguments that come before those of each command                 |
| `@Image::ExifTool::UserDefined::Lenses`      | lenses that `LensID` prefers if several have the same number     |
| `@Image::ExifTool::UserDefined::Geolocation` | places for `-api geolocation` and `-geosync`                     |
| `%Image::ExifTool::Geolocation::geoLang`     | names of places in other languages, by the language              |
| `$Image::ExifTool::MODULE::TABLE{PROPERTY}`  | a changed property of a table, such as `PREFERRED`               |

`config_files/example.config` in the distribution of ExifTool explains each of them.

## What is refused

These files are Perl programs, and ExifModern does not run programs. It reads the definitions as data. The code inside of
them, such as `ValueConv` and subroutines, runs in a virtual machine that cannot open files, start programs or reach the
network. So a configuration file from somebody else can define wrong tags, but it cannot harm the computer.

A file that does more than to define things is refused as a whole, with the line:

- A file for `-config` ends the command with status 1.
- The default file in the home directory only gives a message, and the command goes on without it.

A `BEGIN` block may fill variables of the file, for example with a loop. It is refused if it tries anything else.

Code that opens files does not run either. Its tag is missing, and a warning says why. Of the 21 example files of ExifTool, all can be
loaded, and only `picasa_faces.config` has such code: it reads the names of persons from files of Picasa.

## In Python

```python
import exifmodern
from pathlib import Path

exifmodern.load_configuration(Path("own.config"))
exifmodern.set_tags("photo.jpg", {"XMP-archive:Box": "7"})
record = exifmodern.read_file("photo.jpg", tags=["XMP-archive:Box"])
print(record["Box"])
```

```text
7
```

`load_configuration()` takes paths, and also the text of a configuration. It holds for the whole program, until it is called
again. Without an argument it removes all definitions of the user. A program that uses the Python functions does not load the
default file, so that its results do not depend on the home directory.

The function returns a `Configuration` with the `options` and `arguments` of the files. The Python functions do not apply
these. It raises a `ValueError` with the line for a file that is refused, and an `OSError` for one that cannot be read.
