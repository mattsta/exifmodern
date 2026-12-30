# Performance

This page tells how long ExifModern takes compared with ExifTool, and how to use it so that it is fast. The
programs that measure the times are in the development repository. A public release does not contain them, nor
the folders `scripts` and `artifacts` that this page names.

## Summary

Processor time, compared with ExifTool. Below 1, ExifModern is faster:

| Task                                         | A new process   | A process that keeps running |
| -------------------------------------------- | --------------- | ---------------------------- |
| reading all tags as JSON, 131 types of files | 0.86 on average | 0.99 on average              |
| reading 201 files in one command             | 0.85            |                              |
| setting a tag, 19 types of files             | 0.57 on average |                              |
| lists of tags and groups                     | 0.06 to 0.23    |                              |
| printing the version                         | 0.43            |                              |

- **Reading one file in a new process** takes at most as long as with ExifTool for 127 of the 131 types, and about 0.6 times as
  long for MXF, TS, PPT and WMV files.
- **Setting a tag** takes about half of the time for most formats.
- **Lists of tags and groups** are 4 to 16 times as fast.
- **Templates, conditions and the HTML dump** take 0.44 to 0.65 times the time in a running process.
- **One or two tags** take about half of the time of all tags in a running process.

Usual commands in a new process, time that passed / processor time in ms:

<!-- table: report.md#Commands 3 -->

| Command                        |      ExifTool | ExifModern |
| ------------------------------ | ------------: | ---------: |
| print the version              |       57 / 56 |    26 / 24 |
| list the file types            |       57 / 56 |    32 / 30 |
| read one tag of a JPEG file    |       72 / 70 |    75 / 73 |
| read all tags of a JPEG file   |       85 / 83 |    88 / 86 |
| read all tags of a PNG file    |       71 / 69 |    67 / 64 |
| read all tags of a MOV file    |       92 / 90 |    81 / 79 |
| read all tags of a NEF file    |     102 / 100 |    84 / 82 |
| read all 201 sample files      | 1,114 / 1,103 |  945 / 939 |
| set a tag of a JPEG file       |     156 / 154 |    88 / 85 |
| delete all tags of a JPEG file |       95 / 93 |    62 / 59 |

Reading all tags of one file in a process that keeps running, processor time in ms:

<!-- table: report.md#Requests 3 + camera.md#Requests 3 -->

| File          | ExifTool | ExifModern |
| ------------- | -------: | ---------: |
| Canon.jpg     |      7.0 |        7.7 |
| ExifTool.jpg  |     15.6 |       13.4 |
| PNG.png       |      1.5 |        1.7 |
| QuickTime.mov |      8.0 |        8.3 |
| Nikon.nef     |     12.5 |       10.5 |
| PDF.pdf       |      6.8 |        5.3 |
| MP4, 6.3 MB   |      4.7 |        6.1 |
| JPG, 11.5 MB  |      8.9 |        8.7 |
| MOV, 60.1 MB  |     15.3 |       16.5 |
| JPG, 11.0 MB  |      9.0 |        8.7 |
| PNG, 1.4 MB   |      2.7 |        2.8 |
| WEBP, 1.5 MB  |      1.3 |        2.0 |
| PDF, 0.2 MB   |      3.6 |        2.9 |
| RW2, 24.5 MB  |     13.0 |       12.5 |

## Formats and options

`Canon.jpg`, processor time in ms:

<!-- table: formats.md#Formats 8 -->

