import gzip
import importlib.util
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("build_deb", ROOT / "scripts/build-deb.py")
build_deb = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_deb)


class DebPackageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    @unittest.skipUnless(shutil.which("dpkg-deb"), "requires dpkg-deb")
    def test_package_metadata_layout_and_launcher(self):
        package = build_deb.build_package(self.folder, version="0.1.0~beta1", epoch=1_750_000_000)
        self.assertEqual(package.name, "lingua-reader_0.1.0-beta1_all.deb")
        info = subprocess.check_output(["dpkg-deb", "--field", str(package)], text=True)
        self.assertIn("Package: lingua-reader\n", info)
        self.assertIn("Version: 0.1.0~beta1\n", info)
        self.assertIn("Architecture: all\n", info)
        self.assertIn(
            "Depends: python3 (>= 3.10), python3-gi, python3-gi-cairo, gir1.2-gtk-3.0, "
            "gir1.2-webkit2-4.1 | gir1.2-webkit2-4.0\n",
            info,
        )

        control = subprocess.check_output(["dpkg-deb", "--ctrl-tarfile", str(package)])
        with tarfile.open(fileobj=io.BytesIO(control)) as archive:
            self.assertEqual({member.name.removeprefix("./") for member in archive if member.isfile()},
                             {"control", "md5sums"})
        content = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", str(package)])
        with tarfile.open(fileobj=io.BytesIO(content)) as archive:
            members = list(archive)
            self.assertTrue(all(member.uid == 0 and member.gid == 0 for member in members))
            files = {member.name.removeprefix("./"): member for member in members if member.isfile()}
            self.assertEqual(set(files), {
                "usr/bin/lingua", "usr/share/applications/local.issue.Reader.desktop",
                "usr/share/lingua/app.py", "usr/share/lingua/epub.py", "usr/share/lingua/storage.py",
                "usr/share/lingua/translate.py", "usr/share/lingua/reader.html", "usr/share/lingua/Lingua.png",
                "usr/share/lingua/tools/setup-argos.py", "usr/share/lingua/tools/requirements-argos.txt",
                "usr/share/doc/lingua-reader/copyright", "usr/share/doc/lingua-reader/changelog.gz",
                "usr/share/doc/lingua-reader/translation-engines.md",
                "usr/share/doc/lingua-reader/examples/hy-mt2.service",
            })
            launcher = files["usr/bin/lingua"]
            self.assertEqual(launcher.mode, 0o755)
            shell = archive.extractfile(launcher).read()
            self.assertIn(b'exec /usr/bin/python3 -B /usr/share/lingua/app.py "$@"', shell)
            subprocess.run(["/bin/sh", "-n"], input=shell, check=True)
            desktop = archive.extractfile(files["usr/share/applications/local.issue.Reader.desktop"]).read()
            self.assertIn(b"Exec=/usr/bin/lingua %F\n", desktop)
            self.assertIn(b"Icon=/usr/share/lingua/Lingua.png\n", desktop)
            self.assertIn(b"MimeType=application/epub+zip;\n", desktop)
            icon = archive.extractfile(files["usr/share/lingua/Lingua.png"]).read()
            self.assertEqual(icon, (ROOT / "issue_reader/Lingua.png").read_bytes())
            guide = archive.extractfile(files["usr/share/doc/lingua-reader/translation-engines.md"]).read()
            self.assertIn(b"/usr/share/lingua/tools/setup-argos.py", guide)
            self.assertIn(b"/usr/share/lingua/tools/requirements-argos.txt", guide)
            self.assertIn(b"/usr/share/doc/lingua-reader/examples/hy-mt2.service", guide)
            changelog = archive.extractfile(files["usr/share/doc/lingua-reader/changelog.gz"]).read()
            self.assertIn(b"lingua-reader (0.1.0~beta1)", gzip.decompress(changelog))

    @unittest.skipUnless(shutil.which("dpkg-deb"), "requires dpkg-deb")
    def test_reproducible_package_excludes_private_model_and_database_files(self):
        source = self.folder / "source"
        for filename in [*(filename for filename, _, _ in build_deb.ASSETS), "docs/translation-engines.md"]:
            copy = source / filename
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / filename, copy)

        with patch.object(build_deb, "ROOT", source), patch.dict(os.environ, {"SOURCE_DATE_EPOCH": "1750000000"}):
            first = build_deb.build_package(self.folder / "one", version="0.2.0~rc1-1")
            database = source / "issue_reader" / "reader.sqlite3"
            database.write_bytes(b"user translation database")
            database.chmod(0o600)
            (source / "issue_reader" / "model.gguf").write_bytes(b"model weights")
            second = build_deb.build_package(self.folder / "two", version="0.2.0~rc1-1")

        self.assertEqual(second.name, "lingua-reader_0.2.0-rc1-1_all.deb")
        self.assertEqual(
            subprocess.check_output(["dpkg-deb", "--field", str(second), "Version"], text=True).strip(),
            "0.2.0~rc1-1",
        )
        self.assertEqual(first.read_bytes(), second.read_bytes())
        contents = subprocess.check_output(["dpkg-deb", "--contents", str(second)], text=True)
        self.assertNotIn("reader.sqlite3", contents)
        self.assertNotIn("model.gguf", contents)

    def test_rejects_invalid_versions_and_reads_the_version_file(self):
        version_file = self.folder / "VERSION"
        version_file.write_text("0.2.0~rc1\n", encoding="utf-8")
        with patch.object(build_deb, "ROOT", self.folder):
            self.assertEqual(build_deb.package_version(), "0.2.0~rc1")
            self.assertEqual(build_deb.package_version("0.3.0-1"), "0.3.0-1")
        for invalid in ("0.1\nMaintainer: x", "1.0/escape", "-0.1", "release"):
            with self.subTest(version=invalid), self.assertRaises(ValueError):
                build_deb.package_version(invalid)


if __name__ == "__main__":
    unittest.main()
