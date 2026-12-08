"""Hardware-free checks for OpenOCD sample integrity and TCL stream loss."""
import os
import socket
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ocd


class CheckedReadTest(unittest.TestCase):
    def setUp(self):
        self.client = ocd.TclClient(checked_reads=True)
        self.client.command = Mock()

    def test_reject_plausible_words_when_capture_detected_mismatch(self):
        self.client.command.return_value = (
            "MS_READ_MISMATCH\nCMSIS-DAP transfer count mismatch: expected 4, got 5\n"
            "0x1000001 0x0"
        )
        with self.assertRaisesRegex(ocd.OcdReadIntegrityError, 'expected 4, got 5'):
            self.client.read_regions([(0x20000144, 2)])
        self.client.command.assert_called_once_with('ms_read_checked ms_read {{0x20000144 2}}')

    def test_command_mismatch_is_also_rejected(self):
        # 现场另一种错乱：命令/响应错位，同样会把错位数据当结果返回
        self.client.command.return_value = (
            "MS_READ_MISMATCH\nCMSIS-DAP command mismatch. Expected 0x5 received 0x0\n"
            "0x1000001 0x0"
        )
        with self.assertRaisesRegex(ocd.OcdReadIntegrityError, "command mismatch"):
            self.client.read_regions([(0x20000144, 2)])

    def test_same_words_valid_without_a_transfer_error(self):
        self.client.command.return_value = "MS_READ_OK\n0x1000001 0x0"
        self.assertEqual(self.client.read_regions([(0x20000144, 2)]), [16777217, 0])

    def test_missing_framing_and_empty_short_read_are_rejected(self):
        for reply in ('0x1000001 0x0', 'MS_READ_OK\n', 'MS_READ_OK\n0x0'):
            with self.subTest(reply=reply):
                self.client.command.return_value = reply
                with self.assertRaises(ocd.OcdReadIntegrityError):
                    self.client.read_regions([(0x20000144, 2)])

    def test_adapter_read_failure_is_recoverable(self):
        """断连类读失败（failed to read memory / CMSIS-DAP）要按可恢复错误上报，
        否则采样线程只记红字、不重建会话。"""
        for detail in ("read_memory: failed to read memory\nCMSIS-DAP command mismatch",
                       "CMSIS-DAP: failed to read memory"):
            with self.subTest(detail=detail):
                self.client.command.return_value = "MS_READ_ERROR\n" + detail
                with self.assertRaises(ocd.OcdReadIntegrityError):
                    self.client.read_words(0x20000144, 1)

    def test_target_state_error_is_not_recoverable(self):
        self.client.command.return_value = "MS_READ_ERROR\nread not supported while running"
        with self.assertRaises(ocd.OcdError) as cm:
            self.client.read_words(0x20000144, 1)
        self.assertNotIsInstance(cm.exception, ocd.OcdReadIntegrityError)

    def test_normal_target_command_failure_is_not_transport_loss(self):
        self.client.command.return_value = 'MS_READ_ERROR\nread not supported while running'
        with self.assertRaises(ocd.OcdError) as cm:
            self.client.read_words(0x20000144, 1)
        self.assertNotIsInstance(cm.exception, (ocd.OcdTransportError, ocd.OcdReadIntegrityError))

    def test_halt_path_uses_same_framing(self):
        self.client.command.return_value = 'MS_READ_OK\n0x1'
        self.assertEqual(self.client.read_regions_halt([(0x20000144, 1)]), [1])
        self.client.command.assert_called_once_with('ms_read_checked ms_read_halt {{0x20000144 1}}')

    def test_missing_capture_degrades_instead_of_refusing_to_connect(self):
        # 老 OpenOCD 构建没有 capture：退回未校验读取，并记下原因（不能拒绝连接）
        self.client.command.side_effect = ['', 'invalid command name capture']
        self.client.install_reader()
        self.assertFalse(self.client.checked_reads)
        self.assertIn("capture", self.client.check_error)
        self.client.command.side_effect = None
        self.client.command.return_value = '0x1000001 0x0'
        self.assertEqual(self.client.read_regions([(0x20000144, 2)]), [16777217, 0])

    def test_attach_uses_original_proc_and_response(self):
        attach = ocd.TclClient()
        attach.command = Mock(side_effect=['', '0x1000001 0x0'])
        attach.install_reader()
        self.assertEqual(attach.read_words(0x20000144, 2), [16777217, 0])
        self.assertEqual(attach.command.call_count, 2)
        attach.command.assert_called_with('ms_read {{0x20000144 2}}')


class TclStreamLossTest(unittest.TestCase):
    def setUp(self):
        self.client = ocd.TclClient(timeout=0.02)
        self.sock, self.peer = socket.socketpair()
        self.addCleanup(self.client.close)
        self.addCleanup(self.peer.close)
        self.client._sock = self.sock

    def test_eof_invalidates_socket_and_partial_frame(self):
        self.peer.sendall(b'partial')
        self.peer.shutdown(socket.SHUT_WR)
        with self.assertRaisesRegex(ocd.OcdTransportError, '连接被关闭'):
            self.client.command('ms_read {}')
        self.assertFalse(self.client.connected)
        self.assertEqual(self.client._buf, b'')
        self.assertEqual(self.sock.fileno(), -1)

    def test_timeout_invalidates_stream_before_late_reply_can_be_reused(self):
        self.peer.sendall(b'partial')
        with self.assertRaises(ocd.OcdTimeoutError):
            self.client.command('ms_read {}')
        self.assertFalse(self.client.connected)
        self.assertEqual(self.client._buf, b'')
        with self.assertRaises(ocd.OcdTransportError) as cm:
            self.client.command('another command')
        self.assertNotIsInstance(cm.exception, ocd.OcdTimeoutError)

    def test_connect_timeout_has_transport_classification(self):
        with patch.object(ocd.socket, 'create_connection', side_effect=TimeoutError):
            with self.assertRaises(ocd.OcdTimeoutError):
                self.client.connect()
        self.assertFalse(self.client.connected)

    def test_connection_reset_invalidates_socket(self):
        fake = Mock()
        fake.recv.side_effect = ConnectionResetError(104, 'connection reset')
        self.sock.close()
        self.client._sock = fake
        with self.assertRaises(ocd.OcdTransportError) as cm:
            self.client.command('ms_read {}')
        self.assertNotIsInstance(cm.exception, ocd.OcdTimeoutError)
        self.assertFalse(self.client.connected)
        fake.close.assert_called_once()

    def test_complete_reply_preserves_next_frame(self):
        self.peer.sendall(b'first\x1asecond\x1a')
        self.assertEqual(self.client.command('one'), 'first')
        self.assertEqual(self.client.command('two'), 'second')
        self.assertTrue(self.client.connected)


if __name__ == '__main__':
    unittest.main()