| Output                          |                         Options | ExifTool new | ExifModern new | ratio | ExifTool running | ExifModern running | ratio |
| ------------------------------- | ------------------------------: | -----------: | -------------: | ----: | ---------------: | -----------------: | ----: |
| text with descriptions          |                                 |           75 |             87 |  1.15 |              6.0 |                7.0 |  1.18 |
| text with names                 |                            `-s` |           76 |             88 |  1.16 |              5.9 |                7.0 |  1.19 |
| values only                     |                           `-s3` |           74 |             84 |  1.14 |              5.7 |                6.5 |  1.15 |
| text with groups, all copies    |                        `-G1 -a` |           74 |             84 |  1.13 |              6.7 |                7.6 |  1.13 |
| text in groups                  |                           `-g1` |           74 |             85 |  1.16 |              6.5 |                7.2 |  1.12 |
| numbers instead of text         |                            `-n` |           73 |             82 |  1.13 |              5.4 |                6.7 |  1.23 |
| long                            |                            `-l` |           73 |             84 |  1.14 |              5.7 |                7.1 |  1.25 |
| tab-separated                   |                            `-t` |           74 |             85 |  1.15 |              5.6 |                6.7 |  1.21 |
| table of two tags               |               `-T -Make -Model` |           69 |             73 |  1.06 |              3.4 |                3.7 |  1.07 |
| JSON                            |                            `-j` |           81 |             82 |  1.01 |              6.0 |                7.3 |  1.21 |
| JSON with groups and structures |             `-j -G1 -a -struct` |           83 |             84 |  1.01 |              6.9 |                7.9 |  1.14 |
| JSON, long                      |                         `-j -l` |           84 |             86 |  1.02 |              8.2 |                8.6 |  1.04 |
| XML                             |                            `-X` |           81 |             82 |  1.02 |              7.5 |                7.8 |  1.04 |
| CSV                             |                          `-csv` |           73 |             81 |  1.10 |              6.4 |                7.1 |  1.11 |
| PHP                             |                          `-php` |           74 |             82 |  1.12 |              6.1 |                7.5 |  1.23 |
| HTML table                      |                            `-h` |           82 |             83 |  1.01 |              6.0 |                7.6 |  1.27 |
| arguments                       |                         `-args` |           72 |             80 |  1.11 |              5.6 |                6.6 |  1.17 |
| template                        | `-p '$Make $Model $CreateDate'` |          105 |             72 |  0.69 |              5.9 |                3.8 |  0.65 |
| tag IDs                         |                            `-D` |           72 |             82 |  1.13 |              5.7 |                7.0 |  1.22 |
| in German                       |                      `-lang de` |           85 |             86 |  1.02 |              6.3 |                7.0 |  1.10 |
| condition                       |          `-if '$ISO > 50' -ISO` |          107 |            119 |  1.11 |              6.2 |                3.9 |  0.62 |
| an image in the file            |            `-b -ThumbnailImage` |           70 |             75 |  1.07 |              3.4 |                3.8 |  1.09 |
| unknown tags                    |                            `-u` |           74 |             83 |  1.12 |              5.9 |                7.2 |  1.21 |
| unknown tags in binary data     |                            `-U` |           80 |             91 |  1.13 |             12.8 |               14.4 |  1.12 |
| embedded data                   |                           `-ee` |           73 |             81 |  1.11 |              6.0 |                7.3 |  1.21 |
| validation                      |  `-validate -warning -error -a` |           73 |             77 |  1.05 |              5.3 |                4.8 |  0.90 |
| verbose                         |                            `-v` |          110 |             89 |  0.81 |              7.7 |                9.3 |  1.21 |
| verbose with addresses          |                           `-v3` |          117 |             99 |  0.84 |              8.4 |               10.1 |  1.20 |
| HTML dump                       |                     `-htmlDump` |          100 |             88 |  0.88 |             15.2 |                6.6 |  0.44 |
| fast                            |                        `-fast2` |           74 |             73 |  1.00 |              2.6 |                3.0 |  1.17 |

Lists, each in a new process:

<!-- table: lists.md#Lists 5 -->

| Output                       |                            Options | ExifTool | ExifModern | ratio |
| ---------------------------- | ---------------------------------: | -------: | ---------: | ----: |
| all tag names                |                            `-list` |      454 |         46 |  0.10 |
| writable tag names           |                           `-listw` |      452 |         35 |  0.08 |
| tags of EXIF                 |                  `-list -EXIF:all` |      537 |         32 |  0.06 |
| file types                   |                           `-listf` |       56 |         31 |  0.56 |
| groups                       |                          `-listg1` |      405 |         31 |  0.08 |
| all tags with values, as XML |                           `-listx` |    1,603 |        370 |  0.23 |
| cities                       |                         `-listgeo` |      605 |        629 |  1.04 |
| a place                      | `-api geolocation=48.1375,11.5755` |      108 |         86 |  0.79 |

## Writing

Setting `XMP-dc:Title` in a sample of each type, each in a new process, processor time in ms:

<!-- table: writing.md#Setting 4 -->

| File           | ExifTool | ExifModern | ratio |
| -------------- | -------: | ---------: | ----: |
| Canon.jpg      |      130 |         68 |  0.52 |
| ExifTool.tif   |      145 |         82 |  0.56 |
| PNG.png        |      134 |         67 |  0.50 |
| QuickTime.mov  |      146 |         86 |  0.59 |
| QuickTime.heic |      138 |        134 |  0.97 |
| PDF.pdf        |      145 |         87 |  0.60 |
| Photoshop.psd  |      148 |         86 |  0.58 |
| Nikon.nef      |      171 |         92 |  0.54 |
| CanonRaw.cr2   |      157 |         90 |  0.57 |
| CanonRaw.cr3   |      159 |         93 |  0.58 |
| DNG.dng        |      160 |         96 |  0.60 |
| FujiFilm.raf   |      135 |         68 |  0.50 |
| Panasonic.rw2  |      141 |         86 |  0.61 |
| GIF.gif        |      134 |         68 |  0.50 |
| RIFF.webp      |      135 |         66 |  0.49 |
| Jpeg2000.jp2   |      141 |         80 |  0.57 |
| JXL2.jxl       |      144 |         84 |  0.58 |
| XMP.xmp        |      133 |         67 |  0.50 |
| MIE.mie        |      132 |         67 |  0.51 |

## Types of files

All 201 samples of ExifTool, with `-j -G1 -a`, processor time in ms for one file:

<!-- table: types.md#Types 8 -->

