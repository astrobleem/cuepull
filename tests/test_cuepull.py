import hashlib
import io
import json
import os
import queue
import stat
import subprocess
import sys
import time
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

# Ready source bundles include an independent, replaceable parser copy.
bundled_parser = Path(__file__).resolve().parents[1] / "dependencies"
if bundled_parser.is_dir():
    sys.path.insert(0, str(bundled_parser))

import pycdlib
from cuepull.core import (AmbiguousImageError, CuePullError, Disc, NameAllocator,
    SectorStream, SYNC, Track, TrackSelectionError, descriptor, extract, frames, normalized_name,
    parse_cue, safe_output, verify)
from cuepull.core import is_link


def make_iso(payload=b"Hello CD image!\n", joliet=False, symlink=False, duplicate_pvd=False):
    iso = pycdlib.PyCdlib()
    options = {"interchange_level": 3, "vol_ident": "SYNTHETIC"}
    if joliet:
        options["joliet"] = 3
    if symlink:
        options["rock_ridge"] = "1.09"
    iso.new(**options)
    if duplicate_pvd:
        iso.duplicate_pvd()
    kwargs = {"iso_path": "/HELLO.TXT;1"}
    if joliet:
        kwargs["joliet_path"] = "/Hello.txt"
    if symlink:
        kwargs["rr_name"] = "hello.txt"
    iso.add_fp(io.BytesIO(payload), len(payload), **kwargs)
    if symlink:
        iso.add_symlink(symlink_path="/LINK.;1", rr_symlink_name="link", rr_path="hello.txt")
    output = io.BytesIO()
    iso.write_fp(output)
    iso.close()
    return output.getvalue()


