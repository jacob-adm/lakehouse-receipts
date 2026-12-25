# Contributing

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests start the real command. Only the Databricks CLI is replaced, by a program that replays
answers, among them a recorded run and the recorded history of its tables. No network is used.

## Changes

- Keep to the standard library.
- Send only reads. The tests fail on any other request.
- A write that cannot be classified or traced must never count as repeatable.
- Change [Commands](docs/commands.md) in the same commit as the behaviour it describes.
