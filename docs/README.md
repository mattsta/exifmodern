# User documentation

These documents describe how to use ExifModern on the command line and from Python. They need no knowledge
of the source code. A public release contains them in its folder `docs`.

| Document                                       | Contents                                                                                                           |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| [`cli.md`](cli.md)                             | all commands and options, output formats, messages, exit status, and the differences from ExifTool                 |
| [`python-native-api.md`](python-native-api.md) | all functions, classes and result fields of the Python API                                                         |
| [`write-workflows.md`](write-workflows.md)     | setting, deleting and copying tags in each interface, removing private data, and what happens to the original file |
| [`configuration.md`](configuration.md)         | own tags, shortcuts, types of files, lenses and places, with the configuration files of ExifTool                   |
| [`package-data.md`](package-data.md)           | the data files in the package, and how to check an installation                                                    |
| [`performance.md`](performance.md)             | measured times, compared with ExifTool                                                                             |
| [`release-model.md`](release-model.md)         | what a public release contains, and how to install and test it                                                     |

Start with [`cli.md`](cli.md) for the command line, or with [`python-native-api.md`](python-native-api.md) for
Python. The `README.md` of the project has the installation and short examples.

## Testing an installation

These commands need no files besides the installed package and one image:

```console
$ exifmodern -ver -v
ExifModern version 0.3.1, as ExifTool 13.72
Python version 3.15.2
Platform: darwin

$ exifmodern -s3 -FileType photo.jpg
JPEG

$ exifmodern tag-lookup --tag Make
{
  "diagnostics": [],
  "operation": "tag-lookup",
...
```

If a file of the package is missing or damaged, `exifmodern package-data --format text` names it.

The same from Python:

```python
import exifmodern

print(exifmodern.__version__)
print(exifmodern.open_file("photo.jpg").value("FileType"))
```

```text
0.3.1
JPEG
```
