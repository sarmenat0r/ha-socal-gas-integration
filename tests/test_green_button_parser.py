"""Tests for the Green Button XML parser."""
from datetime import datetime, timezone
from pathlib import Path
import sys


# Add custom_components to path for testing
sys.path.insert(0, str(Path(__file__).parent.parent))


from custom_components.socalgas.green_button_parser import (
    parse_green_button_xml,
    parse_green_button_zip,
)

from .helpers import green_button_xml, green_button_zip

ROWS = [
    (datetime(2026, 7, 1, 2), 75, 200),
    (datetime(2026, 7, 1, 0), 50, 150),
]


def test_parse_zip_applies_multiplier_and_sorts(tmp_path):
    """Values are hundredths; readings come back in time order."""
    path = tmp_path / "export.zip"
    path.write_bytes(green_button_zip(ROWS))
    readings, _ = parse_green_button_zip(path)
    assert [(r.therms, r.cost_dollars, r.duration_seconds) for r in readings] == [
        (0.50, 1.50, 3600),
        (0.75, 2.00, 3600),
    ]


def test_start_times_are_utc():
    """Local midnight is 08:00 UTC in winter and 07:00 UTC in summer."""
    readings, _ = parse_green_button_xml(
        green_button_xml([(datetime(2026, 1, 1, 0), 1, 1), (datetime(2026, 7, 1, 0), 1, 1)])
    )
    assert [r.start.isoformat() for r in readings] == [
        "2026-01-01T08:00:00+00:00",
        "2026-07-01T07:00:00+00:00",
    ]


MINIMAL_XML = """\
<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:espi="http://naesb.org/espi">
  <entry>
    <content>
      <ReadingType xmlns="http://naesb.org/espi">
        <powerOfTenMultiplier>2</powerOfTenMultiplier>
        <uom>169</uom>
      </ReadingType>
    </content>
  </entry>
  <entry>
    <content>
      <IntervalBlock xmlns="http://naesb.org/espi">
        <interval>
          <duration>86400</duration>
          <start>1738540800</start>
        </interval>
        <IntervalReading>
          <cost>150</cost>
          <timePeriod>
            <duration>3600</duration>
            <start>1738540800</start>
          </timePeriod>
          <value>50</value>
        </IntervalReading>
        <IntervalReading>
          <cost>200</cost>
          <timePeriod>
            <duration>3600</duration>
            <start>1738544400</start>
          </timePeriod>
          <value>75</value>
        </IntervalReading>
      </IntervalBlock>
    </content>
  </entry>
</feed>
"""


def test_parse_minimal_xml():
    """Test parsing a minimal Green Button XML."""
    readings, summary = parse_green_button_xml(MINIMAL_XML)
    assert len(readings) == 2
    assert readings[0].therms == 0.50
    assert readings[0].cost_dollars == 1.50
    assert readings[1].therms == 0.75
    assert readings[1].cost_dollars == 2.00
    # Midnight Pacific, not midnight UTC
    assert readings[0].start == datetime(2025, 2, 3, 8, 0, tzinfo=timezone.utc)
