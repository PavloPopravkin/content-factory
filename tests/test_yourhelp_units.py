"""The systemd templates of the YourHelp cutover: they parse, fail closed without /secure and carry no secret value."""
from configparser import ConfigParser
from datetime import timedelta
from pathlib import Path
import re

import pytest

from content_factory import cli, shabbat
from content_factory.health import HealthConfig
from content_factory.publishers import telegram

UNITS = Path(__file__).resolve().parents[1] / "deploy/yourhelp"
COMMANDS = {"cf-yourhelp-tick": "tick --tenant yourhelp", "cf-yourhelp-health": "health run"}
# A bot token, or any opaque run of 32+ characters that mixes letters and digits.
SECRET = re.compile(r"\d{6,}:[\w-]{20,}|(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{32,}")


def unit(name):
    parser = ConfigParser(interpolation=None, delimiters=("=",), comment_prefixes=("#", ";"))
    parser.optionxform = str
    parser.read_string((UNITS / name).read_text(encoding="utf-8"))  # strict: a repeated key is an error
    return parser


@pytest.mark.parametrize(("name", "command"), COMMANDS.items())
def test_service_and_timer_templates(name, command):
    service, timer = unit(f"{name}.service"), unit(f"{name}.timer")
    # A failed Assert*= or Condition*= skips OnFailure=, so the mount is checked by a command that fails the unit.
    assert not [key for key in service["Unit"] if key.startswith(("Assert", "Condition"))]
    assert service["Unit"]["OnFailure"] == "cf-yourhelp-alert@%n.service"
    assert service["Service"]["ExecStartPre"] == "/usr/bin/mountpoint -q /secure"
    run = service["Service"]
    assert run["Type"] == "oneshot" and run["User"] == "pavel"
    # No leading "-": a missing file stops the unit.
    assert run["EnvironmentFile"] == f"/secure/automation/content-factory/yourhelp/{name.rpartition('-')[2]}.env"
    assert run["ExecStart"] == "/usr/bin/env ${CF_BIN} " + command
    limit = sum(int(re.fullmatch(r"(\d+)s", run[key])[1]) for key in ("TimeoutStartSec", "TimeoutStopSec"))
    stuck = HealthConfig.__dataclass_fields__["stuck_tick"].default
    assert timedelta(seconds=limit) < stuck  # a hung tick is dead before the watchdog calls it stuck
    assert "Install" not in service  # only the timer is enabled
    assert re.fullmatch(r"\*-\*-\* \*:\*:\d\d", timer["Timer"]["OnCalendar"])
    assert timer["Install"]["WantedBy"] == "timers.target"


def test_a_busy_tick_lock_is_the_only_failure_without_an_alert():
    assert unit("cf-yourhelp-tick.service")["Service"].get("SuccessExitStatus") == str(getattr(cli, "TICK_BUSY", None))
    assert "SuccessExitStatus" not in unit("cf-yourhelp-health.service")["Service"]


def test_the_longest_allowed_send_fits_the_tick_unit_twice_and_the_photo_lead_once():
    """The refused URL, the download, 50 MiB at 2 Mbit/s, Telegram's answer and four text messages. The 240 s to spare are
    for what the sum leaves out: ffprobe, DNS, the last chunk of a download."""
    assert telegram.WORST_SEND_S == 30 + 120 + 210 + 300 + 4 * 30
    limit = int(unit("cf-yourhelp-tick.service")["Service"]["TimeoutStartSec"].removesuffix("s"))
    assert limit >= 2 * telegram.WORST_SEND_S + 240
    assert shabbat.LEAD_MIN["photo"] * 60 >= telegram.WORST_SEND_S


def test_alert_unit_does_not_depend_on_the_factory_environment():
    alert = unit("cf-yourhelp-alert@.service")
    assert "OnFailure" not in alert["Unit"] and "EnvironmentFile" not in alert["Service"]
    assert "notify.py --now content-factory" in alert["Service"]["ExecStart"]


def test_templates_hold_no_secret_values_and_no_second_shabbat_rule():
    assert SECRET.search("123456789:" + "A" * 35) and SECRET.search("a1" * 16)
    files = sorted(UNITS.iterdir())
    assert {f.name for f in files} == {"README.md", "cf-yourhelp-alert@.service", *(f"{n}.{kind}" for n in COMMANDS for kind in ("service", "timer"))}
    for file in files:
        text = file.read_text(encoding="utf-8")
        assert not SECRET.search(text), file.name
        assert not re.search(r"(?m)^\s*(Environment|PassEnvironment|SetCredential\w*)\s*=", text), file.name
        # The README names the variables; the values live only in the files on /secure.
        assert not re.search(r"\b[A-Z][A-Z0-9_]*(TOKEN|SECRET|KEY)\w*=\S", text), file.name
        if file.suffix != ".md":
            assert not re.search(r"(?i)shabbat|шабат|\bfri|\bsat", text), file.name
    assert len((UNITS / "README.md").read_text(encoding="utf-8").splitlines()) <= 40
