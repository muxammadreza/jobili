from __future__ import annotations


def main() -> None:
    from jobili.app import run
    from jobili.config import settings
    from jobili.log_setup import configure_logging

    settings.validate_runtime()
    configure_logging()
    run()


if __name__ == "__main__":
    main()
