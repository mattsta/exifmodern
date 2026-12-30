# exifc

`exifc` runs commands of ExifModern through a server that is already running. It is a small Rust program, which
starts faster than Python. This document describes how to build and use it. Its purpose is to help
programs that call a command for each file, and that cannot use the Python API.

`exifc` connects to `exifmodern server`, sends its arguments, prints the output of the command, and ends with the
exit status of the command. It does not start the server.

## Building

You need Rust with `cargo`. In the root folder of the repository:

```sh
cargo install --path tools/exifmodern_rust_client
```

This puts `exifc` into the folder `~/.cargo/bin`, which has to be in your `PATH`. The installer of Rust adds it.

## Usage

```text
exifc (--port PORT [--host HOST] | --unix-socket PATH) [--timeout-ms MS] -- [EXIFMODERN_ARGS...]
```

| Option               | Default     | Meaning                                                               |
| -------------------- | ----------- | --------------------------------------------------------------------- |
| `--port PORT`        |             | the TCP port of the server. This or `--unix-socket` is required       |
| `--host HOST`        | `127.0.0.1` | its address, as numbers. Names such as `localhost` are not accepted   |
| `--unix-socket PATH` |             | the Unix socket of the server, on systems that have them              |
| `--timeout-ms MS`    | 30000       | how long to wait for the connection and for each part of the response |
| `--`                 |             | everything after it goes to ExifModern                                |

Start the server once, then send commands:

```console
$ exifmodern server --port 8765
{"protocol":"exifmodern-jsonl-v1","host":"127.0.0.1","port":8765}
```

```console
$ exifc --port 8765 -- -j -Make /home/me/photo.jpg
[{
  "SourceFile": "/home/me/photo.jpg",
  "Make": "FUJIFILM"
}]
$ exifc --port 8765 -- write --delete GPS:All -o /home/me/public.jpg /home/me/photo.jpg
{
  "changed_paths": [
    "/home/me/public.jpg"
  ],
  "diagnostics": [],
  "status": "ok"
}
```

The same with a Unix socket:

```sh
exifmodern server --unix-socket /tmp/exifmodern.sock
exifc --unix-socket /tmp/exifmodern.sock -- -s3 -Make /home/me/photo.jpg
```

The path of a Unix socket can only have about 100 characters. A socket that exists at this path is
replaced when the server starts, also if another server uses it. If another kind of file is there, the server ends with an
error.

## Exit status and errors

The exit status is that of the command. It is 2 as well if `exifc` itself fails, for example because no server is
running. The message is then printed to standard error:

```console
$ exifc --port 1 -- -ver
failed to connect to 127.0.0.1:1: Connection refused (os error 61)
```

`exifc --help` prints the usage to standard error, also with status 2.

## Limits

- Use absolute paths. Relative paths refer to the folder in which the server was started, not to that of
  `exifc`.
- Commands run one after the other, also those of several clients.
- `exifc` does not pass its standard input on. Do not use `-` as a file name, `-@ -` or `-stay_open`.
- Output is printed when the command has ended. More than 8 MB of output is an error, unless the server was started
  with a larger `--max-response-bytes`.
