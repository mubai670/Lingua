import hashlib
import importlib.util
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "setup-argos.py"
SPEC = importlib.util.spec_from_file_location("setup_argos", SCRIPT)
setup_argos = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup_argos)


class ArgosSetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def archive(self, path, *, extra_name=None, symlink=False):
        with zipfile.ZipFile(path, "w") as package:
            for name in setup_argos.MODEL_FILES:
                member = f"{setup_argos.MODEL_ROOT}/{name}"
                if symlink and name == "model/model.bin":
                    entry = zipfile.ZipInfo(member)
                    entry.create_system = 3
                    entry.external_attr = (stat.S_IFLNK | 0o777) << 16
                    package.writestr(entry, "../unrelated")
                else:
                    package.writestr(member, f"fixture:{name}")
            if extra_name is not None:
                package.writestr(extra_name, "unexpected data")

    def test_archive_rejects_paths_outside_the_expected_tree(self):
        root = setup_argos.MODEL_ROOT
        for index, member in enumerate(("../escape", "/escape", f"{root}/../escape", f"{root}\\escape")):
            with self.subTest(member=member):
                archive = self.folder / f"fixture-{index}.zip"
                destination = self.folder / f"output-{index}"
                self.archive(archive, extra_name=member)
                with self.assertRaises(setup_argos.SetupError):
                    setup_argos.extract_model(archive, destination)
                self.assertFalse(destination.exists())
        self.assertFalse((self.folder / "escape").exists())

    def test_archive_rejects_symbolic_link_in_place_of_model(self):
        archive = self.folder / "fixture.zip"
        destination = self.folder / "output"
        self.archive(archive, symlink=True)

        with self.assertRaises(setup_argos.SetupError):
            setup_argos.extract_model(archive, destination)

        model = destination / "model" / "model.bin"
        self.assertFalse(model.exists())
        self.assertFalse(model.is_symlink())

    def test_checksum_failure_stops_setup_before_installing_dependencies(self):
        archive = self.folder / "fixture.zip"
        self.archive(archive)
        data = self.folder / "data"
        with patch.object(setup_argos, "MODEL_BYTES", archive.stat().st_size), patch.object(
            setup_argos, "install_python"
        ) as install_python, patch.object(setup_argos, "download_model") as download:
            with self.assertRaisesRegex(setup_argos.SetupError, "SHA-256"):
                setup_argos.setup(data, archive=archive)

        install_python.assert_not_called()
        download.assert_not_called()
        self.assertEqual(list((data / "model").iterdir()), [])
        self.assertEqual(list(data.glob(".setup-argos-*")), [])

    def test_publication_does_not_replace_an_existing_empty_directory(self):
        source = self.folder / "staged"
        destination = self.folder / "existing"
        source.mkdir()
        destination.mkdir()
        (source / "model.bin").write_bytes(b"fixture")

        with self.assertRaises(FileExistsError):
            setup_argos.publish_directory(source, destination)

        self.assertEqual(list(destination.iterdir()), [])
        self.assertEqual((source / "model.bin").read_bytes(), b"fixture")

    def test_failed_verification_preserves_existing_runtime_and_leaves_no_model(self):
        data = self.folder / "data"
        runtime = data / "python"
        runtime.mkdir(parents=True)
        sentinel = runtime / "existing-runtime"
        sentinel.write_bytes(b"user data")
        archive = self.folder / "fixture.zip"
        self.archive(archive)

        with patch.multiple(
            setup_argos, MODEL_BYTES=archive.stat().st_size,
            MODEL_SHA256=hashlib.sha256(archive.read_bytes()).hexdigest(),
        ), patch.object(setup_argos, "install_python") as install_python, patch.object(
            setup_argos, "verify_installation", side_effect=subprocess.CalledProcessError(1, "verify")
        ):
            with self.assertRaises(subprocess.CalledProcessError):
                setup_argos.setup(data, archive=archive)

        install_python.assert_not_called()
        self.assertEqual(list(runtime.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"user data")
        self.assertFalse((data / "model" / setup_argos.MODEL_ROOT).exists())
        self.assertEqual(list(data.glob(".setup-argos-*")), [])


if __name__ == "__main__":
    unittest.main()
