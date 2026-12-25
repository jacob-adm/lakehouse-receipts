# Contributing

## Tests

```sh
python3 -m pip install pytest
python3 -m unittest discover -s tests
```

The tool needs no package. Without pytest, the tests of the `test` command are skipped.

The tests start the real command. Only the Databricks CLI is replaced, by a program that replays
answers, among them a recorded run and the recorded history of its tables. For the `test` command it
runs the uploaded project here, with the real pytest. No network is used.

## Changes

- Keep to the standard library.
- Send only reads, except in `testing.py` and in `deploy`. The tests fail on any other request.
- A write that cannot be classified or traced must never count as repeatable.
- Change [Commands](docs/commands.md) in the same commit as the behaviour it describes.
