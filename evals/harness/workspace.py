"""A throwaway copy of the parts of the repo an agent works in, for one eval trial.

Generic: it copies directories, rewrites text in them, seeds files and fingerprints folders. What goes in it is up
to each agent's eval setup (see evals/sourcing/world.py). It always lives outside the real repo, so nothing an agent
does in an eval can touch real data or config.
"""
import hashlib
import shutil
import tempfile
from pathlib import Path

from agents.common import REPO_ROOT

IGNORED = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store")


class Workspace:
    def __init__(self, prefix="eval-ws-"):
        # resolve(): on macOS the temp dir is under a symlink (/var -> /private/var), and the guards compare real paths
        self.root = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
        if self.root.is_relative_to(REPO_ROOT) or REPO_ROOT.is_relative_to(self.root):
            raise RuntimeError(f"Temp dir {self.root} overlaps the repo {REPO_ROOT}")

    def copy_from_repo(self, rel_dir, replacements=None):
        """Copy a repo directory into the workspace, replacing text in every text file (e.g. live URL -> fixture URL)."""
        target = self.root / rel_dir
        shutil.copytree(REPO_ROOT / rel_dir, target, ignore=IGNORED)
        for path in target.rglob("*"):
            if not path.is_file() or not replacements:
                continue
            try:
                text = path.read_text()
            except UnicodeDecodeError:
                continue  # not a text file
            new_text = text
            for old, new in replacements.items():
                new_text = new_text.replace(old, new)
            if new_text != text:
                path.write_text(new_text)
        return target

    def seed(self, rel_dir, files):
        """Create rel_dir with the given {file name: bytes}. An empty dict makes an empty directory."""
        target = self.root / rel_dir
        target.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (target / name).write_bytes(data)
        return target

    def snapshot(self, rel_dir):
        """{relative path: SHA-1} of every file under rel_dir, to diff before and after a run."""
        base = self.root / rel_dir
        return {str(p.relative_to(base)): hashlib.sha1(p.read_bytes()).hexdigest()
                for p in sorted(base.rglob("*")) if p.is_file()}

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)
