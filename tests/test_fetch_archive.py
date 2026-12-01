# Fetch CLI regressions for damaged archives, staged publication and error classification.
# Uses stdlib archives and mocked configuration, Remote and dispatch; no remote calls.
import contextlib
import errno
import gzip
import io
import random
import tarfile
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

from rbox import archives, cli, runner
from rbox.config import Box, BoxName


class FetchArchiveTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.destination = self.root / "out"
        self.content = random.Random(9).randbytes(65_536)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as archive:
            member = tarfile.TarInfo("fixture.bin")
            member.size = len(self.content)
            archive.addfile(member, io.BytesIO(self.content))
        self.payload = gzip.compress(buffer.getvalue(), mtime=0)

    def invoke(self, payload: bytes, result: runner.Result = runner.Result(0)) -> tuple[int, str]:
        def receive(command: str, *, data: bytes, output: Path, timeout: float) -> runner.Result:
            self.assertEqual(command, "bash -s")
            self.assertIn(archives.STREAM.encode(), data)
            output.write_bytes(payload)
            return result

        stderr = io.StringIO()
        stdout = io.StringIO()
        box = Box(BoxName("box-a"))
        with patch.object(cli, "load", return_value=[box]), patch.object(
                cli, "Remote", autospec=True) as remote, patch.object(
                cli, "dispatch", wraps=cli.dispatch) as dispatch, patch.object(
                runner, "run", side_effect=AssertionError("unexpected subprocess")), patch.object(
                runner, "pipeline", side_effect=AssertionError("unexpected transport")), \
                contextlib.redirect_stderr(stderr), contextlib.redirect_stdout(stdout):
            remote.return_value.transfer.side_effect = receive
            code = cli.main(["fetch", "box-a", "fixture.bin", str(self.destination)])
        remote.assert_called_once_with(box)
        dispatch.assert_called_once()
        remote.return_value.transfer.assert_called_once()
        self.assertEqual(stdout.getvalue(), "")
        return code, stderr.getvalue()

    def assert_archive_failure(self, payload: bytes) -> None:
        code, stderr = self.invoke(payload)
        self.assertEqual(code, 1)
        self.assertEqual(stderr, "rbox: Received archive was incomplete or corrupt; retry the fetch\n")
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_truncated_gzip_is_a_controlled_fetch_failure(self) -> None:
        self.assert_archive_failure(self.payload[:len(self.payload) // 2])

    def test_corrupt_gzip_deflate_is_a_controlled_fetch_failure(self) -> None:
        # DEFLATE block type 3 is invalid and raises zlib.error during decompression.
        self.assert_archive_failure(self.payload[:10] + b"\x07" + self.payload[11:])

    def test_bad_gzip_header_does_not_print_payload_bytes(self) -> None:
        self.assert_archive_failure(b"private fixture payload" + self.payload[24:])

    def test_corrupt_gzip_checksum_keeps_destination_unpublished(self) -> None:
        payload = bytearray(self.payload)
        payload[-8] ^= 1
        self.assert_archive_failure(bytes(payload))

    def test_missing_gzip_trailer_keeps_destination_unpublished(self) -> None:
        self.assert_archive_failure(self.payload[:-8])

    def test_invalid_tar_is_classified_as_an_archive_failure(self) -> None:
        self.assert_archive_failure(gzip.compress(b"private fixture payload", mtime=0))

    def test_nonzero_tar_tail_inside_valid_gzip_is_rejected(self) -> None:
        payload = gzip.decompress(self.payload) + b"private fixture payload"
        self.assert_archive_failure(gzip.compress(payload, mtime=0))

    def test_nonzero_tar_tail_in_concatenated_gzip_member_is_rejected(self) -> None:
        tail = b"\0" * (128 * 1024) + b"private fixture payload"
        self.assert_archive_failure(self.payload + gzip.compress(tail, mtime=0))

    def test_nonzero_block_consumed_by_tar_parser_is_rejected(self) -> None:
        payload = gzip.decompress(self.payload)
        end = tarfile.BLOCKSIZE + len(self.content)
        payload = payload[:end] + b"private fixture payload".ljust(tarfile.BLOCKSIZE, b"\0")
        self.assert_archive_failure(gzip.compress(payload, mtime=0))

    def test_zero_tar_padding_in_concatenated_gzip_member_is_accepted(self) -> None:
        payload = self.payload + gzip.compress(b"\0" * (128 * 1024), mtime=0)
        self.assertEqual(self.invoke(payload), (0, ""))
        self.assertEqual(self.destination.read_bytes(), self.content)

    def test_valid_archive_publishes_complete_destination(self) -> None:
        self.assertEqual(self.invoke(self.payload), (0, ""))
        self.assertEqual(self.destination.read_bytes(), self.content)

    @unittest.skipUnless(hasattr(tarfile, "data_filter"), "requires tarfile data filter")
    def test_supported_data_filter_is_explicit_and_emits_no_deprecation_warning(self) -> None:
        with patch.object(tarfile.TarFile, "extractall", autospec=True,
                          side_effect=tarfile.TarFile.extractall) as extract, warnings.catch_warnings():
            warnings.simplefilter("error", DeprecationWarning)
            self.assertEqual(self.invoke(self.payload), (0, ""))
        self.assertEqual(extract.call_args.kwargs["filter"], "data")
        self.assertEqual(self.destination.read_bytes(), self.content)

    def test_python_without_data_filter_omits_filter_argument(self) -> None:
        def legacy_extract(temporary: str, *, members: list[tarfile.TarInfo]) -> None:
            self.assertEqual([member.name for member in members], ["fixture.bin"])
            Path(temporary, "fixture.bin").write_bytes(self.content)

        with patch.dict(tarfile.__dict__), \
                patch.object(tarfile.TarFile, "extractall", side_effect=legacy_extract) as extract:
            tarfile.__dict__.pop("data_filter", None)
            self.assertEqual(self.invoke(self.payload), (0, ""))
        self.assertNotIn("filter", extract.call_args.kwargs)
        self.assertEqual(self.destination.read_bytes(), self.content)

    def test_transport_failure_preserves_its_diagnostic(self) -> None:
        result = runner.Result(1, stderr=b"transport fixture interrupted")
        self.assertEqual(self.invoke(self.payload, result),
                         (1, "rbox: transport fixture interrupted\n"))
        self.assertFalse(self.destination.exists())

    def test_local_disk_failure_preserves_diagnostic_and_removes_partial_files(self) -> None:
        error = OSError(errno.ENOSPC, "No space left on device")

        def fail_extract(temporary: str, *, members: list[tarfile.TarInfo],
                         filter: str | None = None) -> None:
            Path(temporary, "fixture.bin").write_bytes(b"partial")
            raise error

        with patch.object(tarfile.TarFile, "extractall", side_effect=fail_extract):
            self.assertEqual(self.invoke(self.payload), (1, f"rbox: {error}\n"))
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def assert_metadata_os_failure(self, operation: str) -> None:
        error = OSError(errno.EIO, f"injected {operation} error")
        with patch.object(tarfile.os, operation, side_effect=error) as metadata:
            self.assertEqual(self.invoke(self.payload), (1, f"rbox: {error}\n"))
        metadata.assert_called_once()
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_chmod_failure_preserves_diagnostic_and_removes_staged_files(self) -> None:
        self.assert_metadata_os_failure("chmod")

    def test_utime_failure_preserves_diagnostic_and_removes_staged_files(self) -> None:
        self.assert_metadata_os_failure("utime")

    def test_metadata_extract_error_is_raised_without_archive_classification(self) -> None:
        error = tarfile.ExtractError("could not change mode")
        with patch.object(tarfile.TarFile, "chmod", side_effect=error):
            self.assertEqual(self.invoke(self.payload), (1, f"rbox: {error}\n"))
        self.assertFalse(self.destination.exists())
        self.assertEqual(list(self.root.iterdir()), [])
