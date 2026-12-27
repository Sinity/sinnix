"""One error type whose message is meant for the person running the command."""


class MediaError(Exception):
    def __init__(self, message: str, *, hint: str = "") -> None:
        super().__init__(f"{message}\n{hint}" if hint else message)
