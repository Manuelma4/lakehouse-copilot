"""Replace a public JSON asset only after writing it completely."""

from pathlib import Path
from tempfile import TemporaryDirectory


def write_public_asset(output, content: str) -> None:
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.is_symlink():
        raise ValueError("Public asset destination is a symbolic link")
    output = output.parent.resolve() / output.name
    with TemporaryDirectory(prefix=".public-export-", dir=output.parent) as stage:
        temporary = Path(stage) / output.name
        temporary.write_text(content, encoding="utf-8", newline="\n")
        if output.is_file():
            temporary.chmod(output.stat().st_mode & 0o777)
        temporary.replace(output)
