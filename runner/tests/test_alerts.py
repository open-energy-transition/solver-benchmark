"""Tests for runner/utils/alerts.py: the alert lines the cloud failure
notifications look for.
"""

from runner.utils import alerts


def test_alert_line_has_the_marker_status_and_details(capsys):
    alerts.print_alert("OOM", problem="p", solver="highs-default")
    assert (
        capsys.readouterr().out.strip()
        == "BENCHMARK_ALERT status=OOM problem=p solver=highs-default"
    )


def test_timeouts_dont_alert():
    assert "TO" not in alerts.ALERT_STATUSES
    assert {"ER", "OOM"} <= alerts.ALERT_STATUSES


def test_alert_is_posted_to_the_discord_webhook(monkeypatch, mocker):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/k")
    monkeypatch.setenv("DISCORD_THREAD_ID", "42")
    urlopen = mocker.patch("urllib.request.urlopen")
    alerts.print_alert("ER", problem="p")
    request = urlopen.call_args.args[0]
    assert request.full_url == "https://discord.com/api/webhooks/1/k?thread_id=42"
    assert b"BENCHMARK_ALERT status=ER problem=p" in request.data
    assert request.get_header("User-agent") != "Python-urllib/3"


def test_no_webhook_means_no_request(monkeypatch, mocker):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    urlopen = mocker.patch("urllib.request.urlopen")
    alerts.print_alert("ER")
    urlopen.assert_not_called()


def test_discord_failure_neither_raises_nor_leaks_the_url(monkeypatch, mocker, capsys):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "https://discord.com/api/webhooks/1/k")
    mocker.patch("urllib.request.urlopen", side_effect=OSError("boom"))
    assert alerts.post_to_discord("x") is False
    assert "webhooks" not in capsys.readouterr().out
