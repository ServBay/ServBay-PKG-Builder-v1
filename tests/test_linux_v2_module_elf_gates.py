import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_elf64(
    e_machine,
    *,
    needed=(),
    rpath=None,
    runpath=None,
    verneeds=(),
):
    """Build a synthetic ELF64 LE binary with DT_NEEDED, DT_RPATH, DT_RUNPATH, and SHT_GNU_verneed."""
    strtab = bytearray(b"\x00")

    def add_str(value: str) -> int:
        off = len(strtab)
        strtab.extend(value.encode("utf-8") + b"\x00")
        return off

    verneed = bytearray()
    for grp_idx, (fname, tags) in enumerate(verneeds):
        file_off = add_str(fname)
        vn_next = 16 + 16 * len(tags) if grp_idx + 1 < len(verneeds) else 0
        verneed.extend(struct.pack("<HHIII", 1, len(tags), file_off, 16, vn_next))
        for t_idx, tag in enumerate(tags):
            tag_off = add_str(tag)
            vna_next = 16 if t_idx + 1 < len(tags) else 0
            verneed.extend(struct.pack("<IHHII", 0, 0, t_idx + 2, tag_off, vna_next))

    dynamic = bytearray()
    for lib in needed:
        dynamic.extend(struct.pack("<qQ", 1, add_str(lib)))  # DT_NEEDED
    if rpath is not None:
        dynamic.extend(struct.pack("<qQ", 15, add_str(rpath)))  # DT_RPATH
    if runpath is not None:
        dynamic.extend(struct.pack("<qQ", 29, add_str(runpath)))  # DT_RUNPATH
    dynamic.extend(struct.pack("<qQ", 0, 0))

    strtab_off = 64
    verneed_off = strtab_off + len(strtab)
    dynamic_off = verneed_off + len(verneed)
    shoff = dynamic_off + len(dynamic)

    ehdr = bytearray(64)
    ehdr[0:4] = b"\x7fELF"
    ehdr[4] = 2
    ehdr[5] = 1
    ehdr[6] = 1
    struct.pack_into(
        "<HHIQQQIHHHHHH",
        ehdr,
        16,
        3,
        e_machine,
        1,
        0,
        0,
        shoff,
        0,
        64,
        0,
        0,
        64,
        4,
        0,
    )

    def shdr(sh_type, off, size, link=0, info=0):
        return struct.pack("<IIQQQQIIQQ", 0, sh_type, 0, 0, off, size, link, info, 8, 0)

    sections = (
        shdr(0, 0, 0)
        + shdr(3, strtab_off, len(strtab))
        + shdr(0x6FFFFFFE, verneed_off, len(verneed), link=1, info=len(verneeds))
        + shdr(6, dynamic_off, len(dynamic), link=1)
    )
    return bytes(ehdr) + bytes(strtab) + bytes(verneed) + bytes(dynamic) + sections


