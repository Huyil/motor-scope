import unittest

from ch906a import protocol as P


class TestCommands(unittest.TestCase):
    def test_system(self):
        self.assertEqual(P.cmd_idn(), "*IDN?")

    def test_output(self):
        self.assertEqual(P.cmd_output(True), "ON 1")
        self.assertEqual(P.cmd_output("off"), "ON 0")
        self.assertEqual(P.cmd_output_query(), "ON?")

    def test_setpoints(self):
        self.assertEqual(P.cmd_set_voltage(5), "VSET 5")
        self.assertEqual(P.cmd_set_voltage(5.0), "VSET 5")
        self.assertEqual(P.cmd_set_current(0.5), "ISET 0.5")
        self.assertEqual(P.cmd_set_resistance(0.05), "RES 0.05")
        self.assertEqual(P.cmd_set_range("auto"), "RANG 2")
        self.assertEqual(P.cmd_set_range("LOW"), "RANG 0")
        self.assertEqual(P.cmd_set_range(P.CurrentRange.HIGH), "RANG 1")
        self.assertEqual(P.cmd_set_sense("on"), "SENSE 1")

    def test_out_of_range(self):
        with self.assertRaises(P.OutOfRangeError):
            P.cmd_set_voltage(21)
        with self.assertRaises(P.OutOfRangeError):
            P.cmd_set_current(-0.1)
        with self.assertRaises(P.OutOfRangeError):
            P.cmd_set_resistance(1.5)
        # --no-check 时只校验是数字
        self.assertEqual(P.cmd_set_voltage(21, check=False), "VSET 21")

    def test_bad_numbers(self):
        for value in ("abc", float("nan"), float("inf"), True):
            with self.assertRaises(P.ProtocolError):
                P.cmd_set_voltage(value)

    def test_format_number(self):
        self.assertEqual(P.format_number(5.0), "5")
        self.assertEqual(P.format_number(0.05), "0.05")
        self.assertEqual(P.format_number(285), "285")
        self.assertEqual(P.format_number(0), "0")
        self.assertIn("e", P.format_number(0.00001).lower())

    def test_bad_switch(self):
        with self.assertRaises(P.ProtocolError):
            P.format_bool(2)
        with self.assertRaises(P.ProtocolError):
            P.format_bool("maybe")

    def test_validate_command(self):
        self.assertEqual(P.validate_command("  VSET 5  "), "VSET 5")
        for bad in ("", "VSET\n5", "VSET 5\r", "中文"):
            with self.assertRaises(P.ProtocolError):
                P.validate_command(bad)


class TestParsers(unittest.TestCase):
    IDN = "CH906A;BEICH Electronic Technology Co.,Ltd;B0-28-11107;V2.22.0517"

    def test_idn(self):
        self.assertEqual(P.parse_idn(self.IDN + "\r"), self.IDN)
        with self.assertRaises(P.ResponseError):
            P.parse_idn("@H906A;BEICH")
        with self.assertRaises(P.ResponseError):
            P.parse_idn(self.IDN * 9)

    def test_fixed6(self):
        self.assertAlmostEqual(P.parse_voltage("3.7000"), 3.7)
        self.assertAlmostEqual(P.parse_voltage("21.000"), 21.0)
        self.assertAlmostEqual(P.parse_voltage("-1.000"), -1.0)
        self.assertAlmostEqual(P.parse_setpoint("0.0100"), 0.01)
        self.assertAlmostEqual(P.parse_resistance("0.0800"), 0.08)
        for bad in ("1.000", ".7000", "3.7O00", "3.70000", ""):
            with self.assertRaises(P.ResponseError):
                P.parse_voltage(bad)

    def test_current(self):
        self.assertAlmostEqual(P.parse_current("+0.0150E-03"), 1.5e-5)
        self.assertEqual(P.parse_current("+0.0000E+00"), 0.0)
        with self.assertRaises(P.ResponseError):
            P.parse_current("0.015")

    def test_bool_and_range(self):
        self.assertTrue(P.parse_bool("1"))
        self.assertFalse(P.parse_bool("0"))
        with self.assertRaises(P.ResponseError):
            P.parse_bool("B")
        self.assertIs(P.parse_range("2"), P.CurrentRange.AUTO)
        with self.assertRaises(P.ResponseError):
            P.parse_range("3")

    def test_measurement_actual_format(self):
        m = P.parse_measurement("data 3.7010V,+0.0102mA")
        self.assertAlmostEqual(m.voltage, 3.7010)
        self.assertAlmostEqual(m.current, 1.02e-5)
        self.assertEqual(m.voltage_raw, "3.7010V")
        self.assertEqual(m.current_raw, "+0.0102mA")

        m = P.parse_measurement("data 12.438V,+1.2438A")
        self.assertAlmostEqual(m.voltage, 12.438)
        self.assertAlmostEqual(m.current, 1.2438)

        m = P.parse_measurement("data 0.0000V,+0.0000A")
        self.assertEqual((m.voltage, m.current), (0.0, 0.0))

    def test_measurement_doc_format(self):
        m = P.parse_measurement("5.0,0.5")
        self.assertEqual((m.voltage, m.current), (5.0, 0.5))

    def test_measurement_bad(self):
        with self.assertRaises(P.ResponseError):
            P.parse_measurement("@ata 3.7010V,+0.0102mA")
        with self.assertRaises(P.ResponseError):
            P.parse_measurement("3.7010V")


if __name__ == "__main__":
    unittest.main()