| Type    | Files | ExifTool new | ExifModern new | ratio | ExifTool running | ExifModern running | ratio |
| ------- | ----: | -----------: | -------------: | ----: | ---------------: | -----------------: | ----: |
| a       |     1 |           67 |             61 |  0.92 |              0.8 |                0.9 |  1.14 |
| aa      |     1 |           68 |             60 |  0.88 |              1.2 |                1.2 |  1.00 |
| aac     |     1 |           65 |             61 |  0.93 |              0.7 |                0.7 |  1.01 |
| aae     |     1 |          101 |             63 |  0.62 |              1.5 |                1.2 |  0.78 |
| afm     |     1 |           69 |             61 |  0.89 |              0.9 |                1.0 |  1.18 |
| aif     |     1 |          104 |             62 |  0.60 |              1.3 |                1.3 |  1.01 |
| ape     |     1 |           68 |             61 |  0.90 |              1.1 |                1.1 |  1.05 |
| avi     |     2 |           76 |             71 |  0.93 |              3.6 |                4.1 |  1.15 |
| avif    |     2 |           78 |             70 |  0.90 |              2.2 |                2.7 |  1.22 |
| bmp     |     1 |           66 |             61 |  0.92 |              1.2 |                1.2 |  0.97 |
| bpg     |     1 |           80 |             71 |  0.89 |              4.0 |                3.8 |  0.95 |
| btf     |     1 |           97 |             58 |  0.60 |              1.3 |                1.2 |  0.95 |
| cr2     |     1 |           84 |             83 |  0.99 |              9.2 |                9.8 |  1.07 |
| cr3     |     1 |          155 |            106 |  0.69 |             23.5 |               25.6 |  1.09 |
| crw     |     1 |           84 |             79 |  0.93 |              6.5 |                6.9 |  1.06 |
| csv     |     2 |           64 |             58 |  0.91 |              0.9 |                0.9 |  1.03 |
| czi     |     1 |          102 |            112 |  1.10 |              1.5 |                1.7 |  1.13 |
| dcm     |     1 |           84 |             65 |  0.78 |              2.3 |                2.3 |  0.99 |
| dfont   |     1 |          113 |             66 |  0.58 |              1.6 |                1.4 |  0.83 |
| djvu    |     1 |           79 |             71 |  0.90 |             11.2 |                6.5 |  0.58 |
| dng     |     1 |          126 |             92 |  0.73 |             13.7 |               13.6 |  0.99 |
| docx    |     1 |           97 |             68 |  0.70 |              7.6 |                4.2 |  0.55 |
| dpx     |     1 |           67 |             63 |  0.93 |              1.6 |                1.8 |  1.14 |
| dr4     |     1 |           85 |             75 |  0.87 |              2.8 |                3.3 |  1.17 |
| dss     |     1 |           74 |             69 |  0.93 |              1.0 |                0.9 |  0.91 |
| dv      |     1 |           72 |             69 |  0.96 |              1.4 |                1.4 |  1.02 |
| dylib   |     1 |           74 |             73 |  0.99 |              0.7 |                1.1 |  1.50 |
| eip     |     1 |          101 |             80 |  0.79 |              5.6 |                4.6 |  0.82 |
| elf     |     1 |           71 |             64 |  0.89 |              1.1 |                0.9 |  0.84 |
| eps     |     1 |           74 |             70 |  0.95 |              4.0 |                3.5 |  0.88 |
| exe     |     1 |           70 |             64 |  0.92 |              1.4 |                1.6 |  1.15 |
| exr     |     1 |           66 |             59 |  0.90 |              1.3 |                1.1 |  0.85 |
| fit     |     1 |           77 |             66 |  0.86 |              4.4 |                5.2 |  1.16 |
| fits    |     1 |           66 |             61 |  0.92 |              1.4 |                1.4 |  0.99 |
| flac    |     1 |           68 |             60 |  0.88 |              1.0 |                1.0 |  0.96 |
| flif    |     1 |           80 |             67 |  0.84 |              2.3 |                2.0 |  0.86 |
| flv     |     1 |           68 |             63 |  0.92 |              1.9 |                2.0 |  1.07 |
| fpf     |     1 |           66 |             61 |  0.93 |              1.7 |                1.8 |  1.08 |
| gif     |     1 |           70 |             66 |  0.95 |              2.0 |                2.1 |  1.03 |
| gpx     |     1 |           66 |             63 |  0.94 |              2.5 |                1.7 |  0.67 |
| gz      |     1 |           66 |             59 |  0.90 |              0.7 |                0.8 |  1.14 |
| hdr     |     1 |           66 |             60 |  0.91 |              1.3 |                1.2 |  0.92 |
| heic    |     1 |           79 |             67 |  0.85 |              2.5 |                2.6 |  1.01 |
| html    |     1 |           69 |             64 |  0.93 |              1.9 |                2.1 |  1.10 |
| icc     |     1 |           68 |             63 |  0.93 |              1.3 |                1.5 |  1.15 |
| ico     |     1 |           68 |             62 |  0.92 |              1.1 |                1.1 |  0.99 |
| ics     |     1 |           70 |             64 |  0.92 |              3.0 |                2.6 |  0.86 |
| igc     |     1 |           74 |             63 |  0.85 |              1.6 |                0.8 |  0.49 |
| iiq     |     1 |          106 |             74 |  0.70 |              5.8 |                5.4 |  0.93 |
| indd    |     1 |          103 |             66 |  0.64 |              1.3 |                1.1 |  0.87 |
| inx     |     1 |           69 |             66 |  0.97 |              2.6 |                1.8 |  0.69 |
| iso     |     1 |           66 |             64 |  0.96 |              1.2 |                1.3 |  1.04 |
| itc     |     1 |           65 |             61 |  0.93 |              1.1 |                1.2 |  1.06 |
| j2c     |     1 |           67 |             61 |  0.90 |              1.1 |                0.9 |  0.85 |
| jp2     |     1 |           71 |             70 |  0.99 |              3.4 |                3.2 |  0.94 |
| jpg     |    42 |           79 |             77 |  0.97 |              6.4 |                5.9 |  0.92 |
| jps     |     1 |           66 |             62 |  0.94 |              1.1 |                1.2 |  1.08 |
| json    |     1 |           65 |             59 |  0.92 |              1.0 |                1.1 |  1.11 |
| jxl     |     4 |           69 |             66 |  0.96 |              1.7 |                1.5 |  0.92 |
| kml     |     1 |           66 |             62 |  0.94 |              2.2 |                1.7 |  0.77 |
| lfp     |     1 |           68 |             65 |  0.95 |              3.5 |                3.4 |  0.97 |
| lnk     |     1 |          108 |             65 |  0.60 |              1.8 |                2.2 |  1.24 |
| log     |     3 |           73 |             63 |  0.86 |              1.5 |                0.7 |  0.47 |
| m4a     |     1 |           80 |             72 |  0.90 |              3.4 |                4.2 |  1.25 |
| macho   |     1 |           71 |             60 |  0.85 |              1.1 |                0.8 |  0.72 |
| macos   |     1 |          100 |             62 |  0.62 |              1.0 |                1.0 |  1.05 |
| mie     |     1 |          102 |             58 |  0.56 |              2.2 |                2.2 |  0.99 |
| miff    |     1 |           73 |             70 |  0.96 |              5.2 |                4.1 |  0.78 |
| mkv     |     1 |           68 |             63 |  0.93 |              1.9 |                2.1 |  1.09 |
| mobi    |     1 |           66 |             62 |  0.93 |              1.1 |                1.4 |  1.20 |
| moi     |     1 |           64 |             59 |  0.92 |              0.8 |                1.1 |  1.31 |
| mov     |     1 |           87 |             78 |  0.90 |              7.2 |                7.1 |  0.98 |
| mp3     |     1 |           71 |             65 |  0.91 |              1.6 |                1.8 |  1.08 |
| mpc     |     1 |           71 |             63 |  0.90 |              1.7 |                1.7 |  0.98 |
| mrc     |     1 |           68 |             67 |  0.98 |              2.8 |                3.5 |  1.22 |
| mrw     |     1 |          109 |             74 |  0.68 |              5.5 |                5.6 |  1.01 |
| mts     |     1 |           75 |             62 |  0.83 |              1.7 |                1.8 |  1.02 |
| mxf     |     1 |          109 |             64 |  0.59 |              4.8 |                4.2 |  0.87 |
| nef     |     1 |           99 |             80 |  0.81 |             10.6 |                9.2 |  0.87 |
| numbers |     1 |           92 |             64 |  0.69 |              1.8 |                1.4 |  0.79 |
| ods     |     1 |           90 |             63 |  0.70 |              2.2 |                1.6 |  0.71 |
| ogg     |     2 |           68 |             61 |  0.89 |              1.0 |                1.0 |  1.03 |
| opus    |     1 |           68 |             62 |  0.92 |              1.0 |                1.2 |  1.18 |
| pcapng  |     1 |           64 |             59 |  0.92 |              0.8 |                0.9 |  1.09 |
| pcd     |     1 |           66 |             63 |  0.95 |              1.7 |                1.8 |  1.04 |
| pcx     |     1 |           70 |             67 |  0.96 |              1.2 |                1.3 |  1.08 |
| pdf     |     2 |           76 |             69 |  0.92 |              3.7 |                3.1 |  0.83 |
| pfa     |     1 |           67 |             61 |  0.91 |              0.9 |                1.2 |  1.26 |
| pfb     |     1 |           68 |             59 |  0.87 |              0.9 |                1.2 |  1.31 |
| pfm     |     2 |           66 |             59 |  0.90 |              1.0 |                1.1 |  1.04 |
| pgf     |     1 |           68 |             63 |  0.92 |              1.5 |                1.5 |  1.00 |
| pict    |     1 |           67 |             60 |  0.89 |              1.0 |                1.0 |  0.98 |
| plist   |     2 |           83 |             62 |  0.75 |              1.3 |                0.9 |  0.74 |
| pmp     |     1 |           77 |             63 |  0.81 |              1.6 |                1.6 |  0.99 |
| png     |     1 |           71 |             65 |  0.92 |              1.5 |                1.4 |  0.95 |
| ppm     |     1 |           64 |             58 |  0.91 |              0.9 |                1.0 |  1.12 |
| ppt     |     1 |          109 |             64 |  0.59 |              1.9 |                1.7 |  0.90 |
| psd     |     1 |           75 |             72 |  0.97 |              4.2 |                3.9 |  0.93 |
| psp     |     1 |           66 |             63 |  0.96 |              1.4 |                1.5 |  1.06 |
| r3d     |     1 |           68 |             63 |  0.93 |              2.5 |                2.1 |  0.84 |
| ra      |     1 |           75 |             61 |  0.81 |              0.9 |                1.2 |  1.27 |
| raf     |     1 |           71 |             77 |  1.08 |              6.4 |                6.1 |  0.96 |
| ram     |     1 |           77 |             59 |  0.76 |              0.7 |                0.7 |  1.11 |
| rar     |     1 |           65 |             57 |  0.88 |              0.7 |                0.7 |  1.07 |
| raw     |     1 |           67 |             62 |  0.92 |              1.7 |                1.8 |  1.06 |
| rm      |     1 |           78 |             63 |  0.80 |              2.2 |                3.0 |  1.37 |
| rtf     |     1 |           66 |             60 |  0.92 |              1.0 |                1.0 |  1.03 |
| rw2     |     1 |           77 |             82 |  1.07 |              7.6 |                7.6 |  0.99 |
| so      |     1 |           66 |             60 |  0.90 |              0.8 |                0.8 |  1.01 |
| svg     |     1 |           76 |             67 |  0.88 |              2.8 |                2.1 |  0.77 |
| swf     |     1 |           68 |             65 |  0.95 |              1.3 |                1.2 |  0.93 |
| tif     |     2 |           73 |             64 |  0.87 |              2.5 |                2.5 |  1.00 |
| tnef    |     1 |          103 |             61 |  0.59 |              1.7 |                1.8 |  1.03 |
| torrent |     1 |           67 |             63 |  0.93 |              1.1 |                1.1 |  1.00 |
| ts      |     2 |          102 |             62 |  0.61 |              1.5 |                1.6 |  1.07 |
| ttf     |     1 |          118 |             84 |  0.71 |              1.3 |                1.3 |  0.99 |
| txt     |     5 |           65 |             59 |  0.91 |              0.7 |                0.7 |  1.12 |
| url     |     1 |           70 |             61 |  0.87 |              0.9 |                1.0 |  1.21 |
| vcf     |     1 |          101 |             63 |  0.62 |              1.6 |                1.8 |  1.12 |
| vrd     |     1 |           78 |             62 |  0.79 |              2.4 |                3.0 |  1.27 |
| wav     |     1 |           67 |             61 |  0.90 |              1.1 |                1.3 |  1.11 |
| webp    |     1 |           67 |             62 |  0.92 |              1.6 |                1.6 |  0.97 |
| wmv     |     1 |          100 |             61 |  0.61 |              2.4 |                2.4 |  1.00 |
| wpg     |     1 |           63 |             56 |  0.89 |              0.8 |                0.8 |  1.08 |
| wtv     |     1 |           99 |             61 |  0.61 |              2.7 |                2.1 |  0.77 |
| x3f     |     2 |           76 |             74 |  0.97 |              4.9 |                5.0 |  1.01 |
| xcf     |     1 |           70 |             71 |  1.01 |              2.8 |                2.6 |  0.94 |
| xisf    |     1 |           67 |             65 |  0.96 |              1.6 |                1.5 |  0.91 |
| xml     |     2 |           70 |             68 |  0.98 |              3.8 |                2.5 |  0.65 |
| xmp     |    10 |           80 |             64 |  0.80 |              2.3 |                1.7 |  0.71 |
| zip     |     1 |           89 |             60 |  0.67 |              0.9 |                0.9 |  1.06 |
| average |   201 |              |                |  0.86 |                  |                    |  0.99 |

