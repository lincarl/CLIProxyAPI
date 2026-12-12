import hashlib
from pathlib import Path
import shutil
import subprocess
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
BASE = "536af13ed5eac6386b7b77410eff6cbd3ae1ba61"
ADAPTER_SHA256 = "2cc5cc7398b7ef116014a5e8b2cb68dfd67b2ea62dd9e9a2e3afb7bf1db77d78"
BUILDER_SHA256 = "dd7e38897789d0f152bc93b575c402c361571f7dcc2aa43b0522071ae8c55784"
FILES = ("boat_candidate.py", "build_candidate.py", "lane.sh", "lane.Dockerfile", "runtime.Dockerfile", "netcheck.py")


def materialize():
    scratch = ROOT / "dev-temp"
    scratch.mkdir(mode=0o700, exist_ok=True)
    if scratch.is_symlink():
        raise ValueError("dev-temp must be a real directory")
    out = Path(tempfile.mkdtemp(prefix="catalog-8123-", dir=scratch))
    try:
        for name in FILES:
            data = subprocess.check_output(["git", "--no-replace-objects", "show", f"{BASE}:fork/weekly/{name}"], cwd=ROOT)
            (out / name).write_bytes(data)
        subprocess.run(["git", "apply", "--no-index", "--directory", out.relative_to(ROOT), HERE / "catalog.patch"],
                       cwd=ROOT, check=True)
        adapter = out / "boat_candidate.py"
        if hashlib.sha256(adapter.read_bytes()).hexdigest() != ADAPTER_SHA256:
            raise ValueError("unexpected one-off adapter")
        builder = out / "build_candidate.py"
        if hashlib.sha256(builder.read_bytes()).hexdigest() != BUILDER_SHA256:
            raise ValueError("unexpected one-off build_candidate.py")
        adapter.chmod(0o700)
        builder.chmod(0o700)
        return out
    except BaseException:
        shutil.rmtree(out)
        raise


if __name__ == "__main__":
    print(materialize())