class LinuxV2ModuleElfGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blp = _load("test_blp_mod_gates", "runtime-v2/linux/build_linux_pkg.py")

    def test_compute_module_rpath_php_and_postgresql_depths(self):
        php_rp = self.blp.compute_module_rpath(
            "php", "7.4", "lib/php/extensions/no-debug-non-zts-20190902/imagick.so"
        )
        self.assertEqual(
            php_rp,
            "$ORIGIN:"
            "$ORIGIN/../../../../../../common/lib:"
            "$ORIGIN/../../../../../../common/openssl/3.5/lib:"
            "$ORIGIN/../../../../../../../common/lib:"
            "$ORIGIN/../../../../../../../common/openssl/3.5/lib",
        )

        pg_bin_rp = self.blp.compute_module_rpath("postgresql", "18", "bin/pgsql2shp")
        self.assertEqual(
            pg_bin_rp,
            "$ORIGIN:"
            "$ORIGIN/../lib:"
            "$ORIGIN/../../../common/lib:"
            "$ORIGIN/../../../common/openssl/3.5/lib:"
            "$ORIGIN/../../../../common/lib:"
            "$ORIGIN/../../../../common/openssl/3.5/lib",
        )

        pg_lib_rp = self.blp.compute_module_rpath("postgresql", "18", "lib/postgis-3.so")
        self.assertEqual(
            pg_lib_rp,
            "$ORIGIN:"
            "$ORIGIN/../../../common/lib:"
            "$ORIGIN/../../../common/openssl/3.5/lib:"
            "$ORIGIN/../../../../common/lib:"
            "$ORIGIN/../../../../common/openssl/3.5/lib",
        )

    def test_verify_linux_module_elfs_accepts_valid_php_and_pg_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = root / "common"
            (common / "lib").mkdir(parents=True)
            (common / "openssl/3.5/lib").mkdir(parents=True)
            (common / "lib/libMagickWand-7.Q16HDRI.so.10").write_bytes(b"so")
            (common / "lib/libMagickCore-7.Q16HDRI.so.10").write_bytes(b"so")
            (common / "lib/libgeos_c.so.1").write_bytes(b"so")

            # Valid PHP extension
            php_stage = root / "php-stage"
            php_stage.mkdir()
            ext_dir = "lib/php/extensions/no-debug-non-zts-20190902"
            php_rp = self.blp.compute_module_rpath("php", "7.4", f"{ext_dir}/imagick.so")
            (php_stage / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libMagickWand-7.Q16HDRI.so.10", "libMagickCore-7.Q16HDRI.so.10", "libc.so.6"),
                    rpath=php_rp,
                    verneeds=(("libc.so.6", ("GLIBC_2.28",)),),
                )
            )
            self.blp.verify_linux_module_elfs(
                stage_dir=php_stage,
                host_type="php",
                host_series="7.4",
                host_version="7.4.33.2",
                arch="x86_64",
                runtime_common=common,
                extension_dir=ext_dir,
            )

            # Valid PostgreSQL extension (bin/pgsql2shp needs host ../lib/libpq.so.5)
            pg_host = root / "pg-host"
            (pg_host / "lib").mkdir(parents=True)
            (pg_host / "lib/libpq.so.5").write_bytes(b"so")
            pg_stage = root / "pg-stage"
            (pg_stage / "bin").mkdir(parents=True)
            (pg_stage / "lib").mkdir(parents=True)
            (pg_stage / "bin/pgsql2shp").write_bytes(
                _make_elf64(
                    0xB7,
                    needed=("libpq.so.5", "libgeos_c.so.1", "libc.so.6"),
                    rpath=self.blp.compute_module_rpath("postgresql", "18", "bin/pgsql2shp"),
                    verneeds=(("libc.so.6", ("GLIBC_2.17",)),),
                )
            )
            (pg_stage / "lib/postgis-3.so").write_bytes(
                _make_elf64(
                    0xB7,
                    needed=("libgeos_c.so.1", "libstdc++.so.6", "libc.so.6"),
                    rpath=self.blp.compute_module_rpath("postgresql", "18", "lib/postgis-3.so"),
                    verneeds=(("libstdc++.so.6", ("GLIBCXX_3.4.25",)),),
                )
            )
            self.blp.verify_linux_module_elfs(
                stage_dir=pg_stage,
                host_type="postgresql",
                host_series="18",
                host_version="18.7",
                arch="arm64",
                runtime_common=common,
                host_prefix=pg_host,
            )

    def test_verify_linux_module_elfs_rejects_all_known_failure_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = root / "common"
            (common / "lib").mkdir(parents=True)
            (common / "lib/libMagickWand-7.Q16HDRI.so.10").write_bytes(b"so")
            ext_dir = "lib/php/extensions/no-debug-non-zts-20190902"
            good_php_rp = self.blp.compute_module_rpath("php", "7.4", f"{ext_dir}/imagick.so")

            # 1) Old 5-level PHP RPATH (off by one!)
            s1 = root / "s1"
            s1.mkdir()
            (s1 / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libMagickWand-7.Q16HDRI.so.10", "libc.so.6"),
                    rpath="$ORIGIN:$ORIGIN/../../../../../common/lib",
                )
            )
            with self.assertRaisesRegex(ValueError, "does not reach /opt/servbay/package/common/lib"):
                self.blp.verify_linux_module_elfs(
                    stage_dir=s1, host_type="php", host_series="7.4", host_version="7.4.33.2",
                    arch="x86_64", runtime_common=common, extension_dir=ext_dir,
                )

            # 2) Unbundled host library (libgomp.so.1 / libpam.so.0)
            s2 = root / "s2"
            s2.mkdir()
            (s2 / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libgomp.so.1", "libMagickWand-7.Q16HDRI.so.10", "libc.so.6"),
                    rpath=good_php_rp,
                )
            )
            with self.assertRaisesRegex(ValueError, "libgomp.so.1"):
                self.blp.verify_linux_module_elfs(
                    stage_dir=s2, host_type="php", host_series="7.4", host_version="7.4.33.2",
                    arch="x86_64", runtime_common=common, extension_dir=ext_dir,
                )

            # 3) DT_RUNPATH instead of DT_RPATH
            s3 = root / "s3"
            s3.mkdir()
            (s3 / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libMagickWand-7.Q16HDRI.so.10",),
                    runpath=good_php_rp,
                )
            )
            with self.assertRaisesRegex(ValueError, "DT_RUNPATH instead of DT_RPATH"):
                self.blp.verify_linux_module_elfs(
                    stage_dir=s3, host_type="php", host_series="7.4", host_version="7.4.33.2",
                    arch="x86_64", runtime_common=common, extension_dir=ext_dir,
                )

            # 4) Missing nested (7-level) RPATH entry
            s4 = root / "s4"
            s4.mkdir()
            (s4 / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libMagickWand-7.Q16HDRI.so.10",),
                    rpath="$ORIGIN:$ORIGIN/../../../../../../common/lib",
                )
            )
            with self.assertRaisesRegex(ValueError, r"\(nested\)"):
                self.blp.verify_linux_module_elfs(
                    stage_dir=s4, host_type="php", host_series="7.4", host_version="7.4.33.2",
                    arch="x86_64", runtime_common=common, extension_dir=ext_dir,
                )

            # 5) GLIBCXX > 3.4.25
            s5 = root / "s5"
            s5.mkdir()
            (s5 / "imagick.so").write_bytes(
                _make_elf64(
                    0x3E,
                    needed=("libstdc++.so.6",),
                    rpath=good_php_rp,
                    verneeds=(("libstdc++.so.6", ("GLIBCXX_3.4.30",)),),
                )
            )
            with self.assertRaisesRegex(ValueError, "GLIBCXX_3.4.30"):
                self.blp.verify_linux_module_elfs(
                    stage_dir=s5, host_type="php", host_series="7.4", host_version="7.4.33.2",
                    arch="x86_64", runtime_common=common, extension_dir=ext_dir,
                )

    def test_module_workflow_hardening_invariants(self):
        wf = (ROOT / ".github/workflows/build-linux-v2-modules.yml").read_text(encoding="utf-8")
        self.assertNotIn("pam-devel", wf)
        self.assertIn("ac_cv_func_omp_pause_resource_all=no", wf)
        self.assertIn("ac_cv_lib_pam_pam_start=no", wf)
        self.assertIn("--relocate-module", wf)
        self.assertIn("verify_linux_module_elfs(", wf)
        self.assertNotIn('patchelf --force-rpath --set-rpath "\\$ORIGIN:\\$ORIGIN/../../../../../common/lib', wf)
        self.assertNotIn("patchelf --force-rpath --set-rpath \"\\$ORIGIN:\\$ORIGIN/${rel}/lib:\\$ORIGIN/${rel}/openssl/3.5/lib\" \"$f\" || true", wf)
        self.assertIn('grep -q "<limits.h>" postgis/gserialized_typmod.c', wf)


if __name__ == "__main__":
    unittest.main()