ExifTool runs with the Perl modules that it needs to open packed files such as EIP and DOCX. Without them it only lists
their contents, which takes less time. The values are medians of 5 to 9 runs. The time that passed depends on what else the computer does, so the
processor time is better for comparisons. Small differences between two rows do not mean anything: the same command
varied by about 10% between two runs of the report. Measured with `uv run performance report` and
`uv run performance formats` in the development repository, which start the installed command and not `uv run exifmodern`,
on 30 December 2026, on an Apple M1 Max with Python 3.15.2 and
Perl 5.42.2, while other programs were running.

## Using ExifModern efficiently

**Start the installed command.** `uv run exifmodern` first checks the lock file and the environment, which takes about
13 ms each time. A version manager can add more: with pyenv, `uv` is a script that searches for the real program, which
takes another 100 ms, longer than reading a photo. `which uv` shows the program, which is a script of pyenv if its path has
`.pyenv/shims`. For many calls, install the command with `uv tool install .`, or name it in the environment.

Time that passed in ms, for the checkout of a release:

<!-- table: launch.md#Ways 5 -->

| Started with                                     | print the version | more | read all tags of a JPEG file | more |
| ------------------------------------------------ | ----------------: | ---: | ---------------------------: | ---: |
| `.venv/bin/exifmodern`                           |                26 |      |                           86 |      |
| `uv run exifmodern`                              |                40 |  +14 |                          100 |  +14 |
| `uv run --frozen exifmodern`                     |                34 |   +8 |                           94 |   +8 |
| `uv run --no-sync exifmodern`                    |                34 |   +7 |                           94 |   +7 |
| `uv run exifmodern`, uv being a script           |               142 | +115 |                          198 | +112 |
| `uv run --frozen exifmodern`, uv being a script  |               133 | +107 |                          191 | +105 |
| `uv run --no-sync exifmodern`, uv being a script |               130 | +103 |                          192 | +105 |

