# Changelog

The versions follow [Semantic Versioning](https://semver.org/). Before 1.0, a minor version can change the API.

## Unreleased

## 0.3.1 - 2026-12-30

ExifModern follows ExifTool 13.72.

### Added

- 277 new tags of ExifTool 13.72, most of them of the Nikon Z6III: temperatures and speeds of the memory card while recording, the last
  errors of the camera, settings of its menus, and what its N-RAW and ProRes movies contain. `LogVideoInfo` of Samsung movies.
- Package metadata of Linux distributions in ELF and PE files, such as `PackageName` and `PackageVersion`.
- `AudioSampleRate`, `AudioChannels` and `AudioBitsPerSample` of movies with uncompressed sound in descriptions of version 2.
- `-api StrictWrite` refuses to write a file if a part of its metadata is damaged.

### Changed

- A HEIC image or movie that stays unchanged because its metadata is damaged is an error: "Nothing written due to metadata errors".
- Copying all tags of a file, or a wildcard in the name of a tag, never makes a link or sets another tag that can only be written.
- CSV and JSON files do not set `SymLink` and `HardLink`, nor `FileName#` and `Directory#`.
- Descriptions of unknown tags have a capital letter in each word, such as `Color Tag Index`.

### Fixed

- `FocusMode` of new Hasselblad cameras has the right value.
- `AndroidTimeZone` of Samsung movies and `XiaomiExifInfo` are read and written with the names that these movies use.
- `-m` writes photos of Samsung whose `OtherImageStart` points outside of the file.
- Binary property lists that contain themselves are read up to a million objects, with a warning.
- Members of JSON data with names such as `GROUPS` have the ID that ExifTool gives them.

## 0.3.0 - 2026-12-30

ExifModern follows ExifTool 13.71.

### Added

- Configuration files of ExifTool: `-config FILE`, and `.ExifTool_config` in the home directory. They define tags, shortcuts,
  types of files, lenses, places and options. `load_configuration()` is the same for Python. The files are read as data and never
  run as programs. A file that does more than to define things is refused, with its line.
- Reading of Rawzor files (RWZ) and of stand-alone settings of Capture One (COS).
- `exifmodern privacy` keeps the second picture of JPEG photos for HDR displays, without its metadata.
- `exifmodern privacy` writes copies of Photoshop files with layers. They have the picture that the layers make up.
- `exifmodern privacy` cleans encrypted movies, and those that consist of fragments, which no program could write before.
- `End()` and `EndDir()` in conditions of `-if`, which end the processing of files or of a directory after a file.
- `-v3` and `-v4` tell how a position was found on a GPS track, and list its points.
- `MetadataAssignment` with the operation `"set_from_file"`, which is `-TAG<=FILE`.
- New tags of ExifTool 13.71, such as `AreaOptimalDRange` of Fujifilm, and names of lenses and cameras.

### Changed

- A folder that contains itself through a link is read once, with a warning.

### Fixed

- MP3 files: all frames of ID3v2.4 after a long one that iTunes wrote are read, which ExifTool cannot do.
- MTS and TS files: streams are read if the table that lists them needs several packets, which ExifTool cannot do either, and if
  their data come before that table.
- `-b` prints warnings of conversions to standard error. HEIC images with protected, damaged or second metadata, and movies with
  languages of PSP cameras, reversed names of keys or very large atoms, are read as ExifTool does. `LargeFileSupport` and
  `CharsetQuickTime` have their effect on movies.
- AVI files whose movie data are damaged: with `-ee`, what follows the movie data is read. `CharsetRIFF` can be empty.
- Text in WAV and AVI files that tell their code page is read. A warning took its place before.
- `BlockExtract` and `-KVAR` return the KVAR data of Kandao movies, and `LigoGPSScale` has its effect on positions of dashcams.
- Movies: all positions in a block of the Nextbase 512G are read, and samples whose sizes have four bits.
- APE tags of WavPack files that have an ID3 tag, too, are read. `LargeFileSupport` has its effect on Matroska and ASF files.
- `-geotag` and `-geosync` write right values where ExifTool does not: positions near the 180th meridian, directions near north,
  the altitude of the closer point, speeds of 70mai logs, and fractions of a second in the time of the camera. CSV logs can have
  empty columns.
- `-api geolocation` gives as many cities as `num=` asks for. Configuration files can have names of places in other languages, and
  a wrong place in them gives a warning.
- `-plot` draws the numbers of lists that have structures, too.
- A list inside of a list in a property list is a list in JSON, and no text.
- HEIC photos of Xiaomi do not grow with each edit.
- The encrypted white balance and tone curves of Samsung cameras are read and written. They were missing without a message.
- `SystemTime` of GoPro cameras is read in all files that have it, and sizes of thermal images of FLIR with words around them.
- Values of 32 bits with a sign and fixed-point numbers in conversions follow the byte order of the file. `LocationInformation` of
  movies is one of them.
- Focus points of the Pentax K-3 Mark III are printed with their names, and `SeekID` of Matroska files with the name of its tag.
- After a picture inside a tag was read, the byte order of the file around it is used again.
- Offsets of Sanyo cameras that are all wrong (J1, J2, J4, S1, S3 and S4) are corrected for reading and writing.
- Tags of OCAD segments and of Nextbase movies have the names of ExifTool, and Vignette documents their own type.
- `SphericalVideoXML` can be read as a whole text if it is asked for by its name.
- GoPro numbers with 64 bits and a fixed point are read. Ricoh movies have a hint how to read their measurements.
- `-G:0:1:3` with a colon in front names the groups of all these families, also empty ones. `-api Filter` and format expressions
  find a tag by its group with `$self->GetValue("EXIF:Orientation")`.
- Tag tables of a configuration can be in packages of their own. Such a file could end a command with a traceback.
- `-TAG+=1` leaves a value that is no number as it is, with a warning. `-TAG<=FILE` refuses tags that cannot be written at once.
- Titles, names and other texts of FlashPix and older Office files are right in all languages. Some short ones in Chinese or Japanese
  were other letters.
- Region extensions have the type of their structure.
- Ctrl-C ends a command without a message of Python, never leaves a temporary file, and does not interrupt the replacement of a
  file.
- `ImageDataHash` of JPEG photos with several scans, such as progressive ones, is that of ExifTool.
- `-b -PreviewImage` finds a preview after the image that is not where the maker notes tell, for example after an edit.
- Maker notes in APP7 segments of Pentax and Ricoh cameras, and the HDR gain curve in APP10, have the right values.
- Damaged and incomplete ICC profiles, thermal images, JUMBF and extended XMP in JPEG segments give the warnings of ExifTool.
- With `-b` and JSON, PHP, XML or CSV, the number of files is printed at the end, as without `-b`.
- With `-b`, text in JSON that is not UTF-8 is encoded with base64. Before, some of its characters were lost.
- `-v` and `-htmlDump` show trailers of OnePlus and Google, and AFCP trailers that have moved can be changed on all systems.
- Files whose extension and content do not fit are read as ExifTool does, such as a PSB with the content of a PSD.
- XMP files in UTF-16 and UTF-32 are read in all their forms, and wrong or superfluous marks of the encoding get a warning. Numbers
  such as `+1/60` are fractions, and the printed, described and raw values that `-X -l` writes are one value again.
- Metadata of PDF files is read from streams with hexadecimal digits, from those that are exempt from the encryption of the file,
  and if the rows of a compressed table use any of the filters of PNG images.
- `-ee` finds the pictures and the names of linked files in documents of PNG Plus and other compound files.
- `-b` with DICOM files prints the picture (`-PixelData`) and other large values, and not nothing. The option `-U` for one file does
  not make unknown elements of DICOM appear in later ones.
- `-j -b` writes text that is not UTF-8 in base64, as ExifTool does, and `-sep` also separates lists inside of the lists of Office
  documents.
- The compressed document inside of Illustrator files is found with all line ends. Comments behind the end of the text in EPS files
  with a DOS header are no longer read.
- Names of files in 7z archives and `CommonPathSuffixUnicode` of shortcuts are decoded, so they can have all characters. Internet
  shortcuts (URL files) with line ends of Unix are read.
- `-v` tells which programs of macOS it runs for `MDItem` and `XAttr` tags, and what they find, as ExifTool does.
- `TimeStamp` of PCAPNG files is exact. It was wrong by up to 71 minutes, as in ExifTool.
- `-b` prints values of OpenEXR files whose kind is unknown. Line ends of text files are found if the first line is longer than 64 kB.
- `True` and `False` in binary property lists are no longer exchanged, as they are in ExifTool.
- All files in RAR archives of version 4 are listed, not only the first one. All groups with information in RTF files are read.
- Identifiers and several floating-point numbers in Outlook mail (`winmail.dat`) are read, and names in fonts that have characters
  beyond the first 65,536 of Unicode. Unknown kinds of compression and unsupported character sets get a warning.
- Negative numbers, numbers of 16 bits and texts in several pieces in CBOR data, such as those of C2PA, have the right values. In
  ExifTool, all of them are wrong.
- `HotKey` of shortcuts has the names of function keys. ExifTool prints other letters for them.
- An animation with a cut control block can be edited, and no longer ends the command with an error of Python.
- A value and its comment in XISF files are both kept with `-struct`. Damaged BMP images get a warning, and no part of a picture.
- `-E`, `-ex` and `-api Filter` also change the values that `-p` prints and that `-if` compares, and warnings. They were ignored.
- A tag that has no value after another one with the same name stays hidden if tags are excluded, as in `exiftool --File:all`.
- `-api BlockExtract` extracts XMP, and the XML and JSON in JPEG 2000, JPEG XL, C2PA data and movies, as a whole: with 1 also, and
  with 2 only. `-j -b` has the JSON of C2PA data that was asked for as a whole.
- `DeviceName` of shortcuts is the drive of a target in a network, and commands of PICT files after a reserved one are read with
  `-v` and `-U`. ExifTool has a wrong place for the first, and stops at the second.
- `-X -E` with `-charset` escapes characters of that character set.
- `-fast3` reads WOFF fonts, as ExifTool does, and tells if the start of an unknown file is nothing but zeros.
- With `-use MWG`, several entries for the artist are one list. Names of tags from Photoshop have two characters at least.
- `-fast3` finds JPEG and TIFF data after an unknown header, as it does without the option.
- `-U` shows blocks of Nikon cameras that nobody has decoded yet, such as those in `ShotInfo` of the Z series.
- Lenses of Canon and Sigma on adapters for Sony cameras have a name in `LensType`. Before, it was `Unknown (61186)` or similar.
- Own lenses in a configuration file are used for Nikon, too.
- With `-ee`, the tags of each image in a RAF file with several images have the right values. Before, only those of the first had.
- With `-ee`, the tags of all frames in a SEQ file of FLIR are read, and `-ee2` reads their images, too. Before, only the first
  frame was.
- `ImageDataHash` is there for original ARW files of the Sony A100, and `-v` tells for all formats how much data it is from.
- `-JUMBF` returns the whole block of data, as in ExifTool, for PNG and JPEG files.
- A tag that is asked for by its name and with `-all` is printed twice with `-x`, too, as without that option.
- JPEG 2000 files with an unusual EXIF header, or an image header that is cut off, are read as in ExifTool.
- `-U` shows known tags whose place counts from the end, such as `CameraTemperature` of many Canon cameras, with their names.
- A PSD file that ends inside of its layers has no `LayerCount` of 0, and `LargeFileSupport=0` counts for values in BigTIFF files.
- `-v` shows no line for a TIFF header inside of raw files that ExifTool does not show.
- The thumbnail in ARW files of the Sony A100 is found if its place is 64 kB too low, and that in MRW files of the DiMAGE A200,
  which was called `OtherImage`.
- `WB_RGBLevels` is calculated for raw files of Kodak, whose balance comes from the color temperature.
- Damaged recipes of Canon (VRD), maker notes of Phase One, Leica and FLIR, and swapped IPTC data give the warnings of ExifTool.
- `-W+ FILE` and `-w+ FILE` write complete files: all tags to one file, sections of a format with their ends, and nothing for
  pictures without the tags.
- `-diff` with `-b` or `-struct` shows the differences and not the data of the file.
- `-api SaveBin` adds the stored bytes and fractions to `-j -l`, and `-t` the number of a definition.
- `-v -w` and `-csv -w` say at once if the text file cannot be written, and `-v -o -` keeps messages out of the new file.
- `-api Filter` applies to structures and binary data, `-api ByteUnit` to all sizes, `-fast3` tells what is wrong with a file, and
  `-globalTimeShift` takes the date of the group that it names.
- `-Make# -Make` with excluded tags shows both values.
- The Adobe segment of JPEG files can be read as a block with `-b -Adobe`, and copied with `-tagsFromFile`.
- Tags of a configuration file: `iTXt` writes PNG text in Unicode, and integers of 8 bytes in IPTC and values for structures that
  are not defined are refused.
- Files that ExifTool only knows by name, such as DWG, WMF, TAR and BZ2, have their type and the warning "Unsupported file type".
- Thumbnails without compression in JPEG files are correct TIFF files with `-b`. They had numbers in a wrong byte order.
- Dates that are written with `-d FORMAT` follow the rules of ExifTool: a date may end before the format does, and what does not
  fit is refused.
- TIFF files with two pointers to the same directory are refused, or written without the second one with `-m`.
- EXIF files of more than 512 KB are written as a whole.
- Composite tags of a configuration can use tags of other files, such as `File1:Make`.
- Thumbnails of Samsung raw files (SRW) are found by the directory around them.
- `-charset filename=NAME` applies to the names of files. Files with letters such as `é` were not found with it.
- `-ee` reads the resource fork of files on macOS.
- `SetTags("TAG=VALUE")` in a format sets the value. Only copies of tags were set.
- `-v -w` and `-htmlDump -w` tell that a file cannot be read, and write no text for it. Such files counted as read.
- `-v` with `-csv -w` or `-plot` prints what is read. Nothing was printed.
- Letters such as `°` and `é` in the formats of `-c` and `-d` are printed right. They were single bytes that no program can show.
- HD photos of version 2 with the extension `.hdp` or `.wdp` are read. They were refused.
- Files are written in the same way if a file before them had an unknown tag with the number 0.
- Values of maker notes that are stored outside of them stay when maker notes with a single entry are copied. ExifTool loses them.

## 0.2.0 - 2026-12-26

A new program behind the same commands and Python functions. ExifModern runs ExifTool's own tag tables, with the Perl in
them, instead of copies of them in Python. It follows ExifTool 13.70.

### Added

- `exifmodern privacy`, `remove_private_data()` and `find_private_data()`: remove positions, times, serial numbers, names and
  everything unknown from a file in one step, and check the result. In movies and HEIC photos, this also removes old copies of the
  metadata between the pictures, tracks with measurements, and maps of distances and persons.
- All options of ExifTool work without a subcommand, such as `exifmodern -r -csv -Make photos`, with its output formats,
  conditions, `-execute`, `-stay_open`, `-csv=`, `-tagsFromFile`, `-geotag`, `-validate` and `-htmlDump`.
- Writing of all formats that ExifTool writes.
- Perl expressions in `-if`, `-p` and copied tags, without Perl.
- Tags that ExifTool does not have: codec settings in MOV and MP4 files, gain maps in HEIC files, and fields in the maker
  notes of iPhones and Panasonic cameras.
- Metadata that mistakes in ExifTool 13.70 hide, such as the data at the end of movies of Insta360 cameras.
- A database of 119,399 cities from GeoNames, with exact populations, other names and 18 languages.
- `exifmodern package-data` checks all files of an installation.

### Changed

- Python 3.15 is needed.
- All 12,376 tags of ExifTool's 201 samples have the same values.
- A new process reads a file faster than ExifTool does, as an average of 131 types.
- The package has a quarter of the Python code.

### Removed

- `provenance` and evidence IDs in the output of the commands, and the generated packages of maker notes and character sets.

## 0.1.0 - 2026-05-26

The first public version, which followed ExifTool 13.58.
