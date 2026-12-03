"""Install a checksum-pinned official Trivy release outside the repository."""

import argparse
import hashlib
import platform
import shutil
import stat
import tarfile
import tempfile
import urllib.request
from pathlib import Path

VERSION = "0.76.2"
ASSETS = {
    ("Linux", "x86_64"): ("Linux-64bit", "bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf"),
    ("Linux", "aarch64"): ("Linux-ARM64", "ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3"),
    ("Darwin", "arm64"): ("macOS-ARM64", "ae7ea358326960406b703c77b2ac490190797d80b306b5b50c2a27221da0a5b8"),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bin_dir", type=Path)
    args = parser.parse_args()
    asset = ASSETS.get((platform.system(), platform.machine()))
    if asset is None:
        parser.error("unsupported scanner runner")
    system, expected = asset
    package = f"trivy_{VERSION}_{system}.tar.gz"
    url = f"https://github.com/aquasecurity/trivy/releases/download/v{VERSION}/{package}"
    args.bin_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.bin_dir) as directory:
        archive_path = Path(directory) / package
        with urllib.request.urlopen(url, timeout=60) as response, archive_path.open("wb") as target:
            limit = 160 * 1024**2
            digest = hashlib.sha256()
            while chunk := response.read(1024**2):
                limit -= len(chunk)
                if limit < 0:
                    parser.error("scanner download exceeded expected bounds")
                target.write(chunk)
                digest.update(chunk)
        if digest.hexdigest() != expected:
            parser.error("scanner release checksum did not match")
        executable = Path(directory) / "trivy"
        with tarfile.open(archive_path) as bundle:
            member = bundle.getmember("trivy")
            if not member.isfile() or not 0 < member.size <= 180 * 1024**2:
                parser.error("scanner executable has invalid archive metadata")
            with bundle.extractfile(member) as source, executable.open("xb") as target:
                shutil.copyfileobj(source, target)
        executable.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        executable.replace(args.bin_dir / "trivy")
    print(f"Installed checksum-pinned Trivy {VERSION}")


if __name__ == "__main__":
    main()
