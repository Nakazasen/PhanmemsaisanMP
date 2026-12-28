from pathlib import Path
from tests.gui_source import read_gui_source


def test_universal_app_renders_exchange_rate_input():
    source = read_gui_source()

    assert "Tỷ giá (USD/VND)" in source
    assert "self.exchange_rate" in source
    assert "textvariable=self.exchange_rate" in source


def test_universal_app_uses_the_entered_exchange_rate_for_pipeline():
    source = read_gui_source()

    assert "validate_exchange_rate(self.exchange_rate.get())" in source
    assert "EXCHANGE_RATE_USD_VND" not in source