**Give all files to one command.** `exifmodern -j folder` reads a folder in one process. A loop in a shell that
starts `exifmodern` for each file pays for the start each time.

**Keep a process running for repeated requests.**

| You have                                          | Use                                                            |
| ------------------------------------------------- | -------------------------------------------------------------- |
| a Python program                                  | the [Python API](python-native-api.md)                         |
| a program that already uses `exiftool -stay_open` | `exifmodern -stay_open True -@ -`, which has the same protocol |
| a program in another language                     | [`exifmodern server`](cli.md#server), with one open connection |
| shell scripts with many calls                     | `exifmodern server`, and the client `exifc` for each call      |

**Limit what is read.** `-fast` stops at the end of the metadata at the start of a file, and `-fast2` also
leaves out maker notes. `-if4` and `-if5` check a condition with the name and the first bytes of a file only.

**Ask for the tags that you need.** All of the metadata is read, to know which value has priority, but only the values
that are shown are converted. In a running process, one tag takes about half of the time of all tags.

**Large files are not a problem as such.** Only the metadata is read. For a JPEG file of 1 GB these are a few
kB. The option `-ee` can require reading the whole file.

## How the tables below are measured

`scripts/benchmark-exiftool-vs-exifmodern.py` runs the same commands with both programs in several ways:

| Name in the tables    | What is measured                                                           |
| --------------------- | -------------------------------------------------------------------------- |
| cold                  | a new process for each command, from its start to its end                  |
| stdin                 | one process with `-stay_open True -@ -`. Requests go to its standard input |
| persistent server TCP | one `exifmodern server` and one open connection for all requests           |
| spawned `exifc`       | the same server, and a new `exifc` process for each request                |

A request to a running process has the same arguments as the cold command. Some requests are sent before
the measurement starts, so that the process has loaded what it needs.

Status fields describe benchmark command health only. `ok/ok` means that both programs ended normally. It
does not prove complete metadata compatibility. The column for matching output compares the output hashes
of a cold command and a running process of the same program.

## Overhead of the client `exifc`

This table divides the time of a request through `exifc` into its parts. `/usr/bin/true` shows what any new
process costs.

<!-- BEGIN GENERATED EXIFC OVERHEAD RESULTS: scripts/update-performance-doc.py -->

Measured with `scripts/benchmark-exifc-client-overhead.py`:

| Measurement                  | Command                                                                                                            | Median / avg / stddev ms |  Min / max ms | Status  |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------ | -----------------------: | ------------: | ------- |
| `baseline_process`           | `/usr/bin/true`                                                                                                    |    1.549 / 1.678 / 0.300 | 1.344 / 2.759 | ok      |
| `exifc_help_process`         | `tools/exifmodern_rust_client/target/release/exifc --help`                                                         |    1.977 / 2.053 / 0.280 | 1.705 / 3.306 | nonzero |
| `persistent_tcp_request`     | `exifmodern-server-tcp 127.0.0.1 <port> --help`                                                                    |    0.101 / 0.108 / 0.018 | 0.088 / 0.167 | ok      |
| `spawned_exifc_request`      | `tools/exifmodern_rust_client/target/release/exifc --host 127.0.0.1 --port <port> --timeout-ms 5000 -- --help`     |    3.082 / 3.039 / 0.461 | 2.288 / 4.504 | ok      |
| `persistent_unix_request`    | `exifmodern-server-unix /tmp/exifmodern.sock --help`                                                               |    0.034 / 0.036 / 0.010 | 0.027 / 0.105 | ok      |
| `spawned_exifc_unix_request` | `tools/exifmodern_rust_client/target/release/exifc --unix-socket /tmp/exifmodern.sock --timeout-ms 5000 -- --help` |    2.423 / 2.498 / 0.344 | 1.977 / 3.796 | ok      |

## Derived Deltas

- Spawned `exifc` minus persistent TCP median: `2.981 ms`
- Spawned Unix-socket `exifc` minus persistent Unix-socket median: `2.389 ms`
- Persistent Unix socket minus persistent TCP median: `-0.067 ms`
- Spawned `exifc` minus baseline process median: `1.533 ms`

The spawned `exifc` command does not spawn ExifModern. It connects to the already-running `exifmodern server` over TCP or a Unix-domain socket, sends one JSONL request, prints the response, and exits.

<!-- END GENERATED EXIFC OVERHEAD RESULTS -->

<!-- BEGIN GENERATED BENCHMARK RESULTS: scripts/update-performance-doc.py -->

## Current Generated Benchmark Results

`scripts/benchmark-exiftool-vs-exifmodern.py` measured these tables.

## Cold CLI Subprocesses

| Operation | Output    | Scope             |   ExifTool med/avg/std ms | ExifModern med/avg/std ms | Modern/Tool ratio | Status |
| --------- | --------- | ----------------- | ------------------------: | ------------------------: | ----------------: | ------ |
| `startup` | `version` | `process`         |   58.464 / 58.862 / 3.377 |   24.155 / 24.618 / 1.662 |             0.413 | ok/ok  |
| `listgeo` | `text`    | `GeoNames >=100k` | 404.149 / 405.901 / 2.736 | 443.867 / 444.664 / 3.614 |             1.098 | ok/ok  |
| `read`    | `text`    | `Canon.jpg`       |   76.544 / 75.862 / 1.776 |   85.707 / 86.034 / 2.458 |             1.120 | ok/ok  |
| `read`    | `json`    | `Canon.jpg`       |   86.673 / 87.112 / 1.453 |   87.639 / 88.361 / 2.506 |             1.011 | ok/ok  |
| `read`    | `text`    | `ExifTool.jpg`    | 164.189 / 162.824 / 2.854 |  99.958 / 100.221 / 3.948 |             0.609 | ok/ok  |
| `read`    | `json`    | `ExifTool.jpg`    | 161.207 / 161.296 / 4.839 | 100.231 / 100.027 / 4.058 |             0.622 | ok/ok  |
| `read`    | `text`    | `PNG.png`         |   70.749 / 71.116 / 1.419 |   63.342 / 65.186 / 2.616 |             0.895 | ok/ok  |
| `read`    | `json`    | `PNG.png`         |   70.694 / 70.626 / 2.392 |   64.248 / 64.019 / 1.947 |             0.909 | ok/ok  |
| `read`    | `text`    | `QuickTime.mov`   |   91.916 / 91.144 / 2.369 |   78.895 / 78.994 / 2.707 |             0.858 | ok/ok  |
| `read`    | `json`    | `QuickTime.mov`   |   93.582 / 93.649 / 2.151 |   79.062 / 79.016 / 2.948 |             0.845 | ok/ok  |
| `read`    | `text`    | `Nikon.nef`       |   99.997 / 99.305 / 2.049 |   82.432 / 82.021 / 2.331 |             0.824 | ok/ok  |
| `read`    | `json`    | `Nikon.nef`       | 100.538 / 101.042 / 3.969 |   81.800 / 81.999 / 3.298 |             0.814 | ok/ok  |
| `read`    | `text`    | `PDF.pdf`         |   78.942 / 79.567 / 1.520 |   75.480 / 76.557 / 3.032 |             0.956 | ok/ok  |
| `read`    | `json`    | `PDF.pdf`         |   79.079 / 79.725 / 2.037 |   76.771 / 76.552 / 3.291 |             0.971 | ok/ok  |

## Representative Cold Examples By File Type

This section is selected from the measured cold-read rows, grouped by file extension, and capped at two highest-impact rows per file type. Impact is ranked by ExifModern-vs-ExifTool median delta.

| File type | Operation | Output | Scope           |   ExifTool med/avg/std ms | ExifModern med/avg/std ms | Modern/Tool ratio | Modern delta ms | Status |
| --------- | --------- | ------ | --------------- | ------------------------: | ------------------------: | ----------------: | --------------: | ------ |
| `JPG`     | `read`    | `text` | `Canon.jpg`     |   76.544 / 75.862 / 1.776 |   85.707 / 86.034 / 2.458 |             1.120 |           9.163 | ok/ok  |
| `JPG`     | `read`    | `json` | `Canon.jpg`     |   86.673 / 87.112 / 1.453 |   87.639 / 88.361 / 2.506 |             1.011 |           0.966 | ok/ok  |
| `MOV`     | `read`    | `text` | `QuickTime.mov` |   91.916 / 91.144 / 2.369 |   78.895 / 78.994 / 2.707 |             0.858 |         -13.021 | ok/ok  |
| `MOV`     | `read`    | `json` | `QuickTime.mov` |   93.582 / 93.649 / 2.151 |   79.062 / 79.016 / 2.948 |             0.845 |         -14.520 | ok/ok  |
| `NEF`     | `read`    | `text` | `Nikon.nef`     |   99.997 / 99.305 / 2.049 |   82.432 / 82.021 / 2.331 |             0.824 |         -17.565 | ok/ok  |
| `NEF`     | `read`    | `json` | `Nikon.nef`     | 100.538 / 101.042 / 3.969 |   81.800 / 81.999 / 3.298 |             0.814 |         -18.738 | ok/ok  |
| `PDF`     | `read`    | `json` | `PDF.pdf`       |   79.079 / 79.725 / 2.037 |   76.771 / 76.552 / 3.291 |             0.971 |          -2.308 | ok/ok  |
| `PDF`     | `read`    | `text` | `PDF.pdf`       |   78.942 / 79.567 / 1.520 |   75.480 / 76.557 / 3.032 |             0.956 |          -3.462 | ok/ok  |
| `PNG`     | `read`    | `json` | `PNG.png`       |   70.694 / 70.626 / 2.392 |   64.248 / 64.019 / 1.947 |             0.909 |          -6.446 | ok/ok  |
| `PNG`     | `read`    | `text` | `PNG.png`       |   70.749 / 71.116 / 1.419 |   63.342 / 65.186 / 2.616 |             0.895 |          -7.407 | ok/ok  |

## Long-Running Transports

| Operation | Output    | Scope             | ExifTool stdin med/avg/std ms | ExifModern stdin med/avg/std ms | ExifModern persistent server TCP request med/avg/std ms | ExifModern spawned exifc client request med/avg/std ms | Spawned client overhead vs persistent TCP ms | Stdin ratio | Persistent TCP ratio | Spawned client ratio | Output match                    |
| --------- | --------- | ----------------- | ----------------------------: | ------------------------------: | ------------------------------------------------------: | -----------------------------------------------------: | -------------------------------------------: | ----------: | -------------------: | -------------------- | ------------------------------- |
| `startup` | `version` | `process`         |                           n/a |                             n/a |                                   0.090 / 0.090 / 0.006 |                                  3.735 / 3.788 / 0.194 |                                        3.645 |             |                      |                      | n/a                             |
| `listgeo` | `text`    | `GeoNames >=100k` |     313.967 / 314.040 / 1.544 |       443.535 / 445.735 / 7.782 |                               386.301 / 390.374 / 8.429 |                              393.291 / 392.981 / 2.594 |                                        6.990 |       1.413 |                1.230 | 1.253                | exiftool=True; exifmodern=True  |
| `read`    | `text`    | `Canon.jpg`       |         5.661 / 5.688 / 0.320 |           6.460 / 6.576 / 0.223 |                                   7.280 / 7.323 / 0.339 |                                11.313 / 11.159 / 0.737 |                                        4.033 |       1.141 |                1.286 | 1.998                | exiftool=True; exifmodern=True  |
| `read`    | `json`    | `Canon.jpg`       |         5.601 / 5.698 / 0.179 |           7.000 / 7.129 / 0.403 |                                   7.894 / 7.885 / 0.253 |                                10.434 / 10.443 / 0.334 |                                        2.540 |       1.250 |                1.409 | 1.863                | exiftool=True; exifmodern=True  |
| `read`    | `text`    | `ExifTool.jpg`    |       11.772 / 11.877 / 0.507 |         11.043 / 11.059 / 0.380 |                                 11.367 / 11.327 / 0.245 |                                15.293 / 15.451 / 1.068 |                                        3.926 |       0.938 |                0.966 | 1.299                | exiftool=True; exifmodern=True  |
| `read`    | `json`    | `ExifTool.jpg`    |       13.198 / 13.184 / 0.378 |         12.088 / 12.209 / 0.566 |                                 13.043 / 13.178 / 0.605 |                                16.041 / 16.119 / 0.917 |                                        2.998 |       0.916 |                0.988 | 1.215                | exiftool=True; exifmodern=True  |
| `read`    | `text`    | `PNG.png`         |         1.548 / 1.593 / 0.208 |           1.264 / 1.282 / 0.115 |                                   1.595 / 1.622 / 0.192 |                                  4.920 / 4.992 / 0.393 |                                        3.325 |       0.817 |                1.030 | 3.178                | exiftool=True; exifmodern=True  |
| `read`    | `json`    | `PNG.png`         |         1.497 / 1.594 / 0.242 |           1.329 / 1.361 / 0.118 |                                   1.728 / 1.667 / 0.151 |                                  5.354 / 5.174 / 0.653 |                                        3.626 |       0.888 |                1.154 | 3.576                | exiftool=True; exifmodern=True  |
| `read`    | `text`    | `QuickTime.mov`   |         6.382 / 6.449 / 0.353 |           5.981 / 6.189 / 0.376 |                                   6.319 / 6.356 / 0.136 |                                12.037 / 11.814 / 0.781 |                                        5.718 |       0.937 |                0.990 | 1.886                | exiftool=False; exifmodern=True |
| `read`    | `json`    | `QuickTime.mov`   |         6.790 / 6.856 / 0.429 |           6.868 / 6.820 / 0.338 |                                   7.055 / 7.115 / 0.304 |                                11.598 / 11.493 / 0.495 |                                        4.543 |       1.011 |                1.039 | 1.708                | exiftool=False; exifmodern=True |
| `read`    | `text`    | `Nikon.nef`       |         8.968 / 8.893 / 0.394 |           7.382 / 7.407 / 0.102 |                                   7.834 / 7.814 / 0.175 |                                12.879 / 12.931 / 0.459 |                                        5.045 |       0.823 |                0.874 | 1.436                | exiftool=False; exifmodern=True |
| `read`    | `json`    | `Nikon.nef`       |         9.321 / 9.430 / 0.477 |           8.983 / 9.138 / 0.713 |                                   8.944 / 9.125 / 0.404 |                                12.429 / 12.839 / 0.733 |                                        3.485 |       0.964 |                0.960 | 1.333                | exiftool=False; exifmodern=True |
| `read`    | `text`    | `PDF.pdf`         |         5.122 / 5.141 / 0.092 |           4.694 / 4.743 / 0.233 |                                   4.626 / 4.664 / 0.351 |                                  7.981 / 8.257 / 0.634 |                                        3.355 |       0.916 |                0.903 | 1.558                | exiftool=True; exifmodern=True  |
| `read`    | `json`    | `PDF.pdf`         |         5.352 / 5.616 / 0.507 |           4.736 / 4.835 / 0.350 |                                   5.528 / 5.524 / 0.121 |                                  8.838 / 9.148 / 0.859 |                                        3.310 |       0.885 |                1.033 | 1.651                | exiftool=True; exifmodern=True  |

Interpretation:

- Ratio below `1.0` means ExifModern was faster for that scenario.
- Ratio above `1.0` means ExifTool was faster for that scenario.
- `Output match` compares cold stdout to persistent-stdin stdout for each tool after stripping the `{ready}` marker.
- Persistent-stdin measurements keep one server process alive per tool across all eligible scenarios.
- Persistent server TCP measurements keep one `exifmodern server` process and one client TCP connection alive across all eligible scenarios. This is the closest table column to server-side request processing plus JSON/TCP I/O.
- Server+spawned-exifc measurements keep one `exifmodern server` process alive but intentionally start a fresh Rust `exifc` client process per request. This includes client process launch, connect, request, reply, stdout/stderr forwarding, and process exit.
- The spawned `exifc` overhead column is the spawned-client median minus the persistent server TCP median for the same backend and scenario. It includes process launch, TCP connect, JSON framing, request/response I/O, and terminal stdout/stderr forwarding.

<!-- END GENERATED BENCHMARK RESULTS -->
