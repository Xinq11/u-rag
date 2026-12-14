"""Validate the release directory after building all three distributions."""

from pathlib import Path
from tarfile import open as open_tar
from zipfile import ZipFile

PACKAGES = {
    "u_rag": (
        "urag",
        {"client.py", "ann.py", "otel.py", "schema.sql", "hnsw.sql", "py.typed", "inference.py"},
    ),
    "u_rag_models": ("urag_models", {"models.json", "weights.py", "local.py", "sidecar.py", "int8.py"}),
    "u_rag_server": ("urag_server", {"api.py"}),
}


def verify(dist: Path):
    for project, (package, required) in PACKAGES.items():
        (wheel,) = dist.glob(f"{project}-[0-9]*.whl")
        (source,) = dist.glob(f"{project}-[0-9]*.tar.gz")
        with ZipFile(wheel) as archive, open_tar(source) as sdist:
            files = {p for p in archive.namelist() if ".dist-info/" not in p}
            expected = {f"{package}/{name}" for name in required}
            assert expected <= files, (wheel, expected - files)
            assert all(p.startswith(package + "/") for p in files), wheel
            sources = {p.partition("/")[2] for p in sdist.getnames()}
            assert all(f"src/{p}" in sources for p in files), source
            assert not any(
                p.endswith((".bin", ".safetensors", ".pt", ".onnx")) for p in files | sources
            )
            if project == "u_rag_models":
                assert any(p.endswith("/licenses/Apache-2.0.txt") for p in archive.namelist())
            print(f"{project} verified, {wheel.stat().st_size:,} bytes")


if __name__ == "__main__":
    verify(Path("dist"))
