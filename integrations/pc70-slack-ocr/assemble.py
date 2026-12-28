"""Assemble the PC70 receiver source from a pinned Client commit and the Server overlay."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import subprocess

ROOT = Path(__file__).resolve().parent


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), *args], stderr=subprocess.PIPE,
    )


def checked_relative(value):
    path = PurePosixPath(value)
    if (path.is_absolute() or not path.parts or path.as_posix() != value
            or "\\" in value or ":" in value
            or any(part in (".", "..") for part in path.parts)):
        raise ValueError("Invalid receiver source path")
    return path


def normalize(payload, profile):
    if profile == "exact":
        return payload
    lf = payload.replace(b"\r\n", b"\n")
    if profile == "lf":
        return lf
    if profile == "crlf":
        return lf.replace(b"\n", b"\r\n")
    raise ValueError("Unknown source normalization")


def assemble(client_repo, output):
    manifest = json.loads((ROOT / "source-manifest.json").read_bytes())
    base = manifest["clientBase"]
    if git(client_repo, "rev-parse", f"{base}^{{commit}}").decode().strip() != base:
        raise ValueError("Client repository does not contain the reviewed commit")
    staged = {}
    used = set()
    for record in manifest["files"]:
        path = checked_relative(record["path"])
        folded = path.as_posix().casefold()
        if folded in used:
            raise ValueError(f"Duplicate entry: {path}")
        used.add(folded)
        if record["origin"] == "overlay":
            data = (ROOT / "overlay" / path).read_bytes()
        elif record["origin"] == "client":
            source = git(client_repo, "cat-file", "blob", f"{base}:{path}")
            data = normalize(source, record["eol"])
        else:
            raise ValueError(f"Unknown source origin: {path}")
        if hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise ValueError(f"Source hash mismatch: {path}")
        staged[path] = data

    for name in ("PC70.ReceiverTests.csproj", "Program.cs"):
        staged[PurePosixPath("dotnet/PC70ReceiverFixture") / name] = (
            ROOT / "tests" / name
        ).read_bytes()

    # Only create a new root. This never edits the Client checkout or an installation.
    output.mkdir()
    for relative, payload in staged.items():
        path = output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(payload)
    print(f"Verified {len(manifest['files'])} sources against Client {base}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    client_repo = args.client_repo.resolve(strict=True)
    output = args.output.absolute()
    if output.exists() or output.is_symlink():
        parser.error("Supply a new output directory")
    try:
        assemble(client_repo, output)
    except subprocess.CalledProcessError as error:
        parser.exit(1, f"Git input could not be verified (exit {error.returncode}).\n")


if __name__ == "__main__":
    main()
