"""The guard must refuse a gateway unit whose name arrives INDIRECTLY (t_d5f8424d).

The fleet-wide restart came from a script that built the unit name first and handed it to
``systemctl`` in a variable: the literal ``hermes-gateway`` label sat on an earlier line, so
the same-line pattern never saw it. The guard now resolves the unit operand against the
bindings of the same text and refuses it when the resolution PROVES a gateway unit.

Two invariants:

* the indirect form is refused (the leak, through the referenced-script walk as well);
* an operand that resolves to another unit — or that only mentions a gateway unit — stays
  allowed. The guard proves; it never guesses.
"""

from cron.lifecycle_guard import (
    contains_gateway_lifecycle_command,
    contains_gateway_lifecycle_command_or_referenced_script as guard,
)


# The fleet-restart loop from the leaked rehearsal script: a glob over the fleet's real user
# units, the unit name derived from it, and the lifecycle verb applied to that variable.
LEAK_LOOP = """phase_seats() {
  local restarted=0 gw
  for gw in /home/hermes/.config/systemd/user/hermes-gateway-*.service; do
    [ -f "$gw" ] || continue
    local unit
    unit="$(basename "$gw")"
    if systemctl --user restart "$unit" >/dev/null 2>&1; then restarted=$((restarted+1)); fi
  done
}"""


def test_indirect_gateway_unit_is_refused():
    """The leak: the verb and the gateway label are never adjacent, so the same-line pattern
    cannot see them."""
    assert contains_gateway_lifecycle_command(LEAK_LOOP) is True


def test_indirect_gateway_unit_is_refused_through_the_script_walk(tmp_path):
    """The same loop inside a script the command runs: the walk reads it and must refuse it."""
    script = tmp_path / "renew.sh"
    script.write_text(LEAK_LOOP, encoding="utf-8")
    assert guard(f"bash {script}", cwd=str(tmp_path)) is True


def test_indirect_gateway_unit_from_a_variable_binding_is_refused():
    """The same shape without a glob: the binding itself names the gateway unit."""
    assert contains_gateway_lifecycle_command(
        'unit="hermes-gateway-joko.service"\nsystemctl --user restart "$unit"'
    ) is True


def test_unrelated_unit_named_by_a_variable_stays_allowed():
    """The guard proves the unit: a variable that resolves to another service is not the
    gateway, and must not be blocked."""
    assert contains_gateway_lifecycle_command(
        'unit="nginx.service"\nsystemctl --user restart "$unit"'
    ) is False


def test_gateway_unit_that_is_only_mentioned_stays_allowed():
    """A gateway unit in a variable that is never acted on is documentation, not a command."""
    assert contains_gateway_lifecycle_command(
        'unit="hermes-gateway-joko.service"\necho "$unit"'
    ) is False


def test_gateway_mention_in_prose_next_to_an_unrelated_restart_stays_allowed():
    assert contains_gateway_lifecycle_command(
        "# see hermes-gateway-joko.service for details\nsystemctl --user restart nginx"
    ) is False


def test_literal_gateway_unit_stays_refused():
    """The form the guard already caught must keep being caught."""
    assert contains_gateway_lifecycle_command(
        "systemctl --user restart hermes-gateway-joko.service"
    ) is True
