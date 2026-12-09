"""Put the pinned Chart.js into the package, which serves it to the dashboard.

    uv run python scripts/fetch_chartjs.py   # once, before running the app locally

Downloads chart.js from the npm registry, checks the tarball against the pinned
integrity hash, and writes its dist/chart.umd.min.js to
src/toggl_insights/static/ (git-ignored). The Dockerfile runs it before
building the package. Renovate moves the version and the integrity together
(the custom manager in renovate.json): npm dates its releases, so an update
waits out the usual age gate.
"""

import base64
import hashlib
import io
import tarfile
import urllib.request
from pathlib import Path

# renovate: datasource=npm depName=chart.js
CHARTJS_VERSION = "4.6.2"
CHARTJS_INTEGRITY = "sha512-xachB+pPHjp0syJi7llUBA1w3kMYl6NF3o7eVrvjnWCT+IB2zMaF2pX5UYDiwbbfsioFEIRnAjreNOMsGj5TIA=="

MEMBER = "package/dist/chart.umd.min.js"
TARGET = Path(__file__).resolve().parent.parent / "src" / "toggl_insights" / "static" / "chart.umd.min.js"


def main() -> None:
    url = f"https://registry.npmjs.org/chart.js/-/chart.js-{CHARTJS_VERSION}.tgz"
    with urllib.request.urlopen(url, timeout=60) as response:  # nosec B310: a fixed https URL
        tarball = response.read()
    algorithm, _, expected = CHARTJS_INTEGRITY.partition("-")
    actual = base64.b64encode(hashlib.new(algorithm, tarball).digest()).decode()
    if actual != expected:
        raise SystemExit(f"chart.js {CHARTJS_VERSION}: tarball integrity {algorithm}-{actual} != {CHARTJS_INTEGRITY}")
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        member = archive.extractfile(MEMBER)
        if member is None:
            raise SystemExit(f"chart.js {CHARTJS_VERSION}: no {MEMBER} in the tarball")
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        TARGET.write_bytes(member.read())
    print(f"chart.js {CHARTJS_VERSION} -> {TARGET}")


if __name__ == "__main__":
    main()
