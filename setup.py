from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildWithDashboard(build_py):
    def run(self):
        super().run()
        target = Path(self.build_lib) / "super_agent" / "web" / "index.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path(__file__).parent / "web" / "index.html", target)
        shutil.copyfile(Path(__file__).parent / "web" / "preview.html", target.with_name("preview.html"))


setup(cmdclass={"build_py": BuildWithDashboard})
