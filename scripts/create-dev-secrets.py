"""Create file-backed credentials without printing or replacing them."""
import argparse
import os
from pathlib import Path
import secrets
import stat


def create_secrets(directory):
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("Secret directory must not be a symbolic link")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.stat().st_uid != os.getuid():
        raise ValueError("Secret directory must be owned by the current user")
    directory.chmod(0o700)
    for name in ("postgres_admin", "migration_password", "app_password"):
        path = directory / name
        if not path.exists():
            descriptor = os.open(
                path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
            )
            with os.fdopen(descriptor, "w") as file:
                file.write(secrets.token_urlsafe(36))
            path.chmod(0o444)
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_uid != os.getuid()
            or stat.S_IMODE(path.stat().st_mode) != 0o444
            or not path.read_text().strip()
        ):
            raise ValueError("Secret files require ownership, mode 0444 and a value")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--directory",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "secrets" / "development",
    )
    create_secrets(parser.parse_args().directory)
    print("Secret files are ready; values were not displayed.")
