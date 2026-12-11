"""Personal conversational AI hub. The core has no dependency on Discord."""


def main() -> None:
    from .cli import main as cli_main

    cli_main()