def wrap(data, mode):
    if mode == "MODE1/2048":
        return data
    result = bytearray()
    for at in range(0, len(data), 2048):
        payload = data[at:at + 2048].ljust(2048, b"\0")
        if mode == "MODE1/2352":
            result.extend(SYNC + b"\0\x02\0\x01" + payload + b"\0" * 288)
        elif mode == "MODE2/2352":
            result.extend(SYNC + b"\0\x02\0\x02" + b"\0" * 8 + payload + b"\0" * 280)
        elif mode == "MODE2/2336":
            result.extend(b"\0" * 8 + payload + b"\0" * 280)
        else:
            raise ValueError(mode)
    return bytes(result)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        # macOS exposes its temporary tree through the /var system symlink.
        # Use the physical fixture path so link-rejection tests exercise only
        # the links intentionally created by the test.
        self.root = Path(self.temp.name).resolve()

    def tearDown(self):
        self.temp.cleanup()

    def image(self, data, mode="MODE1/2352", prefix=0):
        width = {"MODE1/2048": 2048, "MODE2/2336": 2336}.get(mode, 2352)
        path = self.root / "disc.bin"
        path.write_bytes(b"\0" * prefix * width + wrap(data, mode))
        cue = self.root / "disc.cue"
        m, remainder = divmod(prefix, 75 * 60)
        s, f = divmod(remainder, 75)
        cue.write_text(f'FILE "DISC.BIN" BINARY\n TRACK 01 {mode}\n INDEX 01 {m:02}:{s:02}:{f:02}\n')
        return path, cue

    def same_bin_tracks(self, tracks, stem="disc"):
        path = self.root / (stem + ".bin")
        cue = path.with_suffix(".cue")
        lines = [f'FILE "{path.name}" BINARY']
        data = bytearray()
        for number, mode, payload in tracks:
            m, rem = divmod(len(data) // 2352, 75 * 60)
            s, f = divmod(rem, 75)
            lines.extend((f"TRACK {number:02} {mode}",
                          f"INDEX 01 {m:02}:{s:02}:{f:02}"))
            data.extend(b"\0" * 3 * 2352 if mode == "AUDIO"
                        else wrap(make_iso(payload), mode))
        path.write_bytes(data)
        cue.write_text("\n".join(lines) + "\n")
        return path, cue


class SectorTests(Fixture):
    def test_all_supported_layouts_and_unaligned_cross_sector_reads(self):
        data = bytes(range(256)) * 24
        for mode in ("MODE1/2048", "MODE1/2352", "MODE2/2352", "MODE2/2336"):
            with self.subTest(mode=mode):
                image, cue = self.image(data, mode, 150)
                track = parse_cue(cue)[0]
                self.assertEqual(track.start, 150)
                with SectorStream(track) as stream:
                    stream.seek(2039)
                    self.assertEqual(stream.read(2070), data[2039:4109])
                    stream.seek(-10, 2)
                    self.assertEqual(stream.read(20), data[-10:])
                    self.assertEqual(stream.read(1), b"")

    def test_sync_and_mode_validation(self):
        for location in (0, 15):
            image, cue = self.image(b"a" * 2048)
            damaged = bytearray(image.read_bytes())
            damaged[location] = 7
            image.write_bytes(damaged)
            with SectorStream(parse_cue(cue)[0]) as stream:
                with self.assertRaises(CuePullError):
                    stream.read(1)

    def test_mode2_form2_and_subheader_mismatch(self):
        for where in (18, 20):
            image, cue = self.image(b"a" * 2048, "MODE2/2352")
            raw = bytearray(image.read_bytes())
            if where == 18:
                raw[18] = raw[22] = 0x20
            else:
                raw[20] = 1
            image.write_bytes(raw)
            with SectorStream(parse_cue(cue)[0]) as stream:
                with self.assertRaises(CuePullError):
                    stream.read(1)

    def test_truncated_read_and_memory_bound(self):
        image, cue = self.image(b"a" * 2048)
        track = parse_cue(cue)[0]
        track.end = 10000
        with SectorStream(track) as stream:
            with self.assertRaises(CuePullError):
                stream.read()
            stream.seek(2048)
            with self.assertRaises(CuePullError):
                stream.read(2048)

    def test_audio_refused(self):
        image, _ = self.image(b"a" * 2048)
        with self.assertRaises(CuePullError):
            SectorStream(Track(2, "AUDIO", image, {1: 0}, end=1))


class CueTests(Fixture):
    def cue(self, content):
        path = self.root / "disc.cue"
        path.write_text(content)
        return path

    def test_stored_index00_and_virtual_pregap(self):
        (self.root / "disc.bin").write_bytes(b"\0" * 40 * 2352)
        cue = self.cue('FILE "disc.bin" BINARY\nTRACK 01 MODE1/2352\nINDEX 01 00:00:00\nTRACK 02 AUDIO\nINDEX 00 00:00:20\nINDEX 01 00:00:22\nTRACK 03 AUDIO\nPREGAP 00:02:00\nINDEX 01 00:00:30')
        tracks = parse_cue(cue)
        self.assertEqual((tracks[0].end, tracks[1].start, tracks[1].end), (20, 22, 30))
        self.assertEqual((tracks[2].start, tracks[2].pregap, tracks[2].end), (30, 150, 40))

    def test_multiple_local_files_explicit_whitelist(self):
        first = self.root / "data.bin"
        second = self.root / "audio.bin"
        first.write_bytes(b"\0" * 3 * 2048)
        second.write_bytes(b"\0" * 4 * 2352)
        cue = self.cue('FILE "data.bin" BINARY\nTRACK 01 MODE1/2048\nINDEX 01 00:00:00\nFILE "audio.bin" BINARY\nTRACK 02 AUDIO\nINDEX 01 00:00:00')
        with self.assertRaises(CuePullError):
            parse_cue(cue)
        self.assertEqual([t.end for t in parse_cue(cue, [first, second])], [3, 4])

    def test_unsafe_external_references(self):
        for name in ('../disc.bin', 'C:\\disc.bin', '/disc.bin', '\\\\server\\disc.bin', 'NUL.bin', 'disc.bin:stream'):
            with self.subTest(name=name), self.assertRaises(CuePullError):
                parse_cue(self.cue(f'FILE "{name}" BINARY\nTRACK 01 MODE1/2352\nINDEX 01 00:00:00'))

    def test_malformed_cues(self):
        (self.root / "disc.bin").write_bytes(b"\0" * 20 * 2352)
        prefix = 'FILE "disc.bin" BINARY\n'
        for tail in ('TRACK 01 MODE1/2352',
                     'TRACK 01 MODE1/2352\nINDEX 01 00:00:75',
                     'TRACK 01 MODE1/2352\nINDEX 01 00:00:00\nINDEX 01 00:00:01',
                     'TRACK 01 MODE1/2352\nINDEX 01 00:00:10\nTRACK 02 AUDIO\nINDEX 01 00:00:05',
                     'TRACK 01 MODE1/2048\nINDEX 01 00:00:00\nTRACK 02 AUDIO\nINDEX 01 00:00:10',
                     'TRACK 01 CDG\nINDEX 01 00:00:00',
                     'REM SESSION 2',
                     'TRACK 01 AUDIO\nPREGAP 00:02:00\nINDEX 00 00:00:00\nINDEX 01 00:00:02'):
            with self.subTest(tail=tail), self.assertRaises(CuePullError):
                parse_cue(self.cue(prefix + tail))

    def test_partial_sector(self):
        (self.root / "disc.bin").write_bytes(b"\0" * 2353)
        with self.assertRaises(CuePullError):
            parse_cue(self.cue('FILE "disc.bin" BINARY\nTRACK 01 MODE1/2352\nINDEX 01 00:00:00'))

    def test_frames(self):
        self.assertEqual(frames("40:43:04"), 183229)
        for value in ("00:60:00", "-1:00:00", "00:00:75", "00:0:00"):
            with self.assertRaises(CuePullError):
                frames(value)


class SafetyTests(Fixture):
    def test_windows_reparse_attribute_is_rejected(self):
        path = mock.Mock()
        path.lstat.return_value = mock.Mock(st_mode=stat.S_IFDIR, st_file_attributes=0x400)
        self.assertTrue(is_link(path))
        path.lstat.return_value = mock.Mock(st_mode=stat.S_IFREG, st_file_attributes=0)
        self.assertFalse(is_link(path))

    def test_unsafe_output_components(self):
        for name in ("..", ".", "", "../file", "a/b", "a\\b", "C:evil", "file:ads", "\0", "CON", "nul.txt", "COM1.ext", "LPT\u00b9"):
            with self.subTest(name=name), self.assertRaises(CuePullError):
                safe_output(self.root / "output", (name,))

    def test_normalization_and_case_collisions(self):
        self.assertEqual(normalized_name("FILE.TXT;1", True), "FILE.TXT")
        self.assertEqual(normalized_name('a?b*<>|". '), "a_b_____")
        allocator = NameAllocator(["cuepull-manifest.json"])
        self.assertEqual(allocator.allocate("ReadMe.txt"), "ReadMe.txt")
        self.assertEqual(allocator.allocate("README.TXT"), "README--2.TXT")
        self.assertEqual(allocator.allocate("cuepull-manifest.json"), "cuepull-manifest--2.json")
        self.assertLessEqual(len(normalized_name("a" * 300)), 100)

    def test_symlink_output_and_cue_rejected(self):
        outside = self.root / "elsewhere"
        outside.mkdir()
        link = self.root / "link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("Host does not permit symlink creation")
        with self.assertRaises(CuePullError):
            safe_output(link, ("file.txt",))
        (_, cue) = self.image(make_iso())
        cue_link = self.root / "linked.cue"
        cue_link.symlink_to(cue)
        with self.assertRaises(CuePullError):
            parse_cue(cue_link)


class FilesystemTests(Fixture):
    def test_duplicate_directory_identifiers_refused(self):
        iso = pycdlib.PyCdlib()
        iso.new(interchange_level=3)
        for name in ("FIRST.TXT;1", "OTHER.TXT;1"):
            iso.add_fp(io.BytesIO(b"test"), 4, iso_path="/" + name)
        output = io.BytesIO()
        iso.write_fp(output)
        iso.close()
        data = bytearray(output.getvalue())
        root = int.from_bytes(data[16 * 2048 + 158:16 * 2048 + 162], "little")
        at = root * 2048
        at += data[at]
        at += data[at]
        next_record = at + data[at]
        data[next_record + 33:next_record + 44] = data[at + 33:at + 44]
        _, cue = self.image(data, "MODE1/2048")
        with self.assertRaises((CuePullError, pycdlib.pycdlibexception.PyCdlibException)):
            Disc(cue)

    def test_extract_and_source_extent_verification_all_layouts(self):
        payload = bytes(range(256)) * 1025 + b"last"
        for n, mode in enumerate(("MODE1/2048", "MODE1/2352", "MODE2/2352", "MODE2/2336")):
            image, cue = self.image(make_iso(payload), mode, 3)
            before = image.read_bytes()
            with Disc(cue) as disc:
                dest = self.root / f"out{n}"
                manifest = extract(disc, dest)
                self.assertEqual((dest / "HELLO.TXT").read_bytes(), payload)
                self.assertEqual(manifest["completed_bytes"], len(payload))
                self.assertEqual(manifest["files"][0]["sha256"], hashlib.sha256(payload).hexdigest())
                self.assertEqual(verify(disc, dest)["verified_files"], 1)
                with self.assertRaises(CuePullError):
                    extract(disc, dest)
            self.assertEqual(before, image.read_bytes())

    def test_verify_detects_content_and_length_damage(self):
        _, cue = self.image(make_iso(b"a" * 10000))
        with Disc(cue) as disc:
            dest = self.root / "out"
            extract(disc, dest)
            path = dest / "HELLO.TXT"
            path.write_bytes(b"b" + b"a" * 9999)
            with self.assertRaises(CuePullError):
                verify(disc, dest)
            path.write_bytes(b"a")
            with self.assertRaises(CuePullError):
                verify(disc, dest)

    def test_joliet(self):
        _, cue = self.image(make_iso(joliet=True))
        with Disc(cue) as disc:
            self.assertEqual(disc.namespace, "joliet")
            extract(disc, self.root / "out")
        self.assertTrue((self.root / "out" / "Hello.txt").exists())

    def test_rock_ridge_symlinks_refused(self):
        _, cue = self.image(make_iso(symlink=True))
        with self.assertRaises(CuePullError):
            Disc(cue)

    def test_corrupt_descriptors(self):
        data = make_iso()
        for location in (16 * 2048 + 1, 16 * 2048 + 84, 17 * 2048 + 1):
            corrupted = bytearray(data)
            corrupted[location] ^= 1
            _, cue = self.image(corrupted, "MODE1/2048")
            with self.subTest(location=location), self.assertRaises(CuePullError):
                Disc(cue)

    def test_prior_v1_manifest_remains_verifiable(self):
        image, cue = self.image(make_iso())
        out = self.root / "legacy"
        with Disc(cue) as disc:
            extract(disc, out)
            path = out / "cuepull-manifest.json"
            result = json.loads(path.read_text(encoding="utf-8"))
            for field in ("primary_descriptor_count", "unclassified_leading_bytes",
                          "unclassified_trailing_bytes", "unclassified_trailing_sectors",
                          "validated_raw_sectors", "raw_msf_contiguous"):
                del result["disc"][field]
            path.write_text(json.dumps(result), encoding="utf-8")
            self.assertEqual(verify(disc, out)["verified_files"], 1)
            del result["disc"]["volume_blocks"]
            path.write_text(json.dumps(result), encoding="utf-8")
            with self.assertRaises(CuePullError):
                verify(disc, out)

    def test_empty_file_with_unused_extent_never_reads_source(self):
        data = bytearray(make_iso(payload=b""))
        root = int.from_bytes(data[16 * 2048 + 158:16 * 2048 + 162], "little")
        at = root * 2048
        at += data[at]  # dot
        at += data[at]  # dotdot
        self.assertEqual(int.from_bytes(data[at+10:at+14], "little"), 0)
        huge = 0x69696969
        data[at+2:at+10] = huge.to_bytes(4, "little") + huge.to_bytes(4, "big")
        image, cue = self.image(data, "MODE1/2048")
        cue.unlink()
        out = self.root / "empty"
        with Disc(image) as disc:
            with mock.patch.object(type(disc.iso), "open_file_from_iso", side_effect=AssertionError("empty file read")):
                result = extract(disc, out)
            self.assertEqual(result["completed_files"], 1)
            self.assertEqual(result["completed_bytes"], 0)
            self.assertEqual((out / "HELLO.TXT").read_bytes(), b"")
            with mock.patch.object(disc.stream, "seek", side_effect=AssertionError("empty file seek")):
                verify(disc, out)

    def test_out_of_volume_extent(self):
        data = bytearray(make_iso())
        root = int.from_bytes(data[16 * 2048 + 158:16 * 2048 + 162], "little")
        at = root * 2048
        at += data[at]  # dot
        at += data[at]  # dotdot
        huge = 1000000
        data[at + 2:at + 10] = huge.to_bytes(4, "little") + huge.to_bytes(4, "big")
        _, cue = self.image(data, "MODE1/2048")
        with self.assertRaises((CuePullError, pycdlib.pycdlibexception.PyCdlibException)):
            Disc(cue)


class RecoveryTests(Fixture):
    def test_missing_cue_all_layouts_and_nonzero_start(self):
        data = make_iso(b"Recovered without a CUE")
        for mode in ("MODE1/2048", "MODE1/2352", "MODE2/2352", "MODE2/2336"):
            for start in (0, 150):
                image, cue = self.image(data, mode, start)
                cue.unlink()
                with self.subTest(mode=mode, start=start), Disc(image) as disc:
                    self.assertEqual(disc.track.start, start)
                    self.assertEqual(disc.track.mode, mode)
                    self.assertTrue(disc.inferred)
                    self.assertEqual(disc.summary()["file_count"], 1)

    def test_redundant_primary_with_extraneous_raw_tail(self):
        payload = b"Redundant descriptor, raw padding"
        data = make_iso(payload, joliet=True, duplicate_pvd=True)
        self.assertEqual(data[16*2048:17*2048], data[17*2048:18*2048])
        pad = bytearray(wrap(b"\0" * 4 * 2048, "MODE1/2352"))
        pad[3*2352+15] = 0xe1  # non-volume anomalous final sector
        pad[3*2352+16] = 0x5a
        image, cue = self.image(data)
        cue.unlink()
        image.write_bytes(image.read_bytes() + pad)
        with Disc(image) as disc:
            summary = disc.summary()
            self.assertEqual(summary["primary_descriptor_count"], 2)
            self.assertEqual(summary["validated_raw_sectors"], len(data)//2048)
            self.assertEqual(summary["unclassified_trailing_bytes"], len(pad))
            self.assertEqual(disc.track.start, 0)
            self.assertEqual(disc.track.mode, "MODE1/2352")
            out = self.root / "recovered"
            extract(disc, out)
            self.assertEqual((out / "Hello.txt").read_bytes(), payload)
            verify(disc, out)

    def test_conflicting_primary_descriptors_rejected(self):
        data = bytearray(make_iso(duplicate_pvd=True))
        data[17*2048+40] ^= 1
        image, cue = self.image(data, "MODE1/2048")
        cue.unlink()
        with self.assertRaisesRegex(CuePullError, "Conflicting primary"):
            with SectorStream(Track(1,"MODE1/2048",image,{1:0},end=len(data)//2048)) as stream:
                descriptor(stream)
        with self.assertRaises(CuePullError):
            Disc(image, layout="MODE1/2048", start_sector=0)
        with self.assertRaises(CuePullError):
            Disc(image)

    def test_redundant_primary_without_terminator_rejected(self):
        data = bytearray(make_iso(duplicate_pvd=True))
        self.assertEqual(data[18*2048], 255)
        data[18*2048] = 1
        image, cue = self.image(data, "MODE1/2048")
        cue.unlink()
        with self.assertRaises(CuePullError):
            Disc(image)

    def test_interior_unused_corrupt_raw_sector_rejected(self):
        image, cue = self.image(make_iso())
        cue.unlink()
        raw = bytearray(image.read_bytes())
        raw[9*2352+15] = 0xe1
        image.write_bytes(raw)
        with self.assertRaises(CuePullError):
            Disc(image)

    def test_unexamined_tail_second_volume_is_ambiguous(self):
        data = make_iso(b"A" * 1300000)
        self.assertGreater(len(data), 1048576)
        image, cue = self.image(data + make_iso(b"Second"), "MODE1/2048")
        cue.unlink()
        with self.assertRaises(AmbiguousImageError) as exc:
            Disc(image, scan_mib=1)
        self.assertEqual(len(exc.exception.candidates), 2)
        with Disc(image,layout="MODE1/2048",start_sector=len(data)//2048,scan_mib=1) as disc:
            self.assertEqual(disc.track.start, len(data)//2048)

    def test_unbounded_trailing_data_requires_recovery_override(self):
        data=make_iso()
        image, cue = self.image(data + b"\0"*3*1048576, "MODE1/2048")
        cue.unlink()
        with self.assertRaisesRegex(CuePullError, "Unclassified trailing data"):
            Disc(image, scan_mib=1)
        with Disc(image,layout="MODE1/2048",start_sector=0,scan_mib=1) as disc:
            self.assertEqual(disc.summary()["unclassified_trailing_bytes"],3*1048576)

    def test_ambiguous_volumes_require_override(self):
        data = make_iso()
        image, _ = self.image(data + data, "MODE1/2048")
        with self.assertRaises(AmbiguousImageError) as exc:
            Disc(image)
        self.assertEqual(len(exc.exception.candidates), 2)
        with Disc(image, layout="MODE1/2048", start_sector=len(data) // 2048) as disc:
            self.assertEqual(disc.track.start, len(data) // 2048)

    def test_false_positive_signature_and_garbage(self):
        data = bytearray(64 * 2048)
        data[16 * 2048:16 * 2048 + 7] = b"\x01CD001\x01"
        image, _ = self.image(data, "MODE1/2048")
        with self.assertRaises(CuePullError):
            Disc(image)
        image.write_bytes(b"\0" * 100000)
        with self.assertRaises(CuePullError):
            Disc(image)

    def test_valid_descriptors_but_invalid_root(self):
        data = bytearray(make_iso())
        root = int.from_bytes(data[16 * 2048 + 158:16 * 2048 + 162], "little")
        data[root * 2048:(root + 1) * 2048] = b"\0" * 2048
        image, _ = self.image(data, "MODE1/2048")
        with self.assertRaises(CuePullError):
            Disc(image)

    def test_scan_limit_and_override_validation(self):
        image, _ = self.image(make_iso(), "MODE1/2048", 600)
        with self.assertRaises(CuePullError):
            Disc(image, scan_mib=1)
        with Disc(image, layout="MODE1/2048", start_sector=600):
            pass
        for kwargs in ({"layout": "AUDIO"}, {"start_sector": 1}, {"scan_mib": 0},
                       {"layout": "MODE1/2048", "start_sector": -1}):
            with self.assertRaises(CuePullError):
                Disc(image, **kwargs)


class TrackSelectionTests(Fixture):
    def cli(self, *args):
        source = Path(__file__).resolve().parents[1]
        return subprocess.run([sys.executable, str(source / "run.py"), *map(str, args)],
                              cwd=source, capture_output=True, text=True, timeout=20)

    def test_single_data_track_with_audio_is_selected_automatically(self):
        image, cue = self.same_bin_tracks([(1, "AUDIO", b""),
                                           (3, "MODE1/2352", b"only data"),
                                           (4, "AUDIO", b"")])
        before = image.read_bytes(), cue.read_bytes()
        dest = self.root / "one"
        result = self.cli("extract", cue, dest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((dest / "HELLO.TXT").read_bytes(), b"only data")
        metadata = json.loads((dest / "cuepull-manifest.json").read_text())["disc"]
        self.assertEqual(metadata["selected_track"], 3)
        self.assertEqual(metadata["skipped_audio_tracks"], [1, 4])
        self.assertEqual(before, (image.read_bytes(), cue.read_bytes()))

    def test_multi_data_explicit_cli_selection_and_verify(self):
        image, cue = self.same_bin_tracks([(1, "MODE1/2352", b"first data"),
                                           (2, "AUDIO", b""),
                                           (4, "MODE2/2352", b"second data")])
        before = image.read_bytes(), cue.read_bytes()
        dest = self.root / "out"
        with self.assertRaises(TrackSelectionError) as raised:
            Disc(cue)
        self.assertEqual([number for number, label in raised.exception.choices], [1, 4])
        self.assertIn("MODE2/2352", raised.exception.choices[1][1])
        result = self.cli("extract", cue, dest)
        self.assertEqual(result.returncode, 2)
        self.assertIn("Several data tracks found", result.stderr)
        self.assertIn("Track 01 - MODE1/2352", result.stderr)
        self.assertIn("Track 04 - MODE2/2352", result.stderr)
        self.assertIn("--track NUMBER", result.stderr)
        self.assertFalse(dest.exists())
        for invalid in (2, 3):
            result = self.cli("extract", cue, dest, "--track", invalid)
            self.assertEqual(result.returncode, 2)
            self.assertIn("Available data tracks", result.stderr)
            self.assertFalse(dest.exists())
        for track, expected in ((1, b"first data"), (4, b"second data")):
            target = self.root / f"track{track}"
            result = self.cli("extract", cue, target, "--track", track)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((target / "HELLO.TXT").read_bytes(), expected)
            metadata = json.loads((target / "cuepull-manifest.json").read_text())["disc"]
            self.assertEqual(metadata["selected_track"], track)
            result = self.cli("verify", cue, target, "--track", track)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, (image.read_bytes(), cue.read_bytes()))

    def test_desktop_worker_pauses_for_sibling_cue_and_continues_selected_track(self):
        # Exercise the actual worker and extraction without requiring a GUI display.
        from cuepull.gui import App
        image, cue = self.same_bin_tracks([(1, "MODE1/2352", b"first"),
                                           (2, "AUDIO", b""),
                                           (4, "MODE2/2352", b"second")])
        before = image.read_bytes(), cue.read_bytes()
        dest = self.root / "out"
        worker = SimpleNamespace(events=queue.Queue(), cancelled=threading.Event(),
                                 progress_hook=None)

        def run(selected=None):
            thread = threading.Thread(target=App.worker, args=(worker, image, dest, selected), daemon=True)
            thread.start()
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive())
            events = []
            while not worker.events.empty():
                events.append(worker.events.get_nowait())
            return events[-1]

        kind, choices = run()
        self.assertEqual(kind, "choose_track")
        self.assertEqual([number for number, label in choices], [1, 4])
        self.assertFalse(dest.exists())
        worker.cancelled.set()
        self.assertEqual(run(4)[0], "cancelled")
        self.assertFalse(dest.exists())
        worker.cancelled.clear()
        self.assertEqual(run(4)[0], "done")
        self.assertEqual((dest / "HELLO.TXT").read_bytes(), b"second")
        self.assertEqual(before, (image.read_bytes(), cue.read_bytes()))

    def test_audio_only_has_an_actionable_error_without_output(self):
        image, cue = self.same_bin_tracks([(1, "AUDIO", b"")])
        before = image.read_bytes(), cue.read_bytes()
        dest = self.root / "out"
        result = self.cli("extract", cue, dest)
        self.assertEqual(result.returncode, 2)
        self.assertIn("only audio tracks", result.stderr)
        self.assertNotIn("--track", result.stderr)
        self.assertFalse(dest.exists())
        self.assertEqual(before, (image.read_bytes(), cue.read_bytes()))


class GuiTests(Fixture):
    def test_data_track_picker_on_auto_drop_select_and_cancel(self):
        try:
            import tkinter as tk
            window = tk.Tk()
            window.withdraw()
        except Exception as exc:
            self.skipTest(f"Tk/display unavailable: {exc}")
        from cuepull.gui import App
        image, cue = self.same_bin_tracks([(1, "MODE1/2352", b"first"),
                                           (2, "AUDIO", b""),
                                           (4, "MODE2/2352", b"second")])
        before = image.read_bytes(), cue.read_bytes()
        app = App(window, dropped=[image])

        def wait_kind(kind):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                window.update()
                if app.result_kind == kind:
                    return
                time.sleep(0.01)
            self.fail(f"GUI did not reach {kind}: {app.status.get()} / {app.detail.get()}")

        try:
            dest = self.root / "disc"
            wait_kind("choose_track")
            self.assertFalse(dest.exists())
            self.assertEqual(list(app.track_choices.values()), [1, 4])
            self.assertEqual(app.track_combo.current(), -1)
            app.extract_button.invoke()
            self.assertFalse(app.busy)
            self.assertFalse(dest.exists())
            app.cancel_button.invoke()
            self.assertEqual(app.result_kind, "cancelled")
            self.assertFalse(dest.exists())
            app.extract_button.invoke()
            wait_kind("choose_track")
            app.track_combo.current(1)
            app.track_combo.event_generate("<<ComboboxSelected>>")
            wait_kind("done")
            self.assertEqual((dest / "HELLO.TXT").read_bytes(), b"second")
            metadata = json.loads((dest / "cuepull-manifest.json").read_text())["disc"]
            self.assertEqual(metadata["selected_track"], 4)
            # Selecting a new input cannot reuse the old track choice.
            _, other = self.same_bin_tracks([(1, "MODE1/2352", b"new disc")], stem="other")
            app.accept_drop([other], auto=True)
            wait_kind("done")
            self.assertFalse(app.track_choices)
            self.assertEqual((self.root / "other" / "HELLO.TXT").read_bytes(), b"new disc")
            self.assertEqual(before, (image.read_bytes(), cue.read_bytes()))
        finally:
            app.destroy()


    def test_simple_gui_picker_extract_flow(self):
        try:
            import tkinter as tk
            from tkinter import filedialog
            window = tk.Tk()
            window.withdraw()
        except Exception as exc:
            self.skipTest(f"Tk/display unavailable: {exc}")
        from cuepull.gui import main
        image, cue = self.image(make_iso(b"GUI extraction"))
        found = {}

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        def exercise():
            buttons = [w for w in descendants(window) if w.winfo_class() == "TButton"]
            browse = [b for b in buttons if b.cget("text").startswith("Browse")]
            action = [b for b in buttons if b.cget("text") == "Extract"][0]
            self.assertEqual(len(browse), 2)
            browse[0].invoke()
            browse[1].invoke()
            action.invoke()
            dest = self.root / "disc"
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                window.update()
                manifest = dest / "cuepull-manifest.json"
                if manifest.exists():
                    try:
                        if json.loads(manifest.read_text())["status"] == "complete":
                            found["complete"] = True
                            break
                    except json.JSONDecodeError:
                        pass
                time.sleep(0.01)
            self.assertTrue(found.get("complete"))
            self.assertEqual((dest / "HELLO.TXT").read_bytes(), b"GUI extraction")

        try:
            with mock.patch.object(tk, "Tk", return_value=window), \
                 mock.patch.object(filedialog, "askopenfilename", return_value=str(image)), \
                 mock.patch.object(filedialog, "askdirectory", return_value=str(self.root)), \
                 mock.patch.object(window, "mainloop", side_effect=exercise):
                self.assertEqual(main(), 0)
        finally:
            window.destroy()


@unittest.skipUnless(os.environ.get("CUEPULL_REAL_CUE"), "Optional local real-image check")
class RealImageTests(unittest.TestCase):
    def test_real_cue_and_missing_cue_inventory_match(self):
        cue = Path(os.environ["CUEPULL_REAL_CUE"])
        with Disc(cue) as original, Disc(parse_cue(cue)[0].image) as recovered:
            self.assertEqual([e.summary() for e in original.entries],
                             [e.summary() for e in recovered.entries])
            self.assertEqual(original.summary()["data_bytes"], recovered.summary()["data_bytes"])

    def test_real_extracted_source_extents(self):
        destination = os.environ.get("CUEPULL_REAL_OUTPUT")
        if not destination:
            self.skipTest("Set CUEPULL_REAL_OUTPUT after extraction")
        with Disc(Path(os.environ["CUEPULL_REAL_CUE"])) as disc:
            result = verify(disc, Path(destination))
            self.assertEqual(result["verified_files"], disc.summary()["file_count"])


if __name__ == "__main__":
    unittest.main()
