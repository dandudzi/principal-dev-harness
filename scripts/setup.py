from database import apply_migrations


def setup() -> None:
    apply_migrations()


if __name__ == "__main__":
    setup()
