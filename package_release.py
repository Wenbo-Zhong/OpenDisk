"""Bundle the two standalone Windows binaries with the user guide."""

from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED
import tomllib
from importlib.metadata import distribution

from opendisk import smartmontools


def main():
    smartmontools.verify(packaging=True)
    root = Path(__file__).resolve().parent
    version = tomllib.loads((root / "pyproject.toml").read_text("utf8"))["project"][
        "version"
    ]
    dist = root / "dist"
    archive = dist / f"OpenDisk-{version}-win-x64.zip"
    files = [
        "dist/OpenDisk.exe",
        "dist/OpenDisk-MCP.exe",
        "LICENSE",
        "README.md",
        "docs/interface.png",
    ]
    with ZipFile(archive, "w", compression=ZIP_DEFLATED, compresslevel=1) as z:
        for name in tuple(files):
            z.write(root / name, name)
        for name in [*smartmontools.DISTRIBUTION, "NOTICE.md"]:
            folder = (
                "sources" if name == smartmontools.SOURCE else "licenses/smartmontools"
            )
            target = f"{folder}/{name}"
            z.write(smartmontools.ROOT / name, target)
            files.append(target)
        for project in (
            "mcp",
            "wxPython",
            "Pillow",
            "pyfatfs",
            "pytsk3",
            "dissect.util",
            "dissect.cstruct",
            "dissect.ntfs",
            "dissect.fat",
        ):
            package = distribution(project)
            for item in package.files:
                if "licenses" in item.parts or item.name == "LICENSE":
                    target = f"licenses/{project}/" + "/".join(item.parts[1:])
                    z.write(package.locate_file(item), target)
                    files.append(target)
    with ZipFile(archive) as z:
        if z.testzip() is not None or z.namelist() != files:
            raise RuntimeError("Release archive verification failed")
    print(archive)


if __name__ == "__main__":
    main()
