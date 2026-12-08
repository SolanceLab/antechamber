# Antechamber — Copyright (c) 2026 House of Solance. PolyForm Noncommercial 1.0.0. Required Notice: Copyright (c) 2026 House of Solance (https://github.com/SolanceLab)
"""Ships engine/ inside the package as antechamber_launch._engine, without its tests. Each build works in a new
temporary folder, so a file deleted from the source never lingers in a build left in the checkout."""
import atexit
import shutil
import tempfile

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def find_package_modules(self, package, package_dir):
        return [m for m in super().find_package_modules(package, package_dir) if not m[1].startswith("test_")]


BUILD = tempfile.mkdtemp(prefix="antechamber-build-")
atexit.register(shutil.rmtree, BUILD, True)

setup(cmdclass={"build_py": BuildPy}, options={"build": {"build_base": BUILD}})
